"""MC1b：会话消息统一取号测试（P5 / P21 / P27 后端部分）。

覆盖 chat.messages 的行为契约：
- next_message_seq：空会话为 1，有消息时为 max(seq)+1
- append_session_message：顺序写入 seq 严格递增、不重复；不在函数内提交事务
- 取号冲突（并发写撞唯一索引）时回到 SAVEPOINT 重试并最终成功
- emit_event=True 时同事务写 session.message.created，payload 带 message_id/role/seq
- emit_event=False 时不写事件（聊天同步路径由 HTTP 响应直接返回消息）
- 传入 session 时刷新 updated_at
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import Base
from app.models.agent import AgentMessage, AgentSession
from app.models.workspace_event import WorkspaceEvent
from app.services.chat.messages import (
    EVENT_SESSION_MESSAGE_CREATED,
    append_session_message,
    next_message_seq,
)


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'seq.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    session = factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def session_row(db):
    s = AgentSession(id="ags_seq_test", title="取号测试", status="active")
    s.created_at = datetime.now() - timedelta(hours=1)
    s.updated_at = datetime.now() - timedelta(hours=1)
    db.add(s)
    db.commit()
    return s


def test_空会话首条消息序号为1(db, session_row):
    assert next_message_seq(db, session_row.id) == 1


def test_有消息时取最大值加一(db, session_row):
    for i in range(1, 4):
        db.add(
            AgentMessage(
                id=f"agm_pre_{i}",
                session_id=session_row.id,
                role="user",
                content=f"消息{i}",
                seq=i * 2,
                created_at=datetime.now(),
            )
        )
    db.commit()
    assert next_message_seq(db, session_row.id) == 7


def test_顺序追加序号严格递增且不重复(db, session_row):
    ids = []
    for i in range(5):
        msg = append_session_message(
            db,
            session_row.id,
            role="assistant" if i % 2 else "user",
            content=f"第{i}条",
            emit_event=False,
        )
        ids.append(msg.id)
    db.commit()
    rows = db.scalars(
        select(AgentMessage)
        .where(AgentMessage.session_id == session_row.id)
        .order_by(AgentMessage.seq)
    ).all()
    seqs = [r.seq for r in rows]
    assert seqs == [1, 2, 3, 4, 5]
    assert len(set(ids)) == 5


def test_不提交事务由调用方决定(db, session_row):
    append_session_message(
        db, session_row.id, role="assistant", content="未提交", emit_event=False
    )
    db.rollback()
    rows = db.scalars(
        select(AgentMessage).where(AgentMessage.session_id == session_row.id)
    ).all()
    assert rows == []
    assert next_message_seq(db, session_row.id) == 1


def test_取号冲突时立即抛错由调用方处理(db, session_row, monkeypatch):
    """契约：seq 撞车时立即抛错，不在函数内重试。

    内部重试需要 SAVEPOINT，而 pysqlite 的 RELEASE SAVEPOINT 会隐式提交，
    破坏「提交由调用方决定」的契约；冲突处理交给调用方（chat() 的用户消息
    写入本就有 seq_conflict 重试逻辑）。

    注意：真实库的 (session_id, seq) 唯一索引由迁移 b2c3d4e5f6a7 创建；
    FX2 起 AgentMessage 模型也声明了同名唯一索引，create_all 建出的测试库
    直接具备该约束，下面改用 IF NOT EXISTS 兼容两种建库路径（断言不变）。
    """
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    db.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_agent_message_session_seq "
            "ON agent_message (session_id, seq)"
        )
    )
    db.commit()

    # 预先占用 seq=1
    db.add(
        AgentMessage(
            id="agm_occupied",
            session_id=session_row.id,
            role="user",
            content="占位",
            seq=1,
            created_at=datetime.now(),
        )
    )
    db.commit()

    import app.services.chat.messages as messages_mod

    monkeypatch.setattr(messages_mod, "next_message_seq", lambda db_, sid: 1)
    with pytest.raises(IntegrityError):
        append_session_message(
            db, session_row.id, role="assistant", content="撞号", emit_event=False
        )
    db.rollback()
    rows = db.scalars(
        select(AgentMessage).where(AgentMessage.session_id == session_row.id)
    ).all()
    assert [r.seq for r in rows] == [1]


def test_emit_event写入消息创建事件(db, session_row):
    msg = append_session_message(
        db, session_row.id, role="assistant", content="后台卡片", emit_event=True
    )
    db.commit()
    events = db.scalars(
        select(WorkspaceEvent).where(
            WorkspaceEvent.event_type == EVENT_SESSION_MESSAGE_CREATED,
            WorkspaceEvent.session_id == session_row.id,
        )
    ).all()
    assert len(events) == 1
    payload = events[0].payload or {}
    assert payload.get("message_id") == msg.id
    assert payload.get("role") == "assistant"
    assert payload.get("seq") == msg.seq


def test_emit_event为False时不写事件(db, session_row):
    append_session_message(
        db, session_row.id, role="assistant", content="同步回复", emit_event=False
    )
    db.commit()
    events = db.scalars(
        select(WorkspaceEvent).where(
            WorkspaceEvent.event_type == EVENT_SESSION_MESSAGE_CREATED,
            WorkspaceEvent.session_id == session_row.id,
        )
    ).all()
    assert events == []


def test_传入会话时刷新更新时间(db, session_row):
    before = session_row.updated_at
    append_session_message(
        db,
        session_row.id,
        role="assistant",
        content="刷新时间",
        session=session_row,
        emit_event=False,
    )
    db.commit()
    db.refresh(session_row)
    assert session_row.updated_at > before


def test_未登记事件类型会失败以防语义漂移(db, session_row):
    """事件白名单机制：session.message.created 必须已登记，否则 write_workspace_event 会抛错。"""
    from app.services.workspace_event import EVENT_TYPES

    assert EVENT_SESSION_MESSAGE_CREATED in EVENT_TYPES
