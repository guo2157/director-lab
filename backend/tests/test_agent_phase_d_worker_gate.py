"""Phase D D5 验收：Worker 兜底审核门禁。

覆盖：
- policy_off：两项开关关闭时不产生任何资产查询；
- clip 任务在分镜图未审核时被阻断，且不提交 ComfyUI；
- 通过 /api/jobs/{id}/retry 重新入队的任务同样被阻断（不是瞬态错误）；
- 实体资产图（generate_keyframe 且无 shot_id）不在 Worker 拦截范围；
- 阻断走标准失败路径：写 job.failed 事件、桥接任务编排层、给 Agent 步骤打恢复标记；
- Replanner 把 job_failed:review_gate_blocked 映射为 WAIT_USER。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event as sa_event

from app.models import Asset, Job, JobEvent, Project, Scene, Shot, ids
from app.models.agent import AgentPlanStep
from app.services.replanner import ErrorContext, ReplanAction, classify_error
from app.services.review_gate import check_job_against_review_gate
from app.worker import executor as ex_mod

ON = {"review_policy": {"asset_review": True, "keyframe_review": True}}
OFF = {"review_policy": {"asset_review": False, "keyframe_review": False}}


def _now() -> datetime:
    return datetime.now()


def _mk_project(db, settings: dict) -> Project:
    p = Project(
        id=ids.project_id(),
        name="审核门禁项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        settings=settings,
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(p)
    db.commit()
    return p


def _mk_shot(db, project: Project) -> Shot:
    sc = Scene(id=ids.scene_id(), project_id=project.id, episode=1, seq=1, title="教室")
    db.add(sc)
    db.flush()
    shot = Shot(
        id=ids.shot_id(), scene_id=sc.id, episode=1, seq=1, shot_kind="visual", duration=5
    )
    db.add(shot)
    db.commit()
    return shot


def _mk_keyframe(db, project: Project, shot: Shot, tmp_path, *, review_status=None) -> Asset:
    """构造「来源任务已成功 + 文件真实存在」的当前分镜图。"""
    src = Job(
        id=ids.job_id(),
        project_id=project.id,
        shot_id=shot.id,
        job_type="generate_keyframe",
        status="succeeded",
        params={},
        submission_state="not_submitted",
        created_at=_now(),
    )
    db.add(src)
    db.flush()
    img = tmp_path / "keyframe.png"
    img.write_bytes(b"png")
    asset = Asset(
        id=ids.asset_id(),
        project_id=project.id,
        asset_type="keyframe",
        name=f"shot-{shot.seq}",
        version=1,
        file_path=str(img),
        source_job_id=src.id,
        validity="current",
        review_status=review_status,
    )
    db.add(asset)
    db.commit()
    return asset


def _mk_job(db, project: Project, *, job_type: str, shot_id: str | None, params=None) -> Job:
    job = Job(
        id=ids.job_id(),
        project_id=project.id,
        shot_id=shot_id,
        job_type=job_type,
        status="queued",
        params=params or {},
        attempts=0,
        submission_state="not_submitted",
        created_at=_now(),
    )
    db.add(job)
    db.commit()
    return job


@pytest.fixture()
def comfy_calls(monkeypatch):
    """记录 ComfyUI 客户端是否被实例化：门禁阻断时应当为 0。"""
    calls: list = []

    class _Client:
        def __init__(self, *args, **kwargs):  # noqa: D401 - 仅用于断言
            calls.append((args, kwargs))

    monkeypatch.setattr(ex_mod, "ComfyUIClient", _Client)
    return calls


def test_policy_off_no_query(db, rt_engine):
    """两项开关都关闭时，审核门禁不得查询任何资产表。"""
    engine = rt_engine
    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", _record)
    try:
        project = _mk_project(db, OFF)
        shot = _mk_shot(db, project)
        job = _mk_job(db, project, job_type="generate_clip", shot_id=shot.id)
        statements.clear()
        assert check_job_against_review_gate(db, job) is None
    finally:
        sa_event.remove(engine, "before_cursor_execute", _record)

    # 最多一次项目读取（policy 位于 project.settings），且不得出现资产/镜头查询
    assert len(statements) <= 1, statements
    lowered = " ".join(statements).lower()
    for table in ("asset", "scene", "shot"):
        assert f"from {table}" not in lowered, statements


def test_clip_job_blocked_without_approved_keyframe(
    db, patch_runtime_sessionmaker, tmp_path, comfy_calls
):
    """分镜图未审核时，queued 的 generate_clip 任务执行前被阻断且不提交 ComfyUI。"""
    project = _mk_project(db, ON)
    shot = _mk_shot(db, project)
    _mk_keyframe(db, project, shot, tmp_path, review_status=None)
    job = _mk_job(db, project, job_type="generate_clip", shot_id=shot.id)

    result = ex_mod.execute_generate_job(job.id)
    assert result["ok"] is False
    assert result["reason"] == "review_gate_blocked"
    assert comfy_calls == []

    db.expire_all()
    blocked = db.get(Job, job.id)
    assert blocked.status == "failed"
    assert blocked.error_code == "review_gate_blocked"
    assert "审核" in (blocked.error_msg or "")


def test_retried_job_also_blocked(db, patch_runtime_sessionmaker, tmp_path, comfy_calls):
    """通过 /api/jobs/{id}/retry 重新入队的任务会再次被门禁阻断（非瞬态）。"""
    project = _mk_project(db, ON)
    shot = _mk_shot(db, project)
    _mk_keyframe(db, project, shot, tmp_path, review_status=None)
    job = _mk_job(db, project, job_type="generate_clip", shot_id=shot.id)

    assert ex_mod.execute_generate_job(job.id)["reason"] == "review_gate_blocked"

    from app.main import app

    client = TestClient(app)
    r = client.post(f"/api/jobs/{job.id}/retry")
    assert r.status_code == 201, r.text
    new_id = r.json()["id"]
    assert new_id != job.id

    assert ex_mod.execute_generate_job(new_id)["reason"] == "review_gate_blocked"
    assert comfy_calls == []

    db.expire_all()
    assert db.get(Job, new_id).error_code == "review_gate_blocked"


def test_entity_asset_job_not_checked(db):
    """公共资产图（generate_keyframe 且无 shot_id）不进入 Worker 审核拦截。"""
    project = _mk_project(db, ON)
    job = _mk_job(
        db,
        project,
        job_type="generate_keyframe",
        shot_id=None,
        params={"__character_id__": "chr_test"},
    )
    assert check_job_against_review_gate(db, job) is None


def test_blocked_job_bridges_and_marks_agent_step(
    db, patch_runtime_sessionmaker, tmp_path, comfy_calls
):
    """阻断按标准失败路径写 job.failed 事件，并给等待中的 Agent 步骤打恢复标记。"""
    project = _mk_project(db, ON)
    shot = _mk_shot(db, project)
    _mk_keyframe(db, project, shot, tmp_path, review_status=None)
    job = _mk_job(db, project, job_type="generate_clip", shot_id=shot.id)

    step = AgentPlanStep(
        id=ids.agent_plan_step_id(),
        task_id="agt_test",
        step_index=0,
        step_type="tool_call",
        tool_name="regenerate_shot",
        status="waiting_job",
        job_id=job.id,
    )
    db.add(step)
    db.commit()

    assert ex_mod.execute_generate_job(job.id)["reason"] == "review_gate_blocked"

    db.expire_all()
    failed_ev = (
        db.query(JobEvent)
        .filter(JobEvent.job_id == job.id, JobEvent.event_type == "job.failed")
        .first()
    )
    assert failed_ev is not None
    assert failed_ev.payload["error_code"] == "review_gate_blocked"

    marked = db.get(AgentPlanStep, step.id)
    assert marked.resume_requested_at is not None


def test_replanner_maps_review_gate_blocked_to_wait_user():
    """job_failed:review_gate_blocked 按前缀映射到 WAIT_USER，不自动重试。"""
    action = classify_error(
        ErrorContext(step_id="s1", error_code="job_failed:review_gate_blocked")
    )
    assert action == ReplanAction.WAIT_USER
