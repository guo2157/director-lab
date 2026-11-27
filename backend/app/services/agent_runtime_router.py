"""`/chat` → Agent Runtime 的路由判定。

Phase B B6 只匹配模板目标；Phase C C2 起，接管判定统一委托
`goal_spec.parse_goal_spec`（规则优先、必要时 LLM 兜底），本模块只保留：
- RuntimeRoute：/chat 分支使用的路由对象（GoalSpec / 继续 / 澄清）
- should_use_runtime：开关 + 项目上下文校验后调用 GoalSpec 解析
- detect_control / detect_budget_raise：只在存在 active Goal 时生效的严格短语匹配

开关：settings.agent_runtime_chat_enabled（DLAB_AGENT_RUNTIME_CHAT_ENABLED，默认 False）。
开关关闭时本模块所有入口恒返回 None，/chat 行为与接入 Runtime 之前逐字节一致。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.core.config import get_settings


@dataclass
class RuntimeRoute:
    goal_type: str
    target_stage: str
    scope: str = "all"
    # C2：接管判定统一由 goal_spec.parse_goal_spec 产出
    spec: Any | None = None
    clarification: str | None = None


def should_use_runtime(
    intent: Any,
    resolved: Any,
    content: str,
    *,
    project_id: str | None = None,
    db: Any | None = None,
    session: Any | None = None,
) -> RuntimeRoute | None:
    """返回 RuntimeRoute 表示接管；None 表示保持原有 /chat 行为。

    - 开关关闭 / 会话没有 project_id → None
    - 「继续上次的任务」→ goal_type="continue"（不生成新计划，只推进当前 Goal）
    - GoalSpec → goal_type="goal_spec"（spec 透传给 run_agent_loop）
    - 需要澄清 → goal_type="clarify"（/chat 直接回复问题，不执行任何工具）
    """
    if not bool(getattr(get_settings(), "agent_runtime_chat_enabled", False)):
        return None
    project_id = project_id or getattr(resolved, "project_id", None)
    if not project_id:
        return None

    from app.services.goal_spec import Clarification, is_continue_request, parse_goal_spec

    if is_continue_request(content or ""):
        return RuntimeRoute(goal_type="continue", target_stage="continue", scope="")

    parsed = parse_goal_spec(
        db,
        session=session,
        content=content or "",
        intent=intent,
        resolved=resolved,
        project_id=project_id,
    )
    if parsed is None:
        return None
    if isinstance(parsed, Clarification):
        return RuntimeRoute(
            goal_type="clarify",
            target_stage="",
            scope="",
            clarification=parsed.question,
        )
    return RuntimeRoute(
        goal_type="goal_spec",
        target_stage=parsed.target_stage,
        scope="",
        spec=parsed,
    )


# ── Goal 控制（B9）：只在存在 active Goal 时生效的严格关键词匹配 ──
# 用完整短语而不是单词，避免「暂停一下这个想法」「继续看剧本」这类闲聊误触发。
_CONTROL_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("pause", ("暂停当前任务", "暂停这个任务", "暂停当前目标", "暂停任务")),
    ("resume", ("继续当前任务", "继续这个任务", "继续当前目标", "恢复任务", "恢复当前任务")),
    ("cancel", ("取消当前任务", "取消这个任务", "取消当前目标", "终止当前任务")),
)


def detect_control(content: str, *, has_active_goal: bool) -> str | None:
    """返回 pause / resume / cancel；没有 active Goal 时恒返回 None（不接管）。"""
    if not has_active_goal or not bool(getattr(get_settings(), "agent_runtime_chat_enabled", False)):
        return None
    text = (content or "").strip()
    if len(text) > 24:
        return None
    for action, phrases in _CONTROL_PATTERNS:
        if text in phrases:
            return action
    return None


# ── 目标预算调整（C7）：只有存在 active Goal 时生效 ──
# 「上限提高到 40」「预算调到 60」「最多再生成 30 个」
_BUDGET_RAISE_RE = re.compile(
    r"(?:上限|预算|最多)[^0-9。]{0,10}?(?:提高到|提升到|改成|调到|调高到|改为|增加到|再生成|再做)\s*(\d+)"
)


def detect_budget_raise(content: str) -> tuple[str, int] | None:
    """返回 (字段名, 新上限)；没有明确的「提高上限」表述时返回 None。"""
    if not bool(getattr(get_settings(), "agent_runtime_chat_enabled", False)):
        return None
    match = _BUDGET_RAISE_RE.search(content or "")
    if not match:
        return None
    try:
        value = int(match.group(1))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return "max_jobs", value
