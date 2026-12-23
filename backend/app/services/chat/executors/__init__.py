"""RS4 执行器包：按 intent_key 分发到唯一执行器。"""
from __future__ import annotations

from app.services.chat.executors.registry import (
    ExecutorContext,
    ExecutorResult,
    registry,
)


def register_builtin_executors() -> None:
    """幂等注册内置执行器（重复注册同名 key 由 registry 报错）。"""
    from app.services.chat.executors import builtin

    builtin.register_all(registry)


__all__ = [
    "ExecutorContext",
    "ExecutorResult",
    "register_builtin_executors",
    "registry",
]
