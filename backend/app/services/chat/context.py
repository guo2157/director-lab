"""对话上下文与处理器结果（媒体对话计划 MC1b）。

ChatContext 只承载一次 /chat 请求里各处理器共用的只读事实：
会话、消息正文、附件、领域判定、待确认状态。处理器不得写回 ctx 字段。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.models.agent import AgentMessage, AgentSession
from app.services.chat.domain_router import DomainDecision


@dataclass
class HandlerResult:
    """处理器产出：一段助手回复 + 该分支的 payload 附加字段。"""

    reply: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatContext:
    """一次对话请求的共享上下文（只读事实）。"""

    db: Session
    session: AgentSession
    session_id: str
    content: str
    user_msg: AgentMessage
    attachments: list[dict] = field(default_factory=list)
    # 领域判定（chat.domain_router.decide_domain 的结果）
    domain_decision: DomainDecision | None = None
    # 本会话是否挂着待确认卡（短剧口径，has_pending 只看短剧卡）
    has_pending: bool = False

    @property
    def domain(self) -> str:
        return self.domain_decision.domain if self.domain_decision else "drama"

    @property
    def project_id(self) -> str | None:
        return getattr(self.session, "project_id", None)
