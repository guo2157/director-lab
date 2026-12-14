"""MC1b：对话链路的 LLM 调用预算。

计划口径（media-chat-plan.md §8 MC1）：每条消息最多 1 次分类 + 1 次主对话。
这里用计数器固定该预算，防止后续把分支搬进处理器时顺手多加一次模型调用：
- 普通闲聊：1 次分类 + 1 次主对话；
- 明确联网词：不分类（分支在意图路由之前），搜索失败时也不再调模型；
- 音乐：进入音乐处理器，首轮 0 次分类/主对话调用（写歌词在后台任务）；
- MV：领域门直接回复，0 次模型调用；
- 短剧视频工作流命中：不分类，不调主对话。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'llm_budget.db'}")
    from app.models import Base

    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def counters(monkeypatch):
    """分类与主对话的调用计数器（返回同一个 dict 供断言）。"""
    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    calls = {"classify": 0, "chat": 0}

    def _classify(content, **kwargs):
        calls["classify"] += 1
        return IntentResult(
            "query",
            "测试桩：普通对话",
            risk_level="low",
            confidence=1.0,
            source="test_stub",
        )

    monkeypatch.setattr(ir_mod, "classify_intent", _classify)

    def _chat(self, messages, **kwargs):
        calls["chat"] += 1
        return "这是助手的普通回复"

    monkeypatch.setattr(agent_mod.LLMClient, "chat_messages", _chat)
    return calls


@pytest.fixture()
def search_calls(monkeypatch):
    import app.services.search_service as search_mod

    calls: list[str] = []

    def _run(db, query, **kwargs):
        calls.append(query)
        return {
            "status": "failed",
            "error": "stub_search_failed",
            "query": query,
            "search_run_id": "sr_stub",
        }

    monkeypatch.setattr(search_mod, "run_web_search", _run)
    return calls


def _new_session(client) -> str:
    resp = client.post("/api/agent/sessions", json={"title": "预算测试会话"})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _chat(client, session_id: str, content: str) -> dict:
    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": content}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _payload(body: dict) -> dict:
    return (body.get("assistant_message") or {}).get("payload") or {}


def test_普通消息正好一次分类加一次主对话(client, counters):
    session_id = _new_session(client)
    _chat(client, session_id, "你好")
    assert counters["classify"] == 1, f"分类调用 {counters['classify']} 次"
    assert counters["chat"] == 1, f"主对话调用 {counters['chat']} 次"


def test_连续消息按条数线性增长(client, counters):
    session_id = _new_session(client)
    _chat(client, session_id, "你好")
    _chat(client, session_id, "今天适合拍什么")
    assert counters["classify"] == 2
    assert counters["chat"] == 2


def test_明确联网词不走分类(client, counters, search_calls):
    session_id = _new_session(client)
    body = _chat(client, session_id, "联网搜一下 MiniMax Music 3 是什么")
    assert _payload(body).get("route_action") == "web_search"
    assert len(search_calls) == 1
    # 搜索失败分支直接返回，不应再调用分类或主对话
    assert counters["classify"] == 0
    assert counters["chat"] == 0


def test_音乐请求零模型调用(client, counters, monkeypatch):
    # MC4：音乐请求由音乐处理器接管；屏蔽后台写歌词线程，验证首轮回复不调用分类/主对话
    import app.services.chat.music_handler as mh

    class _NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return None

    monkeypatch.setattr(mh.threading, "Thread", _NoThread)
    session_id = _new_session(client)
    body = _chat(client, session_id, "帮我写一首夏天的歌")
    assert _payload(body).get("route_action") == "music_lyrics_writing"
    assert counters["classify"] == 0
    assert counters["chat"] == 0


def test_MV请求零模型调用(client, counters):
    session_id = _new_session(client)
    body = _chat(client, session_id, "帮我生成一个夏日海边的MV视频")
    # MC5：MV 由 mv_handler 确定性接管；没有音频时先追问音频来源，全程不调模型
    assert _payload(body).get("route_action") == "mv_need_audio"
    assert counters["classify"] == 0
    assert counters["chat"] == 0


def test_短剧视频工作流不走分类(client, counters, monkeypatch):
    import app.api.v1.agent as agent_mod

    def _wf(db, session, content, **kwargs):
        return "请确认剧本是否可以", {
            "project_id": "p_stub",
            "story_name": "小马过河",
        }

    monkeypatch.setattr(agent_mod, "_handle_video_workflow", _wf)
    session_id = _new_session(client)
    body = _chat(client, session_id, "帮我生成一个小马过河的视频")
    assert _payload(body).get("route_action") == "video_workflow"
    assert counters["classify"] == 0
    assert counters["chat"] == 0
