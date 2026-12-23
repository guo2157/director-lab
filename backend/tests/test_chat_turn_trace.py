"""RS0：turn_trace 本轮追踪。

每个 /chat 出口都必须在助手消息 payload 里写 turn_trace，记录：
- handled_by：最终接管的步骤 / 处理器（pre.next_step_direct、drama.video_workflow、chat.main …）
- domain：本轮领域判定
- intent：意图或路由动作
- llm_calls：chat() 自身发起的 LLM 调用次数（分类 + 主回复，处理器内部不计）
- pipeline：v1 / v2

这张表是后续路由语料回归（RS0）与影子对比接口（RS3）的唯一数据源，
所以出口漏写就等于该分支无法被审计。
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
    from app.models import Base

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'trace.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    # RS6 第二步：v1 已删除，本文件断言 v2 出口的 turn_trace（pipeline=="v2"）。
    monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "true")
    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def stub_llm(monkeypatch):
    """分类与主回复都打桩；先导入 agent，避免替身类被固化进模块命名空间。"""
    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(content, **kwargs):
        return IntentResult(
            "query", "测试桩", risk_level="low", confidence=1.0, source="test_stub"
        )

    monkeypatch.setattr(ir_mod, "classify_intent", _classify)
    monkeypatch.setattr(
        agent_mod.LLMClient,
        "chat_messages",
        lambda self, messages, **kwargs: "这是助手的普通回复",
    )


def _new_session(client) -> str:
    resp = client.post("/api/agent/sessions", json={"title": "trace 会话"})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _chat(client, session_id: str, content: str, **extra) -> dict:
    body = {"content": content, **extra}
    resp = client.post(f"/api/agent/sessions/{session_id}/chat", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _trace(body: dict) -> dict:
    return (body.get("assistant_message") or {}).get("payload", {}).get("turn_trace") or {}


def test_main_chat_reports_trace(client, stub_llm):
    sid = _new_session(client)
    trace = _trace(_chat(client, sid, "你好，随便聊聊"))

    assert trace["handled_by"] == "chat.main"
    assert trace["pipeline"] == "v2"
    assert trace["intent"] == "query"
    assert trace["llm_calls"] == 2  # 分类 1 + 主回复 1
    assert isinstance(trace["elapsed_ms"], int)


def test_video_workflow_reports_handler_and_zero_llm(client, stub_llm):
    sid = _new_session(client)
    trace = _trace(_chat(client, sid, "帮我生成一个小马过河的视频"))

    # v2：执行器上报 handled_by="video_workflow"、intent=generate_request（映射自 drama.video_workflow）
    assert trace["handled_by"] == "video_workflow"
    assert trace["domain"] == "drama"
    assert trace["intent"] == "generate_request"
    assert trace["llm_calls"] == 0  # 处理器直接回风格询问，没有模型调用


def test_media_disabled_reports_trace(client, stub_llm, monkeypatch):
    """媒体总开关关闭时走 media.disabled 出口（测试环境若已开启则强制关掉）。"""
    import app.services.chat.handlers as handlers_mod
    from app.services.chat.domain_router import DOMAIN_MUSIC, DOMAIN_MV

    saved = [
        h
        for domain in (DOMAIN_MUSIC, DOMAIN_MV)
        for h in handlers_mod.registry.handlers_for(domain)
    ]

    def _off(enabled=None):
        handlers_mod.registry.drop_domain(DOMAIN_MUSIC)
        handlers_mod.registry.drop_domain(DOMAIN_MV)
        return False

    monkeypatch.setattr(handlers_mod, "sync_media_handlers", _off)
    try:
        sid = _new_session(client)
        trace = _trace(_chat(client, sid, "帮我写一首关于秋天的歌"))
    finally:
        for handler in saved:
            handlers_mod.registry.register(handler)

    assert trace["handled_by"] == "media.disabled"
    assert trace["domain"] == "music"
    assert trace["llm_calls"] == 0


def test_trace_present_on_every_exit(client, stub_llm):
    """多个分支各发一轮，确认没有出口漏写 turn_trace。"""
    sid = _new_session(client)
    for content in (
        "你好",
        "帮我生成一个小马过河的视频",
        "帮我写一首歌",
        "查一下第3镜进度",
    ):
        body = _chat(client, sid, content)
        trace = _trace(body)
        assert trace, f"{content} 的回复缺少 turn_trace"
        assert trace["handled_by"], f"{content} 的 turn_trace.handled_by 为空"
