"""对话处理器协议与注册表（媒体对话计划 MC1b）。

设计原则：
- 处理器只负责「能不能接这条消息」和「接了以后产出什么」，不写消息、不提交事务；
- 写消息与提交由 chat() 统一负责（保证取号、事件、返回结构一致）；
- 注册表按领域分组、按 priority 升序依次尝试，先命中先返回（与改造前的分支顺序等价）；
- 注册是显式的：只有显式 register 的处理器才会被调用，避免隐式副作用。
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_DRAMA


@runtime_checkable
class ChatHandler(Protocol):
    """对话处理器协议。"""

    name: str
    domain: str
    priority: int

    def match(self, ctx: ChatContext) -> bool:
        """是否可以接管这条消息（只做判定，不产生副作用）。"""
        ...

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        """处理消息并返回结果；返回 None 表示放弃接管。"""
        ...


class HandlerRegistry:
    """按领域登记的处理器注册表。"""

    def __init__(self) -> None:
        self._handlers: dict[str, list[ChatHandler]] = {}

    def register(self, handler: ChatHandler) -> ChatHandler:
        """登记一个处理器（同领域内按 priority 升序执行）。"""
        bucket = self._handlers.setdefault(handler.domain, [])
        bucket.append(handler)
        bucket.sort(key=lambda h: h.priority)
        return handler

    def handlers_for(self, domain: str) -> list[ChatHandler]:
        """某领域已登记的处理器（按 priority 升序）。"""
        return list(self._handlers.get(domain, ()))

    def domains(self) -> list[str]:
        return sorted(self._handlers)

    def clear(self) -> None:
        self._handlers.clear()

    def dispatch(self, ctx: ChatContext, domain: str | None = None) -> HandlerResult | None:
        """按领域依次尝试处理器，返回第一个非空结果。

        默认使用 ctx 判定出的领域；没有登记处理器的领域直接返回 None，
        由调用方继续走原有兜底链路（保证基线行为不变）。
        """
        target = domain or ctx.domain
        for handler in self.handlers_for(target):
            try:
                if not handler.match(ctx):
                    continue
                result = handler.handle(ctx)
            except Exception:  # 单个处理器异常不影响后续链路
                import logging

                logging.getLogger(__name__).exception(
                    "chat handler failed: %s", getattr(handler, "name", "unknown")
                )
                continue
            if result is not None:
                return result
        return None


# 进程级注册表：chat() 与测试共用
registry = HandlerRegistry()


__all__ = [
    "ChatHandler",
    "HandlerRegistry",
    "HandlerResult",
    "DOMAIN_DRAMA",
    "registry",
]
