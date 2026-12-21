"""RS4：执行器注册表（intent_key → Executor）。

约定：
- 每个 intent_key 至多注册一个执行器，重复注册抛 ``ValueError``；
- 执行器接收 ``TurnContext``，返回 ``ExecutorResult``（含 ``TurnResult`` 与可选的
  ``fallback_to``）；执行器**不得**提交事务、不得写助手消息——由 ``chat()`` 统一
  ``turn.commit``；
- 未知 intent_key 走 ``chat.answer`` 并在 trace 里记审计。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger("director-lab.chat_executors")


@dataclass
class ExecutorContext:
    """执行器运行上下文：一次 /chat 请求的全部输入与共享状态。"""

    turn: Any  # ChatTurn
    ctx: Any  # ChatContext（db/session/session_id/content/user_msg/attachments/...）
    understanding: Any = None  # Understanding
    pendings: list = field(default_factory=list)
    # 沿用 v1 的意图对象与解析结果（LLM 路径才有；规则直出时为 None）
    intent: Any = None
    resolved: Any = None
    # 规则候选给出的顶层 intent_key 对应动作（如 pipeline action）
    action: str | None = None
    # 运行时可选：executor 间传递（如票据 / 审计回调）
    shared: dict = field(default_factory=dict)
    # 是否来自 v2（执行器内部分支用，如 R7 同步 tick 关闭）
    v2: bool = True
    # RS5：当前 intent_key 声明的同步预算（秒），由 dispatch 写入；超预算步骤应产出 AsyncSpec
    sync_budget_seconds: float = 8.0


@dataclass
class ExecutorResult:
    """执行器返回值：TurnResult + 可选 fallback_to 意图键。"""

    turn_result: Any
    fallback_to: str | None = None
    handler_name: str | None = None


ExecutorFn = Callable[[ExecutorContext], ExecutorResult | None]

# 执行器未显式声明时的同步预算（秒）：超过该预算的步骤应返回 AsyncSpec 异步执行。
DEFAULT_SYNC_BUDGET_SECONDS = 8.0


class ExecutorRegistry:
    def __init__(self) -> None:
        self._executors: dict[str, ExecutorFn] = {}
        self._sync_budgets: dict[str, float] = {}

    def register(
        self,
        intent_key: str,
        executor: ExecutorFn,
        *,
        sync_budget_seconds: float | None = None,
    ) -> None:
        key = (intent_key or "").strip()
        if not key:
            raise ValueError("intent_key 不能为空")
        if key in self._executors:
            raise ValueError(f"intent_key 已注册: {key}")
        self._executors[key] = executor
        if sync_budget_seconds is not None:
            try:
                budget = float(sync_budget_seconds)
            except (TypeError, ValueError):
                budget = DEFAULT_SYNC_BUDGET_SECONDS
            self._sync_budgets[key] = budget if budget > 0 else DEFAULT_SYNC_BUDGET_SECONDS

    def sync_budget(self, intent_key: str) -> float:
        """执行器声明的同步预算（秒）；未声明时用默认值。"""
        key = (intent_key or "").strip()
        return self._sync_budgets.get(key, DEFAULT_SYNC_BUDGET_SECONDS)

    def get(self, intent_key: str) -> ExecutorFn | None:
        return self._executors.get(intent_key)

    def has(self, intent_key: str) -> bool:
        return intent_key in self._executors

    def keys(self) -> tuple[str, ...]:
        return tuple(self._executors.keys())

    def drop(self, intent_key: str) -> None:
        self._executors.pop(intent_key, None)
        self._sync_budgets.pop(intent_key, None)

    def clear(self) -> None:
        self._executors.clear()
        self._sync_budgets.clear()

    def dispatch(self, intent_key: str, exec_ctx: ExecutorContext) -> ExecutorResult:
        """按 intent_key 分发；未知键回退到 chat.answer 并记审计。"""
        fn = self._executors.get(intent_key)
        trace = getattr(exec_ctx.turn, "trace", None)
        if hasattr(exec_ctx, "sync_budget_seconds"):
            exec_ctx.sync_budget_seconds = self.sync_budget(intent_key)
        if fn is None:
            audit = {"requested": intent_key, "used": "chat.answer", "unknown": True}
            if isinstance(trace, dict):
                trace["v2_executor"] = audit
            fallback_fn = self._executors.get("chat.answer")
            if fallback_fn is None:
                raise KeyError(f"未注册的 intent_key: {intent_key}")
            return fallback_fn(exec_ctx)
        result = fn(exec_ctx)
        if isinstance(trace, dict):
            trace["v2_executor"] = {"requested": intent_key, "used": intent_key, "unknown": False}
        return result


registry = ExecutorRegistry()

__all__ = ["ExecutorContext", "ExecutorRegistry", "ExecutorResult", "registry"]
