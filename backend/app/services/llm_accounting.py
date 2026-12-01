"""F1 LLM 调用计量模块。

设计约束：
- 使用 contextvars 绑定当前 Goal ID（协程安全，同一请求中所有嵌套 LLM 调用归属同一 Goal）
- 队列缓冲统计写入（进程退出时允许少量丢失，非计费场景）
- 接入 LLMClient 每次 chat/chat_messages 调用后自动记录
- 预算检查：超出 max_llm_calls 时返回 blocked
"""
from __future__ import annotations

import contextvars
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any

_goal_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "llm_accounting_goal_id", default=None
)

# 进程级缓存：按 goal_id 聚合的 LLM 用量
@dataclass
class GoalLLMUsage:
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

_usage_cache: dict[str, GoalLLMUsage] = {}
_lock = threading.Lock()

# 队列缓冲（线程安全），进程退出时允许丢失
_pending: deque[dict[str, Any]] = deque()
_pending_lock = threading.Lock()


def set_active_goal(goal_id: str | None) -> contextvars.Token:
    """设置当前协程上下文中的活跃 Goal ID，返回 token 用于恢复。"""
    return _goal_id_ctx.set(goal_id)


def reset_active_goal(token: contextvars.Token) -> None:
    """恢复活跃 Goal ID 到调用前状态。"""
    _goal_id_ctx.reset(token)


def get_active_goal() -> str | None:
    """获取当前协程的活跃 Goal ID。"""
    return _goal_id_ctx.get()


def record_llm_call(
    *,
    goal_id: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> None:
    """记录一次 LLM 调用（轻量，不写库）。

    默认从 contextvars 取 goal_id；也可显式传入。
    进程级缓存即时更新，同时入队供后台 flush。
    """
    gid = goal_id or get_active_goal()
    if not gid:
        return
    with _lock:
        usage = _usage_cache.get(gid)
        if usage is None:
            usage = GoalLLMUsage()
            _usage_cache[gid] = usage
        usage.llm_calls += 1
        usage.prompt_tokens += prompt_tokens
        usage.completion_tokens += completion_tokens
    # 入队（非阻塞），供 flush 到 agent_execution_log
    try:
        _pending.append({
            "goal_id": gid,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        })
    except Exception:
        pass  # 队列满或异常，进程级缓存已更新，允许丢失


def get_goal_usage(goal_id: str) -> GoalLLMUsage:
    """查询 Goal 的 LLM 累计用量（进程级，不包括已 flush 的历史）。"""
    with _lock:
        return _usage_cache.get(goal_id, GoalLLMUsage())


def check_llm_budget(
    goal_id: str,
    max_llm_calls: int | None = None,
    max_llm_tokens: int | None = None,
) -> str | None:
    """检查 LLM 调用预算是否超限。

    Returns:
        None 表示未超限；非空字符串为阻塞原因（供 budget_exceeded 等待面板展示）。
    """
    usage = get_goal_usage(goal_id)
    if max_llm_calls is not None and usage.llm_calls >= max_llm_calls:
        return f"LLM 调用次数已达上限（{usage.llm_calls}/{max_llm_calls}）"
    total = usage.prompt_tokens + usage.completion_tokens
    if max_llm_tokens is not None and total >= max_llm_tokens:
        return f"LLM token 用量已达上限（{total}/{max_llm_tokens}）"
    return None


def drain_pending() -> list[dict[str, Any]]:
    """取出所有待写入的计量记录（用于 flush 到执行日志）。"""
    with _pending_lock:
        batch = list(_pending)
        _pending.clear()
    return batch


def reset_goal_usage(goal_id: str) -> None:
    """清除进程级缓存（Goal 结束/取消时调用，避免内存泄漏）。"""
    with _lock:
        _usage_cache.pop(goal_id, None)
