"""Phase D D7 验收：在对话中审核。

覆盖提示词 D7 的 5 条：只作用于展示过的版本、部分驳回带意见、名称歧义只澄清不写、
不在等待审核时不接管、reviewer 记为 user:chat。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from app.models import Asset, Project, ids
from app.models.agent import AgentGoal, AgentMessage, AgentPlan, AgentPlanStep
from app.services import chat_review
from tests.test_agent_phase_b_e2e import _session, env  # noqa: F401
from tests.test_agent_phase_c_e2e import _media_dir, _seed


def _set_policy(factory, project_id: str, *, asset_review=True, keyframe_review=False) -> None:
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


def _chat(client, session_id: str, content: str) -> dict:
    response = client.post(f"/api/agent/sessions/{session_id}/chat", json={"content": content})
    assert response.status_code == 200, response.text
    return response.json()


def _last_assistant(factory, session_id: str) -> dict:
    db = factory()
    try:
        row = db.scalars(
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id, AgentMessage.role == "assistant")
            .order_by(AgentMessage.seq.desc())
        ).first()
        return {
            "content": row.content,
            "payload": dict(row.payload or {}),
        }
    finally:
        db.close()


def _assets(factory, project_id: str, asset_type: str | None = None) -> list[dict]:
    """项目资产；asset_type 为空时返回全部（审核快照里同时含角色与场景基准图）。"""
    db = factory()
    try:
        query = select(Asset).where(Asset.project_id == project_id)
        if asset_type:
            query = query.where(Asset.asset_type == asset_type)
        rows = db.scalars(query.order_by(Asset.name)).all()
        return [
            {
                "id": a.id,
                "name": a.name,
                "version": a.version,
                "validity": a.validity,
                "review_status": a.review_status,
                "reviewer": a.reviewer,
                "review_comment": a.review_comment,
                "review_round": a.review_round,
            }
            for a in rows
        ]
    finally:
        db.close()


def _start_waiting_review(client, factory, *, characters: int = 2) -> tuple[str, str]:
    """经 /chat 推进到「资产待审核」并返回 (project_id, session_id)。

    必须走 /chat：只有该分支会把「展示给用户的审核版本」写进助手消息 payload。
    目标阶段取 keyframes：审核通过后还能验证「自动进入下一阶段」。
    """
    project_id = _seed(factory, characters=characters, character_assets=characters, shots=1)
    _set_policy(factory, project_id, asset_review=True)
    session_id = _session(client, project_id)
    # env fixture 的意图桩把「生成」判成 asset.generate；「做完分镜图」会由
    # goal_spec 的关键词规则命中 keyframes（资产只是中间阶段），正是 D7 要覆盖的场景。
    response = _chat(client, session_id, "做完这个项目的分镜图")
    payload = response["assistant_message"]["payload"] or {}
    assert payload.get("route_action") == "agent_runtime", payload
    assert payload.get("lifecycle_state") == "waiting_approval", payload
    assert payload.get("review"), payload
    return project_id, session_id


def test_approve_all_applies_only_shown_versions(env):  # noqa: F811
    """「都通过」只作用于展示过的版本；展示后又产生新版本的实体不被通过。"""
    client, factory = env["client"], env["factory"]
    project_id, session_id = _start_waiting_review(client, factory, characters=2)

    shown = _last_assistant(factory, session_id)
    review = shown["payload"]["review"]
    assert review and len(review["targets"]) >= 2

    # 展示之后，某个角色被页面上重新生成并采用（新行 current，旧行 superseded）
    target = review["targets"][0]
    db = factory()
    try:
        old = db.get(Asset, target["asset_id"])
        old.validity = "superseded"
        name = f"d7_char_v2_{ids.asset_id()}.png"
        (_media_dir() / name).write_bytes(b"x")
        db.add(
            Asset(
                id=ids.asset_id(),
                project_id=project_id,
                asset_type=old.asset_type,
                name=old.name,
                version=old.version + 1,
                file_path=name,
                validity="current",
                updated_at=datetime.now(),
            )
        )
        db.commit()
    finally:
        db.close()

    _chat(client, session_id, "都通过")

    assets = {a["id"]: a for a in _assets(factory, project_id)}
    # 被替换的那一版没有被通过（快照版本已非 current，接口拒绝）
    assert assets[target["asset_id"]]["review_status"] is None
    # 其余展示项都已通过
    for item in review["targets"][1:]:
        assert assets[item["asset_id"]]["review_status"] == "approved"
    assert "未按旧版本审核" in _last_assistant(factory, session_id)["content"]


def test_partial_reject_with_comment(env):  # noqa: F811
    """「角色1不行，脸太老了」→ 只有角色1 被驳回，意见落库。"""
    client, factory = env["client"], env["factory"]
    project_id, session_id = _start_waiting_review(client, factory, characters=2)
    review = _last_assistant(factory, session_id)["payload"]["review"]
    names = [t["name"] for t in review["targets"]]
    target_name = next(n for n in names if n.startswith("角色"))
    target = next(t for t in review["targets"] if t["name"] == target_name)

    _chat(client, session_id, f"{target_name}不行，脸太老了")

    assets = {a["id"]: a for a in _assets(factory, project_id)}
    assert assets[target["asset_id"]]["review_status"] == "rejected"
    assert "脸太老了" in (assets[target["asset_id"]]["review_comment"] or "")
    others = [t for t in review["targets"] if t["asset_id"] != target["asset_id"]]
    for item in others:
        assert assets[item["asset_id"]]["review_status"] is None


def test_ambiguous_name_asks_clarification_and_writes_nothing(env):  # noqa: F811
    """点名对象匹配不到 → 不写任何审核结论，只回复澄清。"""
    client, factory = env["client"], env["factory"]
    project_id, session_id = _start_waiting_review(client, factory, characters=2)
    before = {a["id"]: a["review_status"] for a in _assets(factory, project_id)}

    _chat(client, session_id, "张三不行，太丑了")

    after = {a["id"]: a["review_status"] for a in _assets(factory, project_id)}
    assert before == after
    assert all(v is None for v in after.values())
    assert "没有在刚才展示的审核项里认出" in _last_assistant(factory, session_id)["content"]


def test_not_waiting_review_ignored(env):  # noqa: F811
    """不在等待审核时，「可以」不按审核通过处理（仍走原链路）。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1)
    _set_policy(factory, project_id, asset_review=False, keyframe_review=False)
    session_id = _session(client, project_id)

    response = _chat(client, session_id, "可以")
    payload = response["assistant_message"]["payload"] or {}
    assert payload.get("route_action") != "agent_review"
    assert payload.get("review_applied") in (None, [])

    assets = _assets(factory, project_id)
    assert all(a["review_status"] is None for a in assets)


def test_reviewer_recorded_as_chat(env):  # noqa: F811
    """通过对话审核的资产，reviewer 记为 user:chat，并驱动 Runtime 继续。"""
    client, factory = env["client"], env["factory"]
    project_id, session_id = _start_waiting_review(client, factory, characters=1)
    review = _last_assistant(factory, session_id)["payload"]["review"]
    assert review["targets"]

    _chat(client, session_id, "都通过")

    assets = {a["id"]: a for a in _assets(factory, project_id)}
    for item in review["targets"]:
        assert assets[item["asset_id"]]["reviewer"] == chat_review.REVIEWER_CHAT

    # 审核通过后 tick 推进：审核步骤终态为 succeeded，且计划已进入分镜图阶段
    db = factory()
    try:
        goal = db.scalars(
            select(AgentGoal).where(AgentGoal.session_id == session_id)
        ).first()
        plans = db.scalars(select(AgentPlan).where(AgentPlan.goal_id == goal.id)).all()
        assert plans
        steps = db.scalars(
            select(AgentPlanStep)
            .join(AgentPlan, AgentPlan.id == AgentPlanStep.plan_id)
            .where(AgentPlan.goal_id == goal.id)
        ).all()

        # 审核步骤应被 tick 推进到 succeeded（说明对话结束后确实驱动了 Runtime）
        assert any(
            s.step_type == "review_gate" and s.status == "succeeded" for s in steps
        )
        # 意图桩把本句判为 asset.generate，目标阶段即 assets；全部通过后计划应到终态，
        # 不再停留在等待人工审核。
        assert goal.lifecycle_state == "completed", goal.lifecycle_state
    finally:
        db.close()