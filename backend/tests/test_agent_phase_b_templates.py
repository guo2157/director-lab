"""B7 遗留入口回归：goal_type → GoalSpec → 状态驱动计划。

B7 的最小计划模板已在 C3 被状态驱动 Planner 取代（模板函数已删除）。
本文件保留对「旧 goal_type 驱动的目标」这一兼容路径的回归覆盖：
AgentRuntime 通过 _goal_spec_for_planning 把 goal_type 转成 GoalSpec，
再由 planner.plan_for_goal 按项目真实状态生成计划。
"""
from __future__ import annotations

import hashlib
from datetime import datetime

from sqlalchemy import select

from app.models import (
    Asset, Character, Job, ParseVersion, Scene, ScriptVersion, Shot, Workflow, ids,
)
from app.models.agent import AgentPlanStep
from app.services import planner as planner_mod
from app.services.agent_runtime import _goal_spec_for_planning, run_agent_loop
from app.services.goal_manager import get_or_create_goal
from tests.agent_runtime_fixtures import mk_project


def _media_file(name: str) -> str:
    """写一个真实存在的占位图，返回相对 media_dir 的路径（assets_gate 会校验文件存在）。"""
    from app.core.config import get_settings

    media = get_settings().media_dir
    media.mkdir(parents=True, exist_ok=True)
    (media / name).write_bytes(b"x")
    return name


def _resolved_project(db, *, characters: int, with_assets: int = 0, shots: int = 0):
    p = mk_project(db, with_script=True, with_parse=True)
    # C1 口径：只有 status="current" 的解析版本才算「解析已确认」
    parse_version = db.get(ParseVersion, p.current_parse_version_id)
    parse_version.status = "current"
    now = datetime.now()
    script = db.get(ScriptVersion, p.current_script_version_id)
    h = hashlib.sha256(script.content_snapshot.encode("utf-8")).hexdigest()
    script.content_hash = h
    p.estimated_text_hash = h
    db.add(Job(id=ids.job_id(), project_id=p.id, job_type="parse", status="succeeded", created_at=now))
    db.flush()
    scene = Scene(id=ids.scene_id(), project_id=p.id, episode=1, seq=1, title="场景一")
    db.add(scene)
    db.flush()
    for idx in range(characters):
        c = Character(id=ids.character_id(), project_id=p.id, name=f"角色{idx + 1}")
        db.add(c)
        db.flush()
        if idx < with_assets:
            asset = Asset(
                id=ids.asset_id(), project_id=p.id, asset_type="character",
                name=f"角色{idx + 1}定妆图", version=1,
                file_path=_media_file(f"b7_char_{idx + 1}.png"),
                validity="current",
            )
            db.add(asset)
            db.flush()
            c.portrait_asset_id = asset.id
    baseline = Asset(
        id=ids.asset_id(), project_id=p.id, asset_type="scene", name="场景一基准图",
        version=1, file_path=_media_file("b7_scene_baseline.png"), validity="current",
    )
    db.add(baseline)
    db.flush()
    scene.baseline_asset_id = baseline.id
    for idx in range(shots):
        db.add(
            Shot(id=ids.shot_id(), scene_id=scene.id, episode=1, seq=idx + 1,
                 shot_kind="normal", duration=3)
        )
    # request_generate 需要 image 类工作流才能建任务
    db.add(
        Workflow(
            id=ids.workflow_id(), name="默认图像工作流", workflow_type="image",
            is_default=True, is_builtin=True, version=1, definition={},
        )
    )
    db.commit()
    return p


def _goal(db, project, *, goal_type: str, scope: str = "all", session: str):
    return get_or_create_goal(
        db,
        session_id=session,
        description=f"{goal_type} 测试",
        project_id=project.id,
        goal_type=goal_type,
        constraints={"scope": scope},
    )


def _steps(db, plan_id):
    return db.scalars(
        select(AgentPlanStep)
        .where(AgentPlanStep.plan_id == plan_id)
        .order_by(AgentPlanStep.step_index)
    ).all()


def _plan_for_legacy_goal(db, goal):
    spec = _goal_spec_for_planning(goal)
    assert spec is not None
    return planner_mod.plan_for_goal(db, goal, spec), spec


def test_assets_legacy_goal_plans_missing_only(db):
    project = _resolved_project(db, characters=3, with_assets=1)
    goal = _goal(db, project, goal_type="generate_assets", session="b7t1")
    db.commit()

    plan, _spec = _plan_for_legacy_goal(db, goal)
    report = planner_mod.validate_plan(plan, project_id=project.id, db=db)
    assert report.passed, report.to_dict()
    assert plan.metadata["frontier_stage"] == "assets"
    gen_steps = [s for s in plan.steps if s.tool_name == "request_generate"]
    assert len(gen_steps) == 2, [s.step_key for s in plan.steps]
    assert all(s.step_key.startswith("assets:character:") for s in gen_steps)
    # 资产是首个未完成阶段，前面没有可执行阶段 → 无占位、无 overview
    assert all(s.depends_on == [] for s in gen_steps)
    assert plan.metadata["remaining_count"] == 0


def test_assets_legacy_goal_all_present_completes(db, rt_sessionmaker):
    project = _resolved_project(db, characters=2, with_assets=2)
    _goal(db, project, goal_type="generate_assets", session="b7t2")
    db.commit()

    result = run_agent_loop(
        db, session_id="b7t2", description="生成所有角色资产",
        project_id=project.id, goal_type="generate_assets",
        constraints={"scope": "character"},
    )
    assert result.status == "completed", result.to_dict()
    assert result.completed_steps == 1  # 只有 overview
    db.expire_all()
    assert result.plan_id
    assert [s.tool_name for s in _steps(db, result.plan_id)] == ["project_overview"]


def test_keyframes_legacy_goal_plans_assets_first(db):
    project = _resolved_project(db, characters=2, with_assets=0, shots=2)
    goal = _goal(db, project, goal_type="generate_keyframes", session="b7t3")
    db.commit()

    plan, _spec = _plan_for_legacy_goal(db, goal)
    report = planner_mod.validate_plan(plan, project_id=project.id, db=db)
    assert report.passed, report.to_dict()
    # 资产未就绪 → 前沿是 assets，分镜图用占位步骤等待展开
    assert plan.metadata["frontier_stage"] == "assets"
    gen_steps = [s for s in plan.steps if s.tool_name == "request_generate"]
    assert len(gen_steps) == 2, [s.step_key for s in plan.steps]
    expand = [s for s in plan.steps if s.step_type == "stage_expand"]
    assert [s.step_key for s in expand] == ["expand:keyframes"]
    assert expand[0].depends_on == [s.step_key for s in gen_steps]


def test_batch_cap_and_continuation(db, rt_sessionmaker, monkeypatch):
    project = _resolved_project(db, characters=35, with_assets=0, shots=1)
    _goal(db, project, goal_type="generate_assets", session="b7t4")
    db.commit()

    first = run_agent_loop(
        db, session_id="b7t4", description="生成所有角色资产",
        project_id=project.id, goal_type="generate_assets",
        constraints={"scope": "character"},
    )
    # 35 个角色缺资产：第一批只规划 30 个（不关心审批/前置失败，只看计划规模）
    assert first.status in ("waiting_approval", "waiting_user", "partially_completed"), first.to_dict()
    db.expire_all()
    first_steps = _steps(db, first.plan_id)
    assert len([s for s in first_steps if s.tool_name == "request_generate"]) == 30
    assert len(first_steps) == 30  # 无 overview，仅 30 个生成步骤

    # 第一批 30 个实体真实产出资产（计划按项目状态生成，必须反映真实数据），
    # 步骤标 succeeded；下一次执行生成第二个 revision，只含剩余 5 步
    first_entity_ids = {
        s.args.get("entity_id") for s in first_steps if s.tool_name == "request_generate"
    }
    for s in first_steps:
        s.status = "succeeded"
    for cid in first_entity_ids:
        asset = Asset(
            id=ids.asset_id(), project_id=project.id, asset_type="character",
            name=f"{cid} 定妆图", version=1,
            file_path=_media_file(f"b7_cont_{cid}.png"), validity="current",
        )
        db.add(asset)
        db.flush()
        db.get(Character, cid).portrait_asset_id = asset.id
    db.commit()

    second = run_agent_loop(
        db, session_id="b7t4", description="生成所有角色资产",
        project_id=project.id, goal_type="generate_assets",
        constraints={"scope": "character"},
    )
    db.expire_all()
    assert second.plan_id != first.plan_id
    second_steps = _steps(db, second.plan_id)
    assert len([s for s in second_steps if s.tool_name == "request_generate"]) == 5
    assert all(s.status != "succeeded" for s in second_steps)
    # 已完成的单元不再出现（不再重做）
    assert not {s.args.get("entity_id") for s in second_steps} & first_entity_ids


def test_legacy_goal_steps_pass_validator(db):
    project = _resolved_project(db, characters=2, with_assets=0, shots=2)
    for goal_type in ("generate_assets", "generate_keyframes"):
        goal = _goal(db, project, goal_type=goal_type, session=f"b7v_{goal_type}")
        plan, _spec = _plan_for_legacy_goal(db, goal)
        report = planner_mod.validate_plan(plan, project_id=project.id, db=db)
        assert report.passed, (goal_type, report.to_dict())
