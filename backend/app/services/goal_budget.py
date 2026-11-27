"""目标级预算（Phase C · C7）。

目标可能跨天推进，单轮对话的 ToolBudget 无法约束它，因此在 Goal 上维护一份
预算账本，统一限制「生成任务数 / LLM 调用数 / 墙钟时长 / 执行步骤数」。

账本位置：`agent_goal.constraints["budget_usage"]`
- jobs_created：新创建的 Job 数（按 job_id 去重；track_job 不计入）
- llm_calls：C2 目标解析调用 LLM 的次数（以及可选的 tokens）
- steps_executed：实际执行过的计划步骤数
- started_at：账本开始计时的时间（首次记录时写入）

上限来源优先级：`constraints["budget_limits"]`（接口调整）> GoalSpec.budget > settings 默认值。
超限时由 Runtime 把目标停在 waiting_user，并给出「提高上限后继续 / 到此为止」两个选择。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

BUDGET_ERROR_CODE = "budget_exceeded"

_KIND_LABELS = {
    "jobs": "生成任务",
    "llm_calls": "模型调用",
    "wall_seconds": "运行时长",
    "steps": "执行步骤",
}


@dataclass
class BudgetViolation:
    """一项预算超限。"""

    kind: str
    used: int
    limit: int

    def message(self) -> str:
        label = _KIND_LABELS.get(self.kind, self.kind)
        if self.kind == "wall_seconds":
            used_hours = round(self.used / 3600, 1)
            limit_hours = round(self.limit / 3600, 1)
            used_text, limit_text = f"{used_hours} 小时", f"{limit_hours} 小时"
        else:
            used_text, limit_text = str(self.used), str(self.limit)
        return (f"目标预算已用尽：{label} {used_text}/{limit_text}。"
                "可以回复「上限提高到 N」继续，或说「到此为止」结束这个目标。")

    def to_dict(self) -> dict:
        return {"kind": self.kind, "used": self.used, "limit": self.limit,
                "message": self.message()}


# ── 上限与用量 ────────────────────────────────────────────────────────


def _default_limits() -> dict[str, int]:
    from app.core.config import get_settings

    s = get_settings()
    return {
        "max_jobs": int(getattr(s, "agent_goal_max_jobs", 200) or 200),
        "max_llm_calls": int(getattr(s, "agent_goal_max_llm_calls", 50) or 50),
        "max_wall_seconds": int(getattr(s, "agent_goal_max_wall_seconds", 86400) or 86400),
        "max_steps": int(getattr(s, "agent_goal_max_steps", 500) or 500),
    }


def _goal_row(db: Session, goal_id_str: str):
    from app.models.agent import AgentGoal

    return db.get(AgentGoal, goal_id_str)


def get_limits(row: Any) -> dict[str, int]:
    """解析有效上限：接口调整 > GoalSpec.budget > settings 默认。"""
    limits = _default_limits()
    constraints = getattr(row, "constraints", None) or {}
    stored = constraints.get("budget_limits") if isinstance(constraints, dict) else None
    if isinstance(stored, dict):
        for key in limits:
            value = stored.get(key)
            if isinstance(value, int) and value > 0:
                limits[key] = value

    from app.services.goal_spec import goal_spec_of

    spec = goal_spec_of(row)
    budget = spec.budget if spec is not None else None
    if budget is not None:
        pairs = {
            "max_jobs": budget.max_jobs,
            "max_llm_calls": budget.max_llm_calls,
            "max_wall_seconds": budget.max_runtime_seconds,
        }
        for key, value in pairs.items():
            if isinstance(value, int) and value > 0 and not (
                isinstance(stored, dict) and isinstance(stored.get(key), int)
            ):
                limits[key] = value
    return limits


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def get_usage(row: Any) -> dict:
    """读取预算账本（不做写入；started_at 为空表示尚未开始计时）。"""
    constraints = getattr(row, "constraints", None) or {}
    raw = constraints.get("budget_usage") if isinstance(constraints, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    return {
        "jobs_created": int(raw.get("jobs_created") or 0),
        "llm_calls": int(raw.get("llm_calls") or 0),
        "steps_executed": int(raw.get("steps_executed") or 0),
        "tokens": int(raw.get("tokens") or 0),
        "job_ids": list(raw.get("job_ids") or []),
        "started_at": raw.get("started_at"),
        "last_violation": raw.get("last_violation"),
    }


def _write_usage(db: Session, row: Any, usage: dict) -> None:
    constraints = dict(row.constraints or {})
    constraints["budget_usage"] = usage
    row.constraints = constraints
    db.flush()


def _ensure_started(db: Session, row: Any, usage: dict) -> dict:
    if not usage.get("started_at"):
        usage["started_at"] = datetime.now().isoformat()
        _write_usage(db, row, usage)
    return usage


def start_budget(db: Session, goal_id_str: str) -> None:
    """目标开始推进时调用一次，写入 started_at（幂等）。"""
    row = _goal_row(db, goal_id_str)
    if row is None:
        return
    _ensure_started(db, row, get_usage(row))


# ── 记录 ──────────────────────────────────────────────────────────────


def record_job_created(db: Session, goal_id_str: str | None, job_id: str | None) -> bool:
    """记录一个新创建的 Job；同一 job_id 重复记录返回 False。"""
    if not goal_id_str or not job_id:
        return False
    row = _goal_row(db, goal_id_str)
    if row is None:
        return False
    usage = _ensure_started(db, row, get_usage(row))
    if job_id in usage["job_ids"]:
        return False
    usage["job_ids"] = usage["job_ids"] + [job_id]
    usage["jobs_created"] = int(usage["jobs_created"]) + 1
    _write_usage(db, row, usage)
    return True


def record_step_executed(db: Session, goal_id_str: str | None) -> None:
    if not goal_id_str:
        return
    row = _goal_row(db, goal_id_str)
    if row is None:
        return
    usage = _ensure_started(db, row, get_usage(row))
    usage["steps_executed"] = int(usage["steps_executed"]) + 1
    _write_usage(db, row, usage)


def record_llm_call(db: Session, goal_id_str: str | None, *, tokens: int = 0) -> None:
    """记录一次目标解析 LLM 调用（客户端拿不到 token 用量时 tokens=0）。"""
    if not goal_id_str:
        return
    row = _goal_row(db, goal_id_str)
    if row is None:
        return
    usage = _ensure_started(db, row, get_usage(row))
    usage["llm_calls"] = int(usage["llm_calls"]) + 1
    if tokens > 0:
        usage["tokens"] = int(usage["tokens"]) + int(tokens)
    _write_usage(db, row, usage)


# ── 检查 ──────────────────────────────────────────────────────────────


def _elapsed_seconds(usage: dict) -> int:
    started = _parse_dt(usage.get("started_at"))
    if started is None:
        return 0
    return max(0, int((datetime.now() - started).total_seconds()))


def check_budget(
    db: Session,
    goal_id_str: str | None,
    *,
    upcoming_jobs: int = 0,
    upcoming_steps: int = 1,
) -> BudgetViolation | None:
    """检查目标预算；返回第一项超限（None 表示仍可执行）。"""
    if not goal_id_str:
        return None
    row = _goal_row(db, goal_id_str)
    if row is None:
        return None
    limits = get_limits(row)
    usage = get_usage(row)

    checks = (
        ("jobs", usage["jobs_created"] + max(0, upcoming_jobs), limits["max_jobs"]),
        ("llm_calls", usage["llm_calls"], limits["max_llm_calls"]),
        ("wall_seconds", _elapsed_seconds(usage), limits["max_wall_seconds"]),
        ("steps", usage["steps_executed"] + max(0, upcoming_steps), limits["max_steps"]),
    )
    for kind, used, limit in checks:
        if used > limit:
            return BudgetViolation(kind=kind, used=used, limit=limit)
    return None


def mark_budget_blocked(db: Session, goal_id_str: str, violation: BudgetViolation) -> None:
    """记录超限并把目标停在 waiting_user（不会重复创建 Job/审批）。"""
    row = _goal_row(db, goal_id_str)
    if row is None:
        return
    usage = _ensure_started(db, row, get_usage(row))
    usage["last_violation"] = violation.to_dict()
    _write_usage(db, row, usage)
    row.lifecycle_state = "waiting_user"
    db.flush()


# ── 调整上限（接口 / 对话） ────────────────────────────────────────────

_ADJUSTABLE = ("max_jobs", "max_llm_calls", "max_wall_seconds", "max_steps")


def set_limits(
    db: Session,
    goal_id_str: str,
    *,
    max_jobs: int | None = None,
    max_llm_calls: int | None = None,
    max_wall_seconds: int | None = None,
    max_steps: int | None = None,
) -> tuple[dict | None, str | None]:
    """调整上限：只允许提高，或降低到不低于当前用量。

    返回 (payload, error_code)；成功时会把因预算停在 waiting_user 的步骤重置为 pending，
    调用方随后 tick 即可继续。
    """
    from app.models.agent import AgentPlan, AgentPlanStep

    row = _goal_row(db, goal_id_str)
    if row is None:
        return None, "goal_not_found"

    requested = {
        "max_jobs": max_jobs,
        "max_llm_calls": max_llm_calls,
        "max_wall_seconds": max_wall_seconds,
        "max_steps": max_steps,
    }
    requested = {k: int(v) for k, v in requested.items() if isinstance(v, int)}

    usage = get_usage(row)
    used_by_kind = {
        "max_jobs": usage["jobs_created"],
        "max_llm_calls": usage["llm_calls"],
        "max_wall_seconds": _elapsed_seconds(usage),
        "max_steps": usage["steps_executed"],
    }
    for key, value in requested.items():
        if value <= used_by_kind[key]:
            return None, "cannot_lower_below_usage"

    constraints = dict(row.constraints or {})
    limits = get_limits(row)
    limits.update(requested)
    constraints["budget_limits"] = {k: int(v) for k, v in limits.items() if k in _ADJUSTABLE}
    row.constraints = constraints

    # 解除预算等待态：只重置因预算停下的步骤，其它 waiting_user（如前置条件）不动
    plan_ids = [
        p.id
        for p in db.query(AgentPlan)
        .filter(AgentPlan.goal_id == goal_id_str)
        .all()
    ]
    released = 0
    if plan_ids:
        blocked = (
            db.query(AgentPlanStep)
            .filter(
                AgentPlanStep.plan_id.in_(plan_ids),
                AgentPlanStep.status == "waiting_user",
                AgentPlanStep.error_code == BUDGET_ERROR_CODE,
            )
            .all()
        )
        for step in blocked:
            step.status = "pending"
            step.error_code = None
            step.error_message = None
            released += 1
    if row.lifecycle_state == "waiting_user":
        row.lifecycle_state = None
    db.flush()
    return budget_payload(row, released_steps=released), None


def budget_payload(row: Any, *, released_steps: int = 0) -> dict:
    limits = get_limits(row)
    usage = get_usage(row)
    return {
        "goal_id": getattr(row, "id", None),
        "limits": limits,
        "usage": {k: v for k, v in usage.items() if k != "job_ids"},
        "elapsed_seconds": _elapsed_seconds(usage),
        "released_steps": released_steps,
    }


def budget_payload_by_id(db: Session, goal_id_str: str) -> dict | None:
    row = _goal_row(db, goal_id_str)
    return budget_payload(row) if row is not None else None
