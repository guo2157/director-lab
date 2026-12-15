"""LLM 任务与渲染任务的并发解耦规则。

背景：调度并发度原本等于「启用的 ComfyUI 实例数」，而单集三路分析
（制作解析 / 剧情分析 / 知识提取）都是 LLM 调用、不占 GPU，单实例环境
会把它们严格串行排队。`llm_job_concurrency > 0` 时按类别单独限流，
让 LLM 任务与渲染任务并行，同时不突破渲染实例数。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models import Base, Job, Project, ids
from app.worker import scheduler


def _settings(**kwargs) -> Settings:
    base = {"render_mock": True}
    base.update(kwargs)
    return Settings(**base)


@pytest.fixture()
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'sched.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    project = Project(
        id=ids.project_id(),
        name="调度测试",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    session.add(project)
    session.commit()
    project_id = project.id
    yield session, project_id
    session.close()
    engine.dispose()


def _job(db, project_id: str, job_type: str, priority: int = 0) -> Job:
    job = Job(
        id=ids.job_id(),
        project_id=project_id,
        job_type=job_type,
        params={},
        status="queued",
        priority=priority,
        created_at=datetime.now(),
    )
    db.add(job)
    db.commit()
    return job


def test_llm_slots_reads_config_and_tolerates_bad_values():
    """默认三路并行；显式 0 退回串行；脏值按关闭处理，不能把调度打挂。"""
    assert scheduler._llm_slots(_settings()) == 3
    assert scheduler._llm_slots(_settings(llm_job_concurrency=0)) == 0
    assert scheduler._llm_slots(_settings(llm_job_concurrency=2)) == 2

    class _Bad:
        llm_job_concurrency = "x"

    assert scheduler._llm_slots(_Bad()) == 0
    assert scheduler._llm_slots(object()) == 0


def test_slots_keep_render_and_llm_quotas_separate():
    """渲染配额满不等于 LLM 配额满：两类各用各的额度。"""
    # 解耦关闭：任何在途状态都不限制（旧行为）
    assert scheduler._allows_new_job(
        llm_slots=0, render_slots=1, active_types=["generate_clip"]
    ) == (True, True)
    # 渲染配额已满、LLM 空闲 → 只能接 LLM 任务
    assert scheduler._allows_new_job(
        llm_slots=2, render_slots=1, active_types=["generate_clip"]
    ) == (True, False)
    # LLM 配额已满、渲染空闲 → 只能接渲染任务
    assert scheduler._allows_new_job(
        llm_slots=2,
        render_slots=1,
        active_types=["script_agent", "series_narrative_agent"],
    ) == (False, True)
    # 两类都满 → 都不接
    assert scheduler._allows_new_job(
        llm_slots=1, render_slots=1, active_types=["script_agent", "generate_clip"]
    ) == (False, False)


def test_next_job_respects_category_quota(db):
    """配额满的类别必须让位，不能被高优先级 LLM 任务霸占渲染槽位。"""
    session, project_id = db
    llm_job = _job(session, project_id, "script_agent", priority=10)
    render_job = _job(session, project_id, "generate_clip", priority=0)

    assert scheduler._next_job(session, llm_allowed=False, other_allowed=True).id == render_job.id
    assert scheduler._next_job(session, llm_allowed=True, other_allowed=False).id == llm_job.id
    assert scheduler._next_job(session, llm_allowed=False, other_allowed=False) is None


def test_next_job_keeps_priority_inside_allowed_category(db):
    """限流只在类别维度生效：同类内仍按优先级 + 重试提升取任务。"""
    session, project_id = db
    low = _job(session, project_id, "series_knowledge_agent", priority=0)
    high = _job(session, project_id, "series_narrative_agent", priority=5)
    _job(session, project_id, "generate_clip", priority=99)

    picked = scheduler._next_job(session, llm_allowed=True, other_allowed=False)
    assert picked.id == high.id  # LLM 类里优先级高的先出
    picked2 = scheduler._next_job(session, llm_allowed=False, other_allowed=True)
    assert picked2.job_type == "generate_clip"
    assert low.id != picked.id


def _drain(db, *, llm_slots: int, render_slots: int, limit: int = 6) -> list[str]:
    """按主循环的取任务规则模拟调度一轮（不启线程），返回被取走的任务类型序列。"""
    active: list[str] = []
    picked: list[str] = []
    for _ in range(limit):
        llm_ok, other_ok = scheduler._allows_new_job(
            llm_slots=llm_slots, render_slots=render_slots, active_types=active
        )
        job = scheduler._next_job(db, llm_allowed=llm_ok, other_allowed=other_ok)
        if job is None:
            break
        picked.append(job.job_type)
        active.append(job.job_type)
        job.status = "running"
        db.commit()
    return picked


def test_schedule_takes_two_llm_plus_one_render_then_stops(db):
    """llm_slots=2 + render_slots=1：三路分析可与渲染并行，超出配额即停。"""
    session, project_id = db
    _job(session, project_id, "script_agent", priority=3)
    _job(session, project_id, "series_narrative_agent", priority=2)
    _job(session, project_id, "series_knowledge_agent", priority=1)
    _job(session, project_id, "generate_clip", priority=0)

    picked = _drain(session, llm_slots=2, render_slots=1)
    assert picked == [
        "script_agent",
        "series_narrative_agent",
        "generate_clip",
    ]


def test_schedule_keeps_legacy_behaviour_when_decoupling_disabled(db):
    """llm_slots=0：仍按总并发（实例数）串行取任务，行为与改动前一致。"""
    session, project_id = db
    _job(session, project_id, "script_agent")
    _job(session, project_id, "generate_clip")
    _job(session, project_id, "series_knowledge_agent")

    # render_slots=1 且不解耦：LLM 任务也能占用这个槽位（旧行为）
    picked = _drain(session, llm_slots=0, render_slots=1)
    assert picked == ["script_agent", "generate_clip", "series_knowledge_agent"]
