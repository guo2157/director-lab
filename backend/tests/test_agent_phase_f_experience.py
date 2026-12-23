"""Phase F F5：经验记忆挖掘（experience_miner）测试。

覆盖：
- 模式一阈值：同一 (job_type, error_code) ≥2 次且失败后均有成功 Job → 候选；
  <2 次 / 无成功证据（attempts>=1 不算）/ 成功发生在不同镜头 → 不产出
- 模式二阈值：某工作流在某类镜头上失败数 ≥3 且失败率 ≥50% → 候选；
  <3 次 / 失败率 <50% → 不产出
- 候选生命周期：candidate 不注入 → confirm 后注入；30 天过期语义；软删后不参与去重
- source_ref 可追溯：job_ids / success_job_id / execution_log_ids 都能回查数据库
- 幂等：重复挖掘不重复产出；since 时间窗过滤旧 Job
- 不调用 LLM：静态守卫 + 运行期把 LLMClient 构造打桩为报错
- 运行时机：mine_if_due 每日节流（状态文件放 data 目录）、异常不拖垮线程；
  agent_resume 线程内已接线
"""
from __future__ import annotations

import inspect
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DLAB_TESTING", "1")

from app.models import (
    AgentExecutionLog,
    AgentMemory,
    Job,
    Scene,
    Shot,
    Workflow,
    ids,
)
from app.services import agent_memory as mem_svc
from app.services import experience_miner as em
from tests.agent_runtime_fixtures import mk_project


def _make_shot(db, project, *, seq=1, episode=1, shot_kind="dialogue") -> Shot:
    scene = Scene(
        id=ids.scene_id(),
        project_id=project.id,
        episode=episode,
        seq=seq,
        title=f"测试场景{seq}",
    )
    db.add(scene)
    db.flush()
    shot = Shot(
        id=ids.shot_id(),
        scene_id=scene.id,
        episode=episode,
        seq=1,
        shot_kind=shot_kind,
        duration=4,
        status="pending",
    )
    db.add(shot)
    db.flush()
    return shot


def _make_workflow(db, *, name="测试工作流") -> Workflow:
    wf = Workflow(
        id=ids.workflow_id(),
        name=name,
        workflow_type="image",
        definition={"nodes": []},
    )
    db.add(wf)
    db.flush()
    return wf


def _mk_job(
    db,
    project,
    *,
    status: str,
    job_type: str = "generate_keyframe",
    shot_id: str | None = None,
    workflow_id: str | None = None,
    error_code: str | None = None,
    created_at: datetime | None = None,
    attempts: int = 0,
) -> Job:
    job = Job(
        id=ids.job_id(),
        project_id=project.id,
        shot_id=shot_id,
        job_type=job_type,
        workflow_id=workflow_id,
        status=status,
        attempts=attempts,
        error_code=error_code,
        params={},
        created_at=created_at or datetime.now(),
    )
    db.add(job)
    db.flush()
    return job


def _seed_error_pattern(db, project, shot, *, count=2, with_success=True, error_code="comfy_timeout"):
    base = datetime.now() - timedelta(hours=3)
    failed = [
        _mk_job(
            db,
            project,
            status="failed",
            job_type="generate_keyframe",
            shot_id=shot.id,
            error_code=error_code,
            created_at=base + timedelta(minutes=i * 5),
        )
        for i in range(count)
    ]
    ok = None
    if with_success:
        ok = _mk_job(
            db,
            project,
            status="succeeded",
            job_type="generate_keyframe",
            shot_id=shot.id,
            created_at=base + timedelta(minutes=count * 5 + 5),
        )
    return failed, ok


# ── 模式一：错误→处置 ────────────────────────────────────────────────

def test_error_pattern_candidate_threshold_and_traceability(db):
    project = mk_project(db)
    shot = _make_shot(db, project)
    failed, ok = _seed_error_pattern(db, project, shot, count=2, with_success=True)
    log = AgentExecutionLog(
        id="exl_f5_test_0001",
        job_id=failed[0].id,
        tool_name="generate_keyframe",
        status="failed",
        error_code="comfy_timeout",
        started_at=failed[0].created_at,
    )
    db.add(log)
    db.flush()

    result = em.mine_experiences(db)

    assert len(result.created) == 1
    assert result.error_patterns == 1
    mem = db.get(AgentMemory, result.created[0])
    assert mem.memory_type == "experience"
    assert mem.source == "agent"
    assert mem.status == "candidate"
    assert mem.project_id == project.id
    # 30 天未确认自动过期
    ttl = mem.expires_at - datetime.now()
    assert timedelta(days=29) < ttl <= timedelta(days=31)
    # 内容由模板生成，不依赖 LLM
    assert "comfy_timeout" in mem.content and "generate_keyframe" in mem.content

    ref = mem.source_ref
    assert ref["pattern"]
    assert ref["kind"] == "error_retry"
    assert set(ref["job_ids"]) == {j.id for j in failed}
    assert ref["success_job_id"] == ok.id
    assert ref["execution_log_ids"] == [log.id]
    # source_ref 可追溯：每条引用都能在库里回查
    for jid in ref["job_ids"] + [ref["success_job_id"]]:
        assert db.get(Job, jid) is not None
    assert db.get(AgentExecutionLog, log.id).job_id == failed[0].id


def test_error_pattern_below_min_occurrences_no_candidate(db):
    project = mk_project(db)
    shot = _make_shot(db, project)
    _seed_error_pattern(db, project, shot, count=1, with_success=True)
    result = em.mine_experiences(db)
    assert result.created == []
    assert result.error_patterns == 0


def test_error_pattern_without_success_no_candidate(db):
    """只有失败与 attempts>=1（重试过但未成功）不算"处理后成功"。"""
    project = mk_project(db)
    shot = _make_shot(db, project)
    base = datetime.now() - timedelta(hours=2)
    for i in range(2):
        _mk_job(
            db,
            project,
            status="failed",
            job_type="generate_keyframe",
            shot_id=shot.id,
            error_code="comfy_timeout",
            created_at=base + timedelta(minutes=i),
            attempts=1,
        )
    result = em.mine_experiences(db)
    assert result.created == []
    assert result.error_patterns == 0


def test_error_pattern_success_on_other_shot_does_not_resolve(db):
    project = mk_project(db)
    shot_a = _make_shot(db, project, seq=1)
    shot_b = _make_shot(db, project, seq=2)
    _failed, _ = _seed_error_pattern(db, project, shot_a, count=2, with_success=False)
    _mk_job(
        db,
        project,
        status="succeeded",
        job_type="generate_keyframe",
        shot_id=shot_b.id,
        created_at=datetime.now(),
    )
    result = em.mine_experiences(db)
    assert result.created == []


# ── 模式二：工作流×镜头类型失败率 ────────────────────────────────────

def test_workflow_failure_pattern_threshold_and_traceability(db):
    project = mk_project(db)
    shot = _make_shot(db, project, shot_kind="dialogue")
    wf = _make_workflow(db)
    base = datetime.now() - timedelta(hours=4)
    failed = [
        _mk_job(
            db,
            project,
            status="failed",
            job_type="generate_video",
            shot_id=shot.id,
            workflow_id=wf.id,
            created_at=base + timedelta(minutes=i),
        )
        for i in range(3)
    ]
    for i in range(2):
        _mk_job(
            db,
            project,
            status="succeeded",
            job_type="generate_video",
            shot_id=shot.id,
            workflow_id=wf.id,
            created_at=base + timedelta(minutes=10 + i),
        )

    result = em.mine_experiences(db)

    assert len(result.created) == 1
    assert result.workflow_patterns == 1
    mem = db.get(AgentMemory, result.created[0])
    assert mem.memory_type == "experience" and mem.status == "candidate"
    assert wf.id in mem.content and "dialogue" in mem.content
    ref = mem.source_ref
    assert ref["kind"] == "workflow_failure"
    assert set(ref["job_ids"]) == {j.id for j in failed}
    for jid in ref["job_ids"]:
        assert db.get(Job, jid) is not None


def test_workflow_failure_below_min_count_no_candidate(db):
    project = mk_project(db)
    shot = _make_shot(db, project, shot_kind="dialogue")
    wf = _make_workflow(db)
    for i in range(2):
        _mk_job(
            db, project, status="failed", job_type="generate_video",
            shot_id=shot.id, workflow_id=wf.id, created_at=datetime.now() - timedelta(minutes=10 - i),
        )
    result = em.mine_experiences(db)
    assert result.created == []


def test_workflow_failure_below_ratio_no_candidate(db):
    project = mk_project(db)
    shot = _make_shot(db, project, shot_kind="dialogue")
    wf = _make_workflow(db)
    for i in range(3):
        _mk_job(
            db, project, status="failed", job_type="generate_video",
            shot_id=shot.id, workflow_id=wf.id, created_at=datetime.now() - timedelta(minutes=20 - i),
        )
    for i in range(4):
        _mk_job(
            db, project, status="succeeded", job_type="generate_video",
            shot_id=shot.id, workflow_id=wf.id, created_at=datetime.now() - timedelta(minutes=10 - i),
        )
    result = em.mine_experiences(db)
    assert result.created == []  # 3/7 ≈ 43% < 50%


# ── 候选生命周期：不注入 → 确认 → 注入；过期；软删 ──────────────────

def test_candidate_not_injected_until_confirmed(db):
    project = mk_project(db)
    shot = _make_shot(db, project)
    _seed_error_pattern(db, project, shot, count=2, with_success=True)
    result = em.mine_experiences(db)
    db.commit()
    mem = db.get(AgentMemory, result.created[0])

    assert mem_svc.build_memory_context(db, project.id, touch=False) is None

    mem_svc.confirm_memory(db, mem.id)
    db.commit()
    assert mem.status == "active"
    ctx = mem_svc.build_memory_context(db, project.id, touch=False)
    assert ctx is not None and mem.content in ctx


def test_candidate_expires_after_30_days_and_is_filtered(db):
    project = mk_project(db)
    shot = _make_shot(db, project)
    _seed_error_pattern(db, project, shot, count=2, with_success=True)
    result = em.mine_experiences(db)
    mem = db.get(AgentMemory, result.created[0])
    # 模拟 30 天未确认 → 过期后即使被确认也不能注入
    mem.expires_at = datetime.now() - timedelta(days=1)
    db.flush()
    mem_svc.confirm_memory(db, mem.id)
    db.commit()
    assert mem_svc.build_memory_context(db, project.id, touch=False) is None
    assert mem.id not in {m.id for m in mem_svc.list_memories(db, project_id=project.id)}


def test_mining_idempotent_and_deleted_allows_recreate(db):
    project = mk_project(db)
    shot = _make_shot(db, project)
    _seed_error_pattern(db, project, shot, count=2, with_success=True)

    first = em.mine_experiences(db)
    assert len(first.created) == 1
    db.commit()

    second = em.mine_experiences(db)
    assert second.created == []
    assert second.skipped_existing >= 1
    db.commit()

    mem_id = first.created[0]
    mem_svc.soft_delete_memory(db, mem_id)
    db.commit()
    third = em.mine_experiences(db)
    assert len(third.created) == 1 and third.created[0] != mem_id


def test_since_window_filters_old_jobs(db):
    project = mk_project(db)
    shot = _make_shot(db, project)
    old_base = datetime.now() - timedelta(days=120)
    for i in range(2):
        _mk_job(
            db, project, status="failed", job_type="generate_keyframe",
            shot_id=shot.id, error_code="old_error", created_at=old_base + timedelta(minutes=i),
        )
    _mk_job(
        db, project, status="succeeded", job_type="generate_keyframe",
        shot_id=shot.id, created_at=old_base + timedelta(minutes=10),
    )
    # 默认 90 天窗口 + 显式 since 都应过滤掉 120 天前的 Job
    assert em.mine_experiences(db).created == []
    assert em.mine_experiences(db, since=datetime.now() - timedelta(days=30)).created == []


# ── 不调用 LLM（静态 + 运行期双重守卫） ─────────────────────────────

def test_experience_miner_has_no_llm_dependency():
    src = inspect.getsource(em)
    assert "LLMClient" not in src
    assert "chat_json" not in src


def test_mining_does_not_construct_llm_client(db, monkeypatch):
    from app.integrations import llm as llm_mod

    def _boom(*args, **kwargs):
        raise AssertionError("经验挖掘不允许调用 LLM")

    monkeypatch.setattr(llm_mod, "LLMClient", _boom)
    project = mk_project(db)
    shot = _make_shot(db, project)
    _seed_error_pattern(db, project, shot, count=2, with_success=True)
    result = em.mine_experiences(db)
    assert len(result.created) == 1


# ── 运行时机：mine_if_due 每日节流 + 状态文件 ───────────────────────

def test_mine_if_due_throttles_and_persists_state(db, rt_sessionmaker, tmp_path, monkeypatch):
    project = mk_project(db)
    shot = _make_shot(db, project)
    _seed_error_pattern(db, project, shot, count=2, with_success=True)
    db.commit()

    state_file = tmp_path / "agent_experience_state.json"
    monkeypatch.setattr(em, "_state_path", lambda: state_file)

    t0 = datetime(2026, 1, 1, 12, 0, 0)
    assert em.mine_if_due(rt_sessionmaker, now=t0) is True
    assert state_file.exists()
    assert em.load_last_mining_at() == t0

    # 1 小时后未到间隔 → 不执行
    assert em.mine_if_due(rt_sessionmaker, now=t0 + timedelta(hours=1)) is False
    assert em.load_last_mining_at() == t0

    # 25 小时后到点 → 执行（模式已存在，不重复产出，但状态推进）
    assert em.mine_if_due(rt_sessionmaker, now=t0 + timedelta(hours=25)) is True
    assert em.load_last_mining_at() == t0 + timedelta(hours=25)

    rows = db.query(AgentMemory).filter(AgentMemory.memory_type == "experience").all()
    assert len(rows) == 1


def test_mine_if_due_swallows_exception(db, rt_sessionmaker, tmp_path, monkeypatch):
    monkeypatch.setattr(em, "_state_path", lambda: tmp_path / "state.json")

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(em, "mine_experiences", _boom)
    assert em.mine_if_due(rt_sessionmaker, now=datetime(2026, 1, 1)) is False
    # 失败不写状态（下次仍会重试）
    assert not (tmp_path / "state.json").exists()


def test_corrupted_state_file_treated_as_none(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    p.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(em, "_state_path", lambda: p)
    assert em.load_last_mining_at() is None


def test_agent_resume_loop_calls_mine_if_due():
    from app.services import agent_resume

    src = inspect.getsource(agent_resume.run_resume_loop)
    assert "mine_if_due" in src


def test_mine_if_due_state_file_location_under_data_dir(monkeypatch, tmp_path):
    # 状态文件落在 settings.data_dir 下，与 machine_id.json 同类，不新建表/不动 runtime_settings
    import app.core.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "_runtime_settings_path", lambda: tmp_path / "runtime_settings.json")
    cfg_mod.clear_settings_cache()
    try:
        p = em._state_path()
        assert p.name == "agent_experience_state.json"
        assert Path(p).parent == Path(cfg_mod.get_settings().data_dir)
    finally:
        cfg_mod.clear_settings_cache()
