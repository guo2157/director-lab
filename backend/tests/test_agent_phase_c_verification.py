"""C8 验收测试：阶段级产物验证与目标完成判定。

覆盖：
- Job 成功但产物未落库/文件缺失 → 步骤 failed(artifact_verification_failed)
- Job 产物可用 → 步骤 succeeded
- 实体资产 Job 校验 assets 阶段对应单元
- 未知 Job 类型跳过校验（保持旧行为）
- 同步工具 confirm_parse 校验 current ParseVersion
- 目标完成判定：步骤全完成但阶段链路未就绪 → is_complete=False 且给出 pending_stage
"""
from __future__ import annotations

from datetime import UTC, datetime

from app.models import (
    Asset,
    Character,
    Job,
    ParseVersion,
    Project,
    Scene,
    SceneEpisode,
    ScriptVersion,
    Shot,
    ids,
)
from app.models.agent import AgentGoal, AgentPlan, AgentPlanStep, AgentSession
from app.services.artifact_verifier import verify_job_artifact, verify_sync_artifact
from app.services.execution_manager import _route_job_result
from app.services.goal_manager import check_goal_completion


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(tmp_path, name: str = "a") -> str:
    f = tmp_path / f"{name}_{ids.asset_id()}.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    return str(f)


def _project(db, *, confirmed: bool = True):
    p = Project(
        id=ids.project_id(),
        name="C8 项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(p)
    db.flush()
    sv = ScriptVersion(
        id=ids.script_version_id(),
        project_id=p.id,
        version=1,
        content_snapshot="剧本",
        content_hash="h1",
        created_at=_now(),
    )
    db.add(sv)
    db.flush()
    p.current_script_version_id = sv.id
    if confirmed:
        pv = ParseVersion(
            id=ids.parse_version_id(),
            project_id=p.id,
            script_version_id=sv.id,
            version=1,
            status="current",
            created_at=_now(),
        )
        db.add(pv)
        db.flush()
        p.current_parse_version_id = pv.id
    db.commit()
    return p


def _shot(db, project_id):
    sc = Scene(id=ids.scene_id(), project_id=project_id, title="场景1", episode=1, seq=1)
    db.add(sc)
    db.flush()
    db.add(SceneEpisode(scene_id=sc.id, episode=1, seq_in_episode=1))
    shot = Shot(id=ids.shot_id(), scene_id=sc.id, episode=1, seq=1, shot_kind="visual", duration=5)
    db.add(shot)
    db.commit()
    return shot


def _job(db, project_id, *, shot_id=None, job_type="generate_keyframe", params=None):
    job = Job(
        id=ids.job_id(),
        project_id=project_id,
        shot_id=shot_id,
        job_type=job_type,
        status="succeeded",
        params=params or {},
        created_at=_now(),
    )
    db.add(job)
    db.commit()
    return job


def _session(db):
    row = AgentSession(id=ids.agent_session_id(), title="C8", status="active")
    db.add(row)
    db.commit()
    return row


def _step(db, session_id, project_id):
    plan = AgentPlan(
        id=ids.agent_plan_id(),
        goal_id=ids.agent_goal_id(),
        revision=1,
        status="running",
        metadata={"project_id": project_id},
    )
    db.add(plan)
    db.flush()
    step = AgentPlanStep(
        id=ids.agent_plan_step_id(),
        plan_id=plan.id,
        task_id="tsk_c8_verification",
        step_key="keyframe:1",
        step_index=0,
        step_type="tool_call",
        tool_name="run_generate",
        description="生成分镜图",
        status="waiting_job",
        args={"shot_id": "x"},
        created_at=_now(),
    )
    db.add(step)
    db.commit()
    return step


def test_job_success_without_asset_fails_verification(db, tmp_path):
    p = _project(db)
    shot = _shot(db, p.id)
    job = _job(db, p.id, shot_id=shot.id)
    session = _session(db)
    step = _step(db, session.id, p.id)

    status = _route_job_result(
        db,
        step=step,
        job_id=job.id,
        result_payload={"job_id": job.id},
        session_id=session.id,
        project_id=p.id,
        goal=None,
    )
    db.refresh(step)

    assert status == "failed"
    assert step.error_code == "artifact_verification_failed"
    assert "keyframes" in step.error_message


def test_job_success_with_current_asset_passes(db, tmp_path):
    p = _project(db)
    shot = _shot(db, p.id)
    job = _job(db, p.id, shot_id=shot.id)
    asset = Asset(
        id=ids.asset_id(),
        project_id=p.id,
        asset_type="keyframe",
        name="分镜图",
        version=1,
        validity="current",
        file_path=_png(tmp_path, "kf"),
        source_job_id=job.id,
    )
    db.add(asset)
    db.commit()
    session = _session(db)
    step = _step(db, session.id, p.id)

    status = _route_job_result(
        db,
        step=step,
        job_id=job.id,
        result_payload={"job_id": job.id},
        session_id=session.id,
        project_id=p.id,
        goal=None,
    )
    db.refresh(step)

    assert status == "succeeded"
    assert step.error_code is None


def test_entity_job_verifies_assets_stage(db, tmp_path):
    p = _project(db)
    ch = Character(id=ids.character_id(), project_id=p.id, name="角色A")
    db.add(ch)
    db.commit()
    job = _job(db, p.id, job_type="generate_keyframe",
               params={"character_id": ch.id, "prompt": "p"})

    check = verify_job_artifact(db, job_id=job.id, project_id=p.id)
    assert check is not None and check.ok is False
    assert check.details["stage"] == "assets"

    asset = Asset(
        id=ids.asset_id(),
        project_id=p.id,
        asset_type="character",
        name="定妆图",
        version=1,
        validity="current",
        file_path=_png(tmp_path, "char"),
        source_job_id=job.id,
    )
    db.add(asset)
    db.flush()
    ch.portrait_asset_id = asset.id
    db.commit()

    check = verify_job_artifact(db, job_id=job.id, project_id=p.id)
    assert check is not None and check.ok is True


def test_unknown_job_type_skips_verification(db):
    p = _project(db)
    job = _job(db, p.id, job_type="cleanup_cache")

    assert verify_job_artifact(db, job_id=job.id, project_id=p.id) is None


def test_sync_parse_confirmation_requires_current_version(db):
    p = _project(db, confirmed=False)

    check = verify_sync_artifact(
        db, tool_name="confirm_parse", args={"project_id": p.id}, project_id=p.id
    )
    assert check is not None and check.ok is False

    pv = ParseVersion(
        id=ids.parse_version_id(),
        project_id=p.id,
        script_version_id=p.current_script_version_id,
        version=1,
        status="current",
        created_at=_now(),
    )
    db.add(pv)
    db.flush()
    p.current_parse_version_id = pv.id
    db.commit()

    check = verify_sync_artifact(
        db, tool_name="confirm_parse", args={"project_id": p.id}, project_id=p.id
    )
    assert check is not None and check.ok is True


def _goal_with_completed_plan(db, project_id, *, target_stage):
    session = _session(db)
    goal = AgentGoal(
        id=ids.agent_goal_id(),
        session_id=session.id,
        project_id=project_id,
        description="成片",
        goal_type="user_request",
        constraints={
            "goal_spec": {
                "target_stage": target_stage,
                "scope": {},
                "allow_regenerate": False,
                "budget": {},
                "source": "rules",
            }
        },
        status="active",
    )
    db.add(goal)
    db.flush()
    plan = AgentPlan(
        id=ids.agent_plan_id(),
        goal_id=goal.id,
        revision=1,
        status="running",
        metadata={"project_id": project_id},
    )
    db.add(plan)
    db.flush()
    step = AgentPlanStep(
        id=ids.agent_plan_step_id(),
        plan_id=plan.id,
        task_id="tsk_c8_verification",
        step_key="only:1",
        step_index=0,
        step_type="tool_call",
        tool_name="run_generate",
        description="唯一步骤",
        status="succeeded",
        args={},
        created_at=_now(),
    )
    db.add(step)
    db.commit()
    return goal


def test_goal_completion_requires_stage_readiness(db):
    p = _project(db)
    goal = _goal_with_completed_plan(db, p.id, target_stage="keyframes")

    completion = check_goal_completion(db, goal.id)

    assert completion["loop_status"] == "completed"
    assert completion["is_complete"] is False
    assert completion["pending_stage"] == "keyframes"
    assert any(b.startswith("stage_not_ready:") for b in completion["blockers"])


def test_goal_completion_with_ready_stage(db, tmp_path):
    p = _project(db)
    shot = _shot(db, p.id)
    job = _job(db, p.id, shot_id=shot.id)
    asset = Asset(
        id=ids.asset_id(),
        project_id=p.id,
        asset_type="keyframe",
        name="分镜图",
        version=1,
        validity="current",
        file_path=_png(tmp_path, "kf"),
        source_job_id=job.id,
    )
    db.add(asset)
    db.commit()
    goal = _goal_with_completed_plan(db, p.id, target_stage="keyframes")

    completion = check_goal_completion(db, goal.id)

    assert completion["is_complete"] is True
    assert completion["pending_stage"] is None
