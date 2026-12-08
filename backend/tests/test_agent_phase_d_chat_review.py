"""Phase D D7 验收：对话内审核在审核降级后的行为（2026-12 起审核仅留痕）。

背景（AG-64）：planner 不再插入 review_gate 步骤，因此
chat_review.waiting_review_step 恒返回 None，_handle_chat_review 也恒返回
(None, None)——对话不再接管审核答复，也不再向助手消息写入 review 载荷。

本文件按降级后的事实改写：
- 对话不返回 review / review_applied 载荷；
- 对话里的「都通过」「X 不行」不会写入任何审核结论；
- 审核留痕由 /api/projects/{id}/assets/{aid}/review 显式接口完成；
- 计划中 review_gate 步骤永不出现。
"""
from __future__ import annotations

from sqlalchemy import select

from app.models import Asset, Project
from app.models.agent import AgentGoal, AgentMessage, AgentPlan, AgentPlanStep
from tests.test_agent_phase_b_e2e import _session, env  # noqa: F401
from tests.test_agent_phase_c_e2e import _seed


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
            "content": row.content if row else "",
            "payload": dict(row.payload or {}),
        }
    finally:
        db.close()


def _assets(factory, project_id: str, asset_type: str | None = None) -> list[dict]:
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


def _start_goal(client, factory, *, characters: int = 2) -> tuple[str, str]:
    """经 /chat 发起「做完分镜图」，返回 (project_id, session_id)。"""
    project_id = _seed(factory, characters=characters, character_assets=characters, shots=1)
    _set_policy(factory, project_id, asset_review=True)
    session_id = _session(client, project_id)
    response = _chat(client, session_id, "做完这个项目的分镜图")
    payload = response["assistant_message"]["payload"] or {}
    assert payload.get("route_action") == "agent_runtime", payload
    return project_id, session_id


def test_chat_never_returns_review_payload(env):  # noqa: F811
    """降级后对话不再返回 review 载荷：等待只因生成审批，不因审核。"""
    client, factory = env["client"], env["factory"]
    _project_id, session_id = _start_goal(client, factory, characters=2)

    payload = _last_assistant(factory, session_id)["payload"]
    assert payload.get("review") is None, payload
    assert payload.get("review_applied") is None, payload
    assert payload.get("route_action") != "agent_review", payload


def test_approve_all_writes_nothing(env):  # noqa: F811
    """「都通过」不再写入任何审核结论：审核只能走显式 API。"""
    client, factory = env["client"], env["factory"]
    project_id, session_id = _start_goal(client, factory, characters=2)

    _chat(client, session_id, "都通过")

    payload = _last_assistant(factory, session_id)["payload"]
    assert payload.get("review_applied") in (None, []), payload
    assets = _assets(factory, project_id)
    assert assets
    assert all(a["review_status"] is None for a in assets)


def test_partial_reject_writes_nothing(env):  # noqa: F811
    """「角色1不行，脸太老了」不再写驳回结论与意见。"""
    client, factory = env["client"], env["factory"]
    project_id, session_id = _start_goal(client, factory, characters=2)

    target_name = next(
        (a["name"] for a in _assets(factory, project_id, "character") if a["name"]),
        "角色1",
    )
    _chat(client, session_id, f"{target_name}不行，脸太老了")

    assets = _assets(factory, project_id)
    assert all(a["review_status"] is None for a in assets)
    assert all((a["review_comment"] or "") == "" for a in assets)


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


def test_review_recorded_via_explicit_api(env):  # noqa: F811
    """审核留痕改由显式 API 完成：结论落库，且计划中无 review_gate 步骤。"""
    client, factory = env["client"], env["factory"]
    project_id, session_id = _start_goal(client, factory, characters=1)

    for asset in _assets(factory, project_id, "character"):
        if asset["validity"] != "current":
            continue
        response = client.post(
            f"/api/projects/{project_id}/assets/{asset['id']}/review",
            json={"action": "approve", "expected_version": asset["version"]},
        )
        assert response.status_code == 200, response.text

    refreshed = _assets(factory, project_id, "character")
    assert refreshed and all(a["review_status"] == "approved" for a in refreshed)
    assert all(a["reviewer"] for a in refreshed)

    db = factory()
    try:
        goal = db.scalars(
            select(AgentGoal).where(AgentGoal.session_id == session_id)
        ).first()
        assert goal is not None
        plan_ids = list(
            db.scalars(select(AgentPlan.id).where(AgentPlan.goal_id == goal.id)).all()
        )
        steps = (
            db.scalars(
                select(AgentPlanStep).where(AgentPlanStep.plan_id.in_(plan_ids))
            ).all()
            if plan_ids
            else []
        )
        assert all(s.step_type != "review_gate" for s in steps)
    finally:
        db.close()
