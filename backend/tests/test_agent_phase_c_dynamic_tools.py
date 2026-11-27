"""C6 验收测试：主对话的动态工具暴露。

覆盖：
- 按项目当前制作阶段裁剪尚不可用的只读工具
- 阶段未知时不过滤（保持旧行为）
- 有运行中 Goal 时额外暴露 get_agent_goal_status
- 写工具 / 高风险工具永不暴露
- get_agent_goal_status 工具实现（无目标 / 有目标）
- /chat 助手消息 payload 记录本轮暴露的工具（审计）
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.models import AgentSession, ids
from app.models.agent import AgentGoal
from app.services.agent_tools import TOOL_REGISTRY, execute_tool, get_allowed_tools


def test_stage_filter_hides_tools_not_yet_available():
    """parse 阶段还没出图/视频/合成：相关只读工具不应暴露。"""
    allowed = get_allowed_tools("query", project_stage="parse")
    assert "project_overview" in allowed
    assert "list_project_shots" in allowed
    assert "list_compositions" not in allowed
    assert "list_exports" not in allowed
    assert "get_clip_generation_progress" not in allowed


def test_stage_filter_keyframes_allows_upstream_only():
    """keyframes 阶段：镜头与关键帧进度可用，片段/合成/导出仍不可用。"""
    allowed = get_allowed_tools("query", project_stage="keyframes")
    assert "list_project_shots" in allowed
    assert "get_keyframe_generation_progress" in allowed
    assert "get_clip_generation_progress" in allowed
    assert "list_compositions" not in allowed
    assert "list_exports" not in allowed


def test_unknown_stage_keeps_full_readonly_set():
    """阶段未知（无项目/未解析到阶段）时不做裁剪，保持旧行为。"""
    allowed = get_allowed_tools("query", project_stage=None)
    assert {"list_compositions", "list_exports", "list_project_shots"} <= set(allowed)


def test_active_goal_exposes_goal_status_tool():
    """运行中的目标才暴露 get_agent_goal_status。"""
    without_goal = get_allowed_tools("query", project_stage="parse")
    assert "get_agent_goal_status" not in without_goal

    with_goal = get_allowed_tools("query", project_stage="parse", has_active_goal=True)
    assert "get_agent_goal_status" in with_goal


def test_write_and_high_risk_tools_never_exposed():
    """只读对话永不暴露写工具或高风险工具。"""
    allowed = get_allowed_tools("query", has_active_goal=True)
    for name in allowed:
        spec = TOOL_REGISTRY[name]
        assert spec["requires_approval"] is False
        assert spec.get("risk_level") != "high"

    assert TOOL_REGISTRY["get_agent_goal_status"]["permission"] == "read"
    assert TOOL_REGISTRY["get_agent_goal_status"]["risk_level"] == "low"
    assert TOOL_REGISTRY["get_agent_goal_status"]["side_effect"] is False


def _session(db, *, session_id: str | None = None) -> AgentSession:
    row = AgentSession(
        id=session_id or ids.agent_session_id(),
        title="C6 动态工具",
        status="active",
    )
    db.add(row)
    db.commit()
    return row


def test_goal_status_tool_without_goal(db):
    session = _session(db)

    result = execute_tool(db, "get_agent_goal_status", session_id=session.id)

    assert result.ok, result.error_message
    assert result.data["has_active_goal"] is False
    assert result.data["goal"] is None


def test_goal_status_tool_with_active_goal(db):
    session = _session(db)
    goal = AgentGoal(
        id=ids.agent_goal_id(),
        session_id=session.id,
        description="完成全部关键帧",
        goal_type="user_request",
        constraints={},
        status="active",
    )
    db.add(goal)
    db.commit()

    result = execute_tool(db, "get_agent_goal_status", session_id=session.id)

    assert result.ok, result.error_message
    assert result.data["has_active_goal"] is True
    assert result.data["goal_id"] == goal.id
    assert result.data["goal"]["description"] == "完成全部关键帧"


def test_goal_status_tool_rejects_unknown_session(db):
    result = execute_tool(db, "get_agent_goal_status", session_id="ags_not_exist")

    assert result.ok is False
    assert result.error_code == "agent_session_not_found"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'c6tools.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod, "SessionLocal", sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    )
    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


def test_chat_payload_records_exposed_tools(client, monkeypatch):
    """助手消息 payload 记录本轮按阶段裁剪后的工具清单。"""
    import app.api.v1.agent as agent_mod
    from app.services import agent_tools

    def fake_chat_messages(self, messages, *, json_mode=False, max_tokens=None):
        return "这是助手的回复"

    monkeypatch.setattr(agent_mod.LLMClient, "chat_messages", fake_chat_messages)
    monkeypatch.setattr(
        agent_tools, "get_allowed_tools", lambda *a, **k: ["project_overview"]
    )

    r = client.post("/api/projects", json={"name": "C6 项目", "aspect_ratio": "9:16"})
    assert r.status_code in (200, 201), r.text
    project_id = r.json()["id"]

    r = client.post(
        "/api/agent/sessions", json={"title": "C6 会话", "project_id": project_id}
    )
    session_id = r.json()["id"]

    r = client.post(f"/api/agent/sessions/{session_id}/chat", json={"content": "你好"})
    assert r.status_code == 200, r.text
    payload = r.json()["assistant_message"]["payload"]
    assert payload["exposed_tools"] == ["project_overview"]
