"""对话处理器包（媒体对话计划 MC1）。

模块规划：
- context.py：ChatContext
- handlers.py：ChatHandler 协议与 HandlerRegistry
- domain_router.py：领域路由（确定性，规则 → 上下文 → 兜底）
- messages.py：append_session_message（统一取号 + 事件）

本包不依赖 planner / agent_runtime / goal_spec。
"""
from app.services.chat.domain_router import (  # noqa: F401
    DOMAIN_CLARIFY,
    DOMAIN_DRAMA,
    DOMAIN_GENERAL,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAINS,
    DomainDecision,
    decide_domain,
    domain_of_target_type,
    is_web_search_request,
)

__all__ = [
    "DOMAIN_CLARIFY",
    "DOMAIN_DRAMA",
    "DOMAIN_GENERAL",
    "DOMAIN_MUSIC",
    "DOMAIN_MV",
    "DOMAINS",
    "DomainDecision",
    "decide_domain",
    "domain_of_target_type",
    "is_web_search_request",
]
