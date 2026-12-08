'''会话消息统一写入（媒体对话计划 MC1：P5 / P21 / P27 后端部分）。

设计要点：
- 取号唯一入口：next_message_seq() 按 session_id 取当前最大 seq + 1；
- 冲突重试：并发写撞 (session_id, seq) 唯一索引时回到 SAVEPOINT 重试，最多 attempts 次；
- 不接管事务：函数内只写，提交由调用方决定，保持既有分支的事务边界；
- 事件：emit_event=True 时同事务写 session.message.created，前端据此补拉消息；
- 只写消息，不做任何业务判断。
'''
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.agent import AgentMessage, AgentSession
from app.models.ids import agent_message_id
from app.services.workspace_event import write_workspace_event

# 会话消息创建事件：后台写入的确认卡 / 失败通知等，前端收到后补拉消息
EVENT_SESSION_MESSAGE_CREATED = 'session.message.created'


def next_message_seq(db: Session, session_id: str) -> int:
    '''取会话下一条消息序号（当前最大 seq + 1）。'''
    return (
        db.scalar(
            select(func.max(AgentMessage.seq)).where(AgentMessage.session_id == session_id)
        )
        or 0
    ) + 1


def append_session_message(
    db: Session,
    session_id: str,
    *,
    role: str,
    content: str,
    payload: dict | None = None,
    session: AgentSession | None = None,
    emit_event: bool = True,
    attempts: int = 3,
) -> AgentMessage:
    '''在会话末尾追加一条消息：统一取号 + 冲突重试 + 可选事件。

    - 不提交事务：调用方负责 commit（保持既有分支的事务边界）
    - session 传入时同步刷新 updated_at
    - 取号冲突（并发写）时回到 SAVEPOINT 重试，最多 attempts 次
    '''
    last_err: IntegrityError | None = None
    for _ in range(max(1, attempts)):
        seq = next_message_seq(db, session_id)
        msg = AgentMessage(
            id=agent_message_id(),
            session_id=session_id,
            role=role,
            content=content,
            payload=payload,
            seq=seq,
            created_at=datetime.now(),
        )
        try:
            with db.begin_nested():
                db.add(msg)
        except IntegrityError as e:  # 并发写撞唯一索引：换号重试
            last_err = e
            continue
        if emit_event:
            write_workspace_event(
                db,
                EVENT_SESSION_MESSAGE_CREATED,
                session_id=session_id,
                payload={'message_id': msg.id, 'role': role, 'seq': seq},
            )
        if session is not None:
            session.updated_at = datetime.now()
        return msg
    raise last_err  # type: ignore[misc]
