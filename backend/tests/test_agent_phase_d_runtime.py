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


def test_review_step_inserted_only_when_policy_on(env):  # noqa: F811
    """开关关闭时没有审核步骤；开启后资产阶段先等审核，不再重复提交生成。"""
    factory = env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=2)

    off = _build_plan(factory, project_id, "keyframes")
    assert all(step_type != "review_gate" for _, step_type, _ in _steps(off))
    assert any(tool == "request_generate" for _, _, tool in _steps(off))

    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    on = _build_plan(factory, project_id, "keyframes")
    review_steps = [s for s in on.steps if s.step_type == "review_gate"]
    assert len(review_steps) == 1
    assert review_steps[0].args["stage"] == "assets"
    entity_ids = {t["entity_id"] for t in review_steps[0].args["review_targets"]}
    assert {c.id for c in _entities(factory, project_id, "character")} <= entity_ids
    assert len(review_steps[0].args["review_targets"]) == 3  # 2 个角色 + 1 个场景基准图
    # 已有资产不得再出现在生成步骤里
    assert not any(s.tool_name == "request_generate" for s in on.steps)


def test_waiting_review_then_approve_resumes(env):  # noqa: F811
    """资产全部待审 → waiting_approval，无分镜图 Job；页面审核后自动进入分镜图阶段。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=2)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=False)
    session_id = _session(client, project_id)

    result = _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    assert result.status == "waiting_approval", result.message
    assert "等待人工审核" in result.message

    goal = _goal(factory, session_id)
    assert goal["lifecycle"] == "waiting_approval"
    assert _job_types(factory, project_id).count("generate_keyframe") == 0

    steps = _latest_steps(factory, goal["id"])
    review_step = next(s for s in steps if s["type"] == "review_gate")
    assert review_step["status"] == "waiting_approval"
    snapshot_ids = {t["asset_id"] for t in review_step["args"]["review_targets"]}
    assert snapshot_ids == {a["id"] for a in _reviewable_assets(factory, project_id)}

    for asset in _reviewable_assets(factory, project_id):
        _approve_via_api(client, project_id, asset)

    assert process_marked(factory) >= 1
    all_steps = _all_steps(factory, goal["id"])
    # 审核步骤终态为 succeeded（可能位于上一 revision）
    assert any(s["type"] == "review_gate" and s["status"] == "succeeded" for s in all_steps)
    # 审核通过后进入分镜图阶段（生成需要审批）
    assert any(s["tool"] == "request_generate" and s["status"] == "waiting_approval" for s in all_steps)


def test_reject_generates_regenerate_step_with_approval(env):  # noqa: F811
    """驳回 → 生成 regenerate_asset 步骤，且该步骤需要审批。"""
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
    regen = [s for s in plan.steps if s.tool_name == "regenerate_asset"]
    assert len(regen) == 1
    step = regen[0]
    assert step.requires_approval is True
    assert step.args["asset_id"] == asset["id"]
    assert step.args["project_id"] == project_id
    assert step.preconditions and "脸太老了" in str(step.preconditions[0].get("detail"))


def test_review_targets_snapshot_not_silently_replaced(env):  # noqa: F811
    """等待审核期间实体产生新版本 → 快照中的 asset_id 不变，步骤转 waiting_user。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=False)
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    goal = _goal(factory, session_id)
    old = next(a for a in _assets(factory, project_id, "character"))
    before = next(s for s in _latest_steps(factory, goal["id"]) if s["type"] == "review_gate")
    assert old["id"] in {t["asset_id"] for t in before["args"]["review_targets"]}

    # 模拟页面上重新生成并采用了新版本：旧行 superseded，新行 current
    name = f"d6_char_v2_{ids.asset_id()}.png"
    (_media_dir() / name).write_bytes(b"x")
    db = factory()
    try:
        row = db.get(Asset, old["id"])
        row.validity = "superseded"
        new = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="character",
            name=row.name,
            version=2,
            file_path=name,
            validity="current",
            updated_at=datetime.now(),
        )
        db.add(new)
        db.commit()
        new_id = new.id
    finally:
        db.close()

    sweep(factory)
    process_marked(factory)

    after = next(s for s in _latest_steps(factory, goal["id"]) if s["type"] == "review_gate")
    # 快照没有被静默替换
    assert old["id"] in {t["asset_id"] for t in after["args"]["review_targets"]}
    assert new_id not in {t["asset_id"] for t in after["args"]["review_targets"]}
    assert after["status"] == "waiting_user"
    assert after["error_code"] == "review_targets_expired"
    assert new_id != old["id"]


def test_max_rounds_goes_waiting_user(env):  # noqa: F811
    """驳回轮次达到上限 → 不再自动重做，交用户在资产库处理。"""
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
    clarification = [s for s in plan.steps if s.step_type == "clarification"]
    assert clarification
    assert "手动" in clarification[0].description
    assert "资产库" in plan.metadata["clarification"]


def test_keyframe_stale_waits_user_with_options(env):  # noqa: F811
    """参考资产被替换 → 分镜图审核过期 → 计划给「保留 / 重新生成」两个选项。"""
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
        old_id = old_baseline.id
    finally:
        db.close()

    plan = _build_plan(factory, project_id, "clips")
    message = plan.metadata.get("clarification") or ""
    assert "审核已过期" in message
    assert "保留" in message and "重新生成" in message
    stale_unit = plan.metadata["review_stale_units"][0]
    assert stale_unit["extra"]["asset_id"]
    assert "v1" in stale_unit["extra"]["detail"] and "v2" in stale_unit["extra"]["detail"]
    assert old_id != stale_unit["extra"]["asset_id"]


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