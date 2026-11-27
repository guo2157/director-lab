"""C3 验收测试：状态驱动 Planner（滚动展开 + track_job + stage_expand）。"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from app.models import (
    Asset,
    Character,
    ParseVersion,
    Project,
    Scene,
    ScriptVersion,
    Shot,
    ids,
)
from app.services.goal_spec import GoalScope, GoalSpec, attach_goal_spec
from app.services.planner import (
    MAX_STAGE_EXPANSIONS,
    plan_for_goal,
    save_plan,
    save_plan_steps,
    validate_plan,
)


def _now():
    return datetime.now()


def _png(tmp_path, name: str = "a") -> str:
    f = tmp_path / f"{name}_{ids.asset_id()}.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    return str(f)


def _project(db, *, with_script: bool = False, with_parse: bool = False, confirmed: bool = False) -> Project:
    p = Project(
        id=ids.project_id(),
        name="C3 计划测试项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(p)
    db.flush()
    if with_script:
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
    if with_parse:
        pv = ParseVersion(
            id=ids.parse_version_id(),
            project_id=p.id,
            script_version_id=p.current_script_version_id,
            version=1,
            status="current" if confirmed else "candidate",
            created_at=_now(),
        )
        db.add(pv)
        db.flush()
        if confirmed:
            p.current_parse_version_id = pv.id
    db.commit()
    return p


def _character(db, project_id: str, name: str, tmp_path=None):
    ent = Character(id=ids.character_id(), project_id=project_id, name=name)
    db.add(ent)
    db.flush()
    if tmp_path is not None:
        asset = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="character",
            name=f"{name}-定妆图",
            version=1,
            validity="current",
            file_path=_png(tmp_path, "char"),
        )
        db.add(asset)
        db.flush()
        ent.portrait_asset_id = asset.id
    db.commit()
    return ent


def _scene_with_shots(db, project_id: str, *, episode: int, seq: int, shot_count: int, tmp_path):
    scene = Scene(
        id=ids.scene_id(), project_id=project_id, title=f"第{episode}集场景", episode=episode, seq=seq
    )
    db.add(scene)
    db.flush()
    asset = Asset(
        id=ids.asset_id(),
        project_id=project_id,
        asset_type="scene",
        name=f"场景{episode}-{seq}-基准图",
        version=1,
        validity="current",
        file_path=_png(tmp_path, "scene"),
    )
    db.add(asset)
    db.flush()
    scene.baseline_asset_id = asset.id
    shots = []
    for i in range(shot_count):
        shot = Shot(
            id=ids.shot_id(),
            scene_id=scene.id,
            episode=episode,
            seq=i + 1,
            shot_kind="visual",
            duration=3,
        )
        db.add(shot)
        shots.append(shot)
    db.commit()
    return scene, shots


def _goal_obj(goal_id: str, project_id: str):
    return SimpleNamespace(goal_id=goal_id, project_id=project_id)


def _keys(plan) -> list[str]:
    return [s.step_key for s in plan.steps]


def test_acceptance_remaining_only(db, tmp_path):
    """已解析并确认、5 个角色中 2 个有资产、无分镜图：只补 3 个资产 + 两个阶段占位。"""
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _character(db, p.id, "有资产A", tmp_path)
    _character(db, p.id, "有资产B", tmp_path)
    missing = [_character(db, p.id, f"缺资产{i}") for i in range(3)]

    spec = GoalSpec(target_stage="clips")
    plan = plan_for_goal(db, _goal_obj(ids.agent_goal_id(), p.id), spec)

    keys = _keys(plan)
    assert plan.metadata["frontier_stage"] == "assets"
    assert keys == [
        f"assets:character:{m.id}" for m in missing
    ] + ["expand:keyframes", "expand:clips"]
    # 不重做已完成阶段
    assert not any(k.startswith("parse:") or k.startswith("parse_confirm:") for k in keys)
    # 已经在用的资产不重复生成
    for step in plan.steps:
        if step.tool_name == "request_generate":
            assert step.args["target"] == "character"
            assert step.args["entity_id"] in {m.id for m in missing}
    assert plan.metadata["remaining_count"] == 0
    assert validate_plan(plan, project_id=p.id, db=db).passed


def test_inflight_tracked_not_resubmitted(db, tmp_path):
    """在途资产生成任务只能跟踪，不能重复提交。"""
    from app.models import Job

    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    ent = _character(db, p.id, "生成中角色")
    job = Job(
        id=ids.job_id(),
        project_id=p.id,
        job_type="generate_keyframe",
        status="running",
        params={"__character_id__": ent.id},
        created_at=_now(),
    )
    db.add(job)
    db.commit()

    spec = GoalSpec(target_stage="assets")
    plan = plan_for_goal(db, _goal_obj(ids.agent_goal_id(), p.id), spec)

    assert [s.step_type for s in plan.steps] == ["track_job"]
    step = plan.steps[0]
    assert step.job_id == job.id
    assert step.tool_name == ""
    assert validate_plan(plan, project_id=p.id, db=db).passed

    save_plan(db, plan)
    save_plan_steps(db, plan)
    db.commit()
    from app.models.agent import AgentPlanStep

    rows = db.query(AgentPlanStep).filter(AgentPlanStep.plan_id == plan.plan_id).all()
    assert rows[0].status == "waiting_job"
    assert rows[0].job_id == job.id


def test_stop_before_respected(db, tmp_path):
    """stop_before 之后的阶段不进入计划。"""
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _scene_with_shots(db, p.id, episode=1, seq=1, shot_count=1, tmp_path=tmp_path)

    spec = GoalSpec(target_stage="clips", stop_before=["clips"])
    plan = plan_for_goal(db, _goal_obj(ids.agent_goal_id(), p.id), spec)

    keys = _keys(plan)
    assert plan.metadata["frontier_stage"] == "keyframes"
    assert keys and all(k.startswith("keyframes:") for k in keys)
    assert not any(k.startswith("clips:") or k == "expand:clips" for k in keys)


def test_blocked_by_script_review_waits_user(db, tmp_path):
    """剧本审核被拒：只生成一个澄清步骤，不推进任何工具。"""
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    p.settings = {"script_review": {"status": "rejected", "reviewed_version": 1}}
    db.commit()

    spec = GoalSpec(target_stage="assets")
    plan = plan_for_goal(db, _goal_obj(ids.agent_goal_id(), p.id), spec)

    assert len(plan.steps) == 1
    step = plan.steps[0]
    assert step.step_type == "clarification"
    assert "审核" in step.args["message"]
    assert "clarification" in plan.metadata


def test_no_project_shots_before_parse(db, tmp_path):
    """未解析项目：计划从解析开始，不出现任何分镜步骤。"""
    p = _project(db, with_script=True)

    spec = GoalSpec(target_stage="keyframes")
    plan = plan_for_goal(db, _goal_obj(ids.agent_goal_id(), p.id), spec)

    keys = _keys(plan)
    assert plan.metadata["frontier_stage"] == "parse"
    assert keys[0].startswith("parse:")
    assert plan.steps[0].tool_name == "analyze_script"
    assert not any(k.startswith("keyframes:") for k in keys)
    assert {"expand:parse_confirm", "expand:assets", "expand:keyframes"} <= set(keys)


def test_expand_creates_new_revision_and_carries_over(db, tmp_path):
    """stage_expand 触发重算：新 revision、父计划关联、旧计划 superseded。"""
    from app.models.agent import AgentGoal, AgentPlan, AgentPlanStep
    from app.services.agent_runtime import _expand_stage_plan

    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _scene, shots = _scene_with_shots(
        db, p.id, episode=1, seq=1, shot_count=2, tmp_path=tmp_path
    )

    spec = GoalSpec(target_stage="clips")
    goal_id = ids.agent_goal_id()
    goal_row = AgentGoal(
        id=goal_id,
        session_id=ids.agent_session_id(),
        project_id=p.id,
        description="做完这个项目的分镜视频",
        goal_type="user_request",
        constraints=attach_goal_spec({}, spec),
        status="active",
    )
    db.add(goal_row)
    db.commit()

    plan = plan_for_goal(db, _goal_obj(goal_id, p.id), spec)
    assert _keys(plan) == [
        f"keyframes:shot:{s.id}" for s in shots
    ] + ["expand:clips"]
    save_plan(db, plan)
    save_plan_steps(db, plan)
    db.commit()

    # 分镜图完成（直接落产物，模拟前面步骤已跑完）
    from app.models import Job

    for shot in shots:
        job = Job(
            id=ids.job_id(),
            project_id=p.id,
            job_type="generate_keyframe",
            status="succeeded",
            shot_id=shot.id,
            params={},
            created_at=_now(),
        )
        db.add(job)
        db.flush()
        asset = Asset(
            id=ids.asset_id(),
            project_id=p.id,
            asset_type="keyframe",
            name=f"{shot.id}-分镜图",
            version=1,
            validity="current",
            file_path=_png(tmp_path, "kf"),
            source_job_id=job.id,
        )
        db.add(asset)
        db.flush()
        shot.keyframe_asset_id = asset.id
    db.commit()

    expand_row = (
        db.query(AgentPlanStep)
        .filter(AgentPlanStep.plan_id == plan.plan_id, AgentPlanStep.step_type == "stage_expand")
        .one()
    )
    assert expand_row.status == "pending"

    new_plan = _expand_stage_plan(
        db, goal=_goal_obj(goal_id, p.id), plan=plan, step_id=expand_row.id
    )
    db.commit()

    assert new_plan is not None
    assert new_plan.revision == plan.revision + 1
    assert new_plan.metadata["frontier_stage"] == "clips"
    assert all(k.startswith("clips:") for k in _keys(new_plan))
    new_row = db.get(AgentPlan, new_plan.plan_id)
    assert new_row.parent_plan_id == plan.plan_id
    old_row = db.get(AgentPlan, plan.plan_id)
    assert old_row.status == "superseded"
    # 展开占位步骤被标记成功并指向新计划
    db.refresh(expand_row)
    assert expand_row.status == "succeeded"
    assert expand_row.result["expanded_plan_id"] == new_plan.plan_id


def test_expansion_limit(db, tmp_path):
    """展开次数超限：占位步骤失败，计划不再重算。"""
    from app.models.agent import AgentGoal, AgentPlanStep
    from app.services.agent_runtime import _expand_stage_plan

    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _scene_with_shots(db, p.id, episode=1, seq=1, shot_count=1, tmp_path=tmp_path)

    spec = GoalSpec(target_stage="clips")
    goal_id = ids.agent_goal_id()
    goal_row = AgentGoal(
        id=goal_id,
        session_id=ids.agent_session_id(),
        project_id=p.id,
        description="做完这个项目的分镜视频",
        goal_type="user_request",
        constraints=attach_goal_spec({"expansion_count": MAX_STAGE_EXPANSIONS}, spec),
        status="active",
    )
    db.add(goal_row)
    db.commit()

    plan = plan_for_goal(db, _goal_obj(goal_id, p.id), spec)
    save_plan(db, plan)
    save_plan_steps(db, plan)
    db.commit()

    expand_row = (
        db.query(AgentPlanStep)
        .filter(AgentPlanStep.plan_id == plan.plan_id, AgentPlanStep.step_type == "stage_expand")
        .one()
    )
    result = _expand_stage_plan(
        db, goal=_goal_obj(goal_id, p.id), plan=plan, step_id=expand_row.id
    )
    db.commit()

    assert result is None
    db.refresh(expand_row)
    assert expand_row.status == "failed"
    assert expand_row.error_code == "expansion_limit"


def test_deterministic_plan(db, tmp_path):
    """同状态 + 同 GoalSpec → 计划结构完全一致。"""
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _character(db, p.id, "A", tmp_path)
    _character(db, p.id, "B")

    spec = GoalSpec(target_stage="clips")
    goal = _goal_obj(ids.agent_goal_id(), p.id)
    first = plan_for_goal(db, goal, spec).to_dict()
    second = plan_for_goal(db, goal, spec).to_dict()

    for item in (first, second):
        item.pop("plan_id", None)
        item["metadata"].pop("created_at", None)
    assert first == second


def test_scope_episode_filter(db, tmp_path):
    """按集过滤：只展开指定集的分镜单元。"""
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _scene_with_shots(db, p.id, episode=1, seq=1, shot_count=2, tmp_path=tmp_path)
    _scene_with_shots(db, p.id, episode=2, seq=2, shot_count=2, tmp_path=tmp_path)

    spec = GoalSpec(target_stage="clips", scope=GoalScope(episodes=[1]))
    plan = plan_for_goal(db, _goal_obj(ids.agent_goal_id(), p.id), spec)

    keys = _keys(plan)
    assert plan.metadata["frontier_stage"] == "keyframes"
    shot_steps = [s for s in plan.steps if s.tool_name == "request_generate"]
    assert len(shot_steps) == 2
    assert all(s.args["target"] == "keyframe" for s in shot_steps)
    assert "expand:clips" in keys
