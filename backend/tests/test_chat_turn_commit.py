"""RS2：ChatTurn 单一提交点、side_tx 与 post_commit 的顺序约束。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.models import AgentMessage, AgentSession, AgentTask, Base, Project, ids
from app.models.task import Task as UnifiedTask
from app.services import task_orchestrator as orch
from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.turn import ChatTurn, TurnResult


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv("DLAB_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("DLAB_WORKER_EMBEDDED", "false")
    clear_settings_cache()
    engine = db_mod.make_engine("sqlite:///" + str(tmp_path / "rs2_turn.db"))
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


@pytest.fixture()
def session_factory():
    import app.core.database as db_mod

    created = []

    def _new():
        s = db_mod.SessionLocal()
        created.append(s)
        return s

    yield _new
    for s in created:
        s.close()


def _make_session(db) -> AgentSession:
    s = AgentSession(id=ids.agent_session_id(), title="RS2 测试", status="active")
    db.add(s)
    db.commit()
    return s


def _make_project(db) -> Project:
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name="RS2 测试项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    return project


def _stub_intent(monkeypatch, intent: str, *, missing: list[str] | None = None):
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(text, **kwargs):
        return IntentResult(
            intent,
            f"RS2 测试意图 {intent}",
            goal="RS2 测试目标",
            missing_information=missing or [],
            risk_level="high" if intent == "unsafe" else "low",
            confidence=1.0 if intent != "ambiguous" else 0.2,
            source="test_stub",
        )

    monkeypatch.setattr(ir_mod, "classify_intent", _classify)


def _stub_llm(monkeypatch, reply: str = "主链路正常回复") -> None:
    import app.api.v1.agent as agent_mod

    monkeypatch.setattr(
        agent_mod.LLMClient, "chat_messages", lambda self, messages, **kwargs: reply
    )


@dataclass
class _ExplodingFlushHandler:
    name: str = "rs2-exploding-flush"
    domain: str = "drama"
    priority: int = 1

    def match(self, ctx: ChatContext) -> bool:
        return True

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        orch.create_task(
            ctx.db,
            session_id=ctx.session_id,
            task_type="rs2_half_write",
            title="处理器半截写入任务",
        )
        raise RuntimeError("boom after flush")


def test_handler_flush后异常_半截写入回滚且主链路正常回复(
    client, db, session_factory, monkeypatch
):
    """处理器已 flush 的任务随 turn.rollback_to_user_msg 回滚，主链路仍正常回复。"""
    # RS6：本用例注入 v1 handlers.registry 处理器并验证其回滚后的主链路回复，显式钉 v1。
    from app.core.config import clear_settings_cache

    monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "false")
    clear_settings_cache()
    s = _make_session(db)
    _stub_intent(monkeypatch, "query")
    _stub_llm(monkeypatch, "回滚后主链路回复")

    from app.services.chat.handlers import registry as chat_registry

    exploding = _ExplodingFlushHandler()
    chat_registry.register(exploding)
    try:
        res = client.post(
            f"/api/agent/sessions/{s.id}/chat", json={"content": "导出成片"}
        )
        assert res.status_code == 200, res.text
        assert res.json()["assistant_message"]["content"] == "回滚后主链路回复"
    finally:
        current = [
            h for h in chat_registry.handlers_for(exploding.domain) if h is not exploding
        ]
        chat_registry.drop_domain(exploding.domain)
        for handler in current:
            chat_registry.register(handler)

    probe = session_factory()
    try:
        assert (
            probe.scalars(
                select(UnifiedTask).where(UnifiedTask.task_type == "rs2_half_write")
            ).first()
            is None
        )
        assert (
            probe.scalars(
                select(AgentMessage).where(
                    AgentMessage.session_id == s.id,
                    AgentMessage.role == "assistant",
                    AgentMessage.content == "回滚后主链路回复",
                )
            ).first()
            is not None
        )
    finally:
        probe.close()


def test_写歌词线程只在提交之后启动(db, session_factory, monkeypatch):
    """post_commit 中的写歌词启动器必须能读到已提交任务与助手消息。"""
    from app.services.chat import music_handler
    from app.services.chat.messages import append_session_message

    s = _make_session(db)
    user_msg = append_session_message(
        db,
        s.id,
        role="user",
        content="帮我写一首歌",
        session=s,
        emit_event=False,
    )
    db.commit()

    turn = ChatTurn(db, db.get(AgentSession, s.id), s.id, time.monotonic() + 150.0)
    task, starter = music_handler.prepare_lyrics_job(
        db, s, topic="测试歌词", brief={}
    )
    reply = "正在为你创作歌词"
    observed: list[dict] = []

    def _fake_spawn(task_id: str, session_id: str, payload: dict) -> None:
        probe = session_factory()
        try:
            observed.append(
                {
                    "task_visible": probe.get(UnifiedTask, task_id) is not None,
                    "assistant_visible": probe.scalars(
                        select(AgentMessage).where(
                            AgentMessage.session_id == session_id,
                            AgentMessage.role == "assistant",
                            AgentMessage.content == reply,
                        )
                    ).first()
                    is not None,
                }
            )
        finally:
            probe.close()

    monkeypatch.setattr(music_handler, "_spawn_lyrics_thread", _fake_spawn)

    assert observed == []  # prepare 阶段不启动线程
    msg = turn.commit(
        TurnResult(
            reply=reply,
            payload={},
            post_commit=[starter],
            reply_to=user_msg.id,
            emit_event=False,
        )
    )
    assert msg is not None
    assert observed == [{"task_visible": True, "assistant_visible": True}]


@pytest.mark.parametrize(
    ("intent", "missing"),
    [
        ("ambiguous", ["请补充具体要制作的内容"]),
        ("unsafe", []),
    ],
)
def test_澄清与拒绝一轮不建任务(client, db, session_factory, monkeypatch, intent, missing):
    """CLARIFY/REJECT 出口不得创建 AgentTask / 统一 Task。"""
    s = _make_session(db)
    _stub_intent(monkeypatch, intent, missing=missing)

    res = client.post(
        f"/api/agent/sessions/{s.id}/chat",
        json={"content": "请帮我处理一下这件事"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["assistant_message"]["content"]

    probe = session_factory()
    try:
        assert (
            probe.scalars(
                select(AgentTask).where(AgentTask.session_id == s.id)
            ).first()
            is None
        )
        assert (
            probe.scalars(
                select(UnifiedTask).where(UnifiedTask.session_id == s.id)
            ).first()
            is None
        )
        assert (
            probe.scalars(
                select(AgentMessage).where(
                    AgentMessage.session_id == s.id,
                    AgentMessage.role == "assistant",
                )
            ).first()
            is not None
        )
    finally:
        probe.close()


def test_业务事务失败时tool_event仍存在(client, db, session_factory, monkeypatch):
    """tool_event 走 side_tx 先提交；业务事务 seq 冲突失败不丢审计记录。"""
    project = _make_project(db)
    s = AgentSession(
        id=ids.agent_session_id(),
        title="RS2 side_tx 测试",
        status="active",
        project_id=project.id,
    )
    db.add(s)
    db.commit()
    _stub_intent(monkeypatch, "generate_request")
    _stub_llm(monkeypatch, "这条回复会因 seq 冲突失败")

    import app.services.chat.turn as turn_mod

    real_append = turn_mod.append_session_message

    def _fail_assistant(db_arg, session_id, *, role, **kwargs):
        if role == "assistant":
            raise IntegrityError("INSERT assistant", {}, Exception("seq conflict"))
        return real_append(db_arg, session_id, role=role, **kwargs)

    monkeypatch.setattr(turn_mod, "append_session_message", _fail_assistant)

    res = client.post(
        f"/api/agent/sessions/{s.id}/chat",
        json={"content": "帮我处理一下这个项目"},
    )
    assert res.status_code == 503, res.text
    assert res.json()["detail"]["code"] == "seq_conflict"

    probe = session_factory()
    try:
        audit_rows = probe.scalars(
            select(AgentMessage).where(
                AgentMessage.session_id == s.id,
                AgentMessage.role == "tool_event",
            )
        ).all()
        assert audit_rows, "业务事务失败时已提交的 tool_event 审计不得丢失"
        assert all(row.payload and row.payload.get("tool_name") for row in audit_rows)
    finally:
        probe.close()
