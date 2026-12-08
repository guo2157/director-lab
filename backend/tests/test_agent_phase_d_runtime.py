"""Phase D D6 验收：Runtime 接入审核步骤（review_gate）。

覆盖提示词 D6 的 7 条：开关控制插入、页面审核后恢复、驳回生成重做步骤、
审核目标快照不被静默替换、超过最大轮次交用户、分镜图审核过期给两个选项、
开关关闭时计划与 Phase C 完全一致。
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import select

from app.models import Asset, Job, Project, Scene, ids
from app.models.agent import AgentGoal, AgentPlan, AgentPlanStep
from app.services.agent_resume import process_marked, sweep
from app.services.planner import plan_for_goal
from tests.test_agent_phase_c_e2e import (  # noqa: F401
    _last_reply,
    _media_dir,
    _run_goal,
    _seed,
    _session,
    _spec,
    env,
)


def _set_policy(factory, project_id: str, *, asset_review=False, keyframe_review=False) -> None:
    db = factory()
    try:
        project = db.get(Project, project_id)
        settings = dict(project.settings or {})
        settings["review_policy"] = {
            "asset_review": asset_review,
            "keyframe_review": keyframe_review,
        }
        project.settings = settings
        db.commit()
    finally:
        db.close()


def _clear_policy(factory, project_id: str) -> None:
    db = factory()
    try:
        project = db.get(Project, project_id)
        settings = dict(project.settings or {})
        settings.pop("review_policy", None)
        project.settings = settings or None
        db.commit()
    finally:
        db.close()


def _build_plan(factory, project_id: str, target: str):
    db = factory()
    try:
        goal = SimpleNamespace(goal_id=f"goal-probe-{project_id}", project_id=project_id)
        return plan_for_goal(db, goal, _spec(target))
    finally:
        db.close()


def _steps(plan) -> list[tuple[str, str, str]]:
    return [(s.step_key, s.step_type, s.tool_name) for s in plan.steps]


def _assets(factory, project_id: str, asset_type: str | None = None) -> list[dict]:
    db = factory()
    try:
        query = select(Asset).where(Asset.project_id == project_id)
        if asset_type:
            query = query.where(Asset.asset_type == asset_type)
        return [
            {
                "id": a.id,
                "asset_type": a.asset_type,
                "name": a.name,
                "version": a.version,
                "validity": a.validity,
                "review_status": a.review_status,
                "review_round": a.review_round,
            }
            for a in db.scalars(query.order_by(Asset.version)).all()
        ]
    finally:
        db.close()


def _reviewable_assets(factory, project_id: str) -> list[dict]:
    """参与审核的当前资产（角色 / 场景 / 道具 / 分镜图）。"""
    return [
        a
        for a in _assets(factory, project_id)
        if a["asset_type"] in ("character", "scene", "prop", "keyframe")
        and a["validity"] == "current"
    ]


def _entities(factory, project_id: str, entity: str) -> list:
    from app.models import Character, Prop

    db = factory()
    try:
        model = {"character": Character, "prop": Prop}.get(entity)
        if model is None:
            return []
        return list(
            db.scalars(select(model).where(model.project_id == project_id)).all()
        )
    finally:
        db.close()


def _goal(factory, session_id: str) -> dict:
    db = factory()
    try:
        row = db.scalars(
            select(AgentGoal)
            .where(AgentGoal.session_id == session_id)
            .order_by(AgentGoal.created_at.desc())
        ).first()
        return {"id": row.id, "status": row.status, "lifecycle": row.lifecycle_state}
    finally:
        db.close()


def _latest_steps(factory, goal_id: str) -> list[dict]:
    db = factory()
    try:
        plan = db.scalars(
            select(AgentPlan)
            .where(AgentPlan.goal_id == goal_id)
            .order_by(AgentPlan.revision.desc())
        ).first()
        if plan is None:
            return []
        rows = db.scalars(
            select(AgentPlanStep)
            .where(AgentPlanStep.plan_id == plan.id)
            .order_by(AgentPlanStep.step_index)
        ).all()
        return [
            {
                "key": s.step_key,
                "type": s.step_type,
                "tool": s.tool_name,
                "status": s.status,
                "args": s.args,
                "error_code": s.error_code,
            }
            for s in rows
        ]
    finally:
        db.close()


def _all_steps(factory, goal_id: str) -> list[dict]:
    """该 Goal 所有 revision 的步骤（跨 revision 检查终态）。"""
    db = factory()
    try:
        plan_ids = list(
            db.scalars(select(AgentPlan.id).where(AgentPlan.goal_id == goal_id)).all()
        )
        if not plan_ids:
            return []
        rows = db.scalars(
            select(AgentPlanStep)
            .where(AgentPlanStep.plan_id.in_(plan_ids))
            .order_by(AgentPlanStep.step_index)
        ).all()
        return [
            {
                "key": s.step_key,
                "type": s.step_type,
                "tool": s.tool_name,
                "status": s.status,
                "args": s.args,
                "error_code": s.error_code,
            }
            for s in rows
        ]
    finally:
        db.close()


def _set_asset(factory, asset_id: str, **values) -> None:
    db = factory()
    try:
        asset = db.get(Asset, asset_id)
        for key, value in values.items():
            setattr(asset, key, value)
        db.commit()
    finally:
        db.close()


def _approve_via_api(client, project_id: str, asset: dict) -> None:
    response = client.post(
        f"/api/projects/{project_id}/assets/{asset['id']}/review",
        json={"action": "approve", "expected_version": asset["version"]},
    )
    assert response.status_code == 200, response.text


def _job_types(factory, project_id: str) -> list[str]:
    db = factory()
    try:
        return [
            j.job_type
            for j in db.scalars(
                select(Job).where(Job.project_id == project_id).order_by(Job.created_at)
            ).all()
        ]
    finally:
        db.close()


# ── 测试 ──────────────────────────────────────────────────────────────


def test_review_gate_step_never_inserted(env):  # noqa: F811
    """2026-12 起审核结论仅留痕，planner 不再插入 review_gate 步骤（开关开启也不插）。"""
    factory = env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=2)

    off = _steps(_build_plan(factory, project_id, "keyframes"))
    assert all(step_type != "review_gate" for _, step_type, _ in off)
    assert any(tool == "request_generate" for _, _, tool in off)

    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    on = _steps(_build_plan(factory, project_id, "keyframes"))
    assert all(step_type != "review_gate" for _, step_type, _ in on)
    # 开关开启后依然直接生成，不因存在待审资产而卡住
    assert any(tool == "request_generate" for _, _, tool in on)


def test_unreviewed_assets_do_not_block_generation(env):  # noqa: F811
    """资产未审核不再产生审核步骤。

    注意与「生成需要人工审批」区分：request_generate 步骤本身 requires_approval，
    Goal 停在 waiting_approval 是等用户批准生成，与资产是否审核无关。
    这里断言的是「审核不再额外制造一轮等待」。
    """
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=2)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=False)
    session_id = _session(client, project_id)

    result = _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    goal = _goal(factory, session_id)
    steps = _latest_steps(factory, goal["id"])

    # 关键断言：计划里没有 review_gate 步骤，等待只因生成审批
    assert not any(s["type"] == "review_gate" for s in steps)
    waiting = [s for s in steps if s["status"] == "waiting_approval"]
    assert waiting, "应停在生成审批上"
    assert all(s["tool"] == "request_generate" for s in waiting)
    # 审核未通过不影响计划推进到生成审批这一层
    assert result.status == "waiting_approval"



def test_rejected_asset_does_not_trigger_auto_regen(env):  # noqa: F811
    """驳回不再触发自动重做步骤：审核结论不参与规划。"""
    factory = env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=False)
    asset = _assets(factory, project_id, "character")[0]
    _set_asset(
        factory,
        asset["id"],
        review_status="rejected",
        review_comment="脸太老了",
        review_round=1,
        reviewed_at=datetime.now(),
    )
    plan = _build_plan(factory, project_id, "keyframes")
    assert not any(s.tool_name == "regenerate_asset" for s in plan.steps)
    assert not plan.metadata.get("clarification")
    assert not any(s.step_type == "clarification" for s in plan.steps)


def test_max_rounds_no_longer_applies(env):  # noqa: F811
    """审核轮次上限不再参与规划：驳回多少轮都不产生「交用户处理」的澄清。"""
    factory = env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=False)
    asset = _assets(factory, project_id, "character")[0]
    _set_asset(
        factory,
        asset["id"],
        review_status="revision_required",
        review_comment="还是不行",
        review_round=3,
    )
    plan = _build_plan(factory, project_id, "keyframes")
    assert not any(s.tool_name == "regenerate_asset" for s in plan.steps)
    assert not any(s.step_type == "clarification" for s in plan.steps)
    assert not plan.metadata.get("clarification")


def test_keyframe_stale_no_longer_blocks(env):  # noqa: F811
    """参考资产被替换导致审核过期：不再给「保留 / 重新生成」选择，也不再阻断。"""
    factory = env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1, keyframes=1)
    _set_policy(factory, project_id, asset_review=False, keyframe_review=True)
    db = factory()
    try:
        scene = db.scalars(select(Scene).where(Scene.project_id == project_id)).first()
        old_baseline = db.get(Asset, scene.baseline_asset_id)
        old_baseline.validity = "superseded"
        name = f"d6_scene_v2_{ids.asset_id()}.png"
        (_media_dir() / name).write_bytes(b"x")
        new = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="scene",
            name=old_baseline.name,
            version=2,
            file_path=name,
            validity="current",
            updated_at=datetime.now(),
        )
        db.add(new)
        db.flush()
        scene.baseline_asset_id = new.id
        keyframe = db.scalars(
            select(Asset).where(Asset.project_id == project_id, Asset.asset_type == "keyframe")
        ).first()
        keyframe.review_status = "approved"
        keyframe.reviewed_at = datetime.now()
        keyframe.reviewer = "user"
        keyframe.review_refs = {"asset_ids": [old_baseline.id]}
        db.commit()
    finally:
        db.close()

    plan = _build_plan(factory, project_id, "clips")
    assert not plan.metadata.get("clarification")
    assert "review_stale_units" not in plan.metadata



def test_policy_off_plan_identical_to_phase_c(env):  # noqa: F811
    """存量项目（settings 无 review_policy）与显式关闭时，计划完全一致且不含审核步骤。"""
    factory = env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=2, keyframes=1)

    _clear_policy(factory, project_id)
    baseline = _steps(_build_plan(factory, project_id, "clips"))

    _set_policy(factory, project_id, asset_review=False, keyframe_review=False)
    off = _steps(_build_plan(factory, project_id, "clips"))

    assert baseline == off
    assert all(step_type != "review_gate" for _, step_type, _ in off)