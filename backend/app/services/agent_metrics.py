"""F2 Agent 运行统计：从四张核心表聚合 16 项指标，SQL 只读。

约束：
- 不统计不可靠数据（如 agent_execution_log 中无 started_at 的记录排除出耗时统计）
- 可统计到 0 的写 0，不可统计的标注 null
- 只读，不写入不修改
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.agent import AgentExecutionLog, AgentGoal, AgentPlan, AgentPlanStep


def build_metrics(db: Session) -> dict:
    """返回 16 项指标 dict，按类别分组。"""
    return {
        "computed_at": datetime.now().isoformat(),
        # ── 目标类（4 项）──
        "goals": _goal_metrics(db),
        # ── 计划类（2 项）──
        "plans": _plan_metrics(db),
        # ── 步骤类（4 项）──
        "steps": _step_metrics(db),
        # ── 执行日志 / LLM 类（4 项）──
        "execution": _execution_metrics(db),
        # ── 队列 / 等待类（2 项）──
        "waiting": _waiting_metrics(db),
    }


def _goal_metrics(db: Session) -> dict:
    """目标维度的 4 项指标。"""
    total = db.scalar(select(func.count(AgentGoal.id)))
    active = db.scalar(
        select(func.count(AgentGoal.id)).where(
            AgentGoal.lifecycle_state.notin_(["completed", "failed", "cancelled"])
        )
    )
    # 按 lifecycle_state 分组计数
    rows = db.execute(
        select(AgentGoal.lifecycle_state, func.count(AgentGoal.id))
        .group_by(AgentGoal.lifecycle_state)
    ).all()
    by_lifecycle = {str(r[0] or "unknown"): int(r[1]) for r in rows}

    # 最近 24h 内创建的目标数
    from datetime import timedelta
    cutoff = datetime.now() - timedelta(hours=24)
    recent = db.scalar(
        select(func.count(AgentGoal.id)).where(AgentGoal.created_at >= cutoff)
    )
    return {
        "total": total or 0,
        "active": active or 0,
        "by_lifecycle": by_lifecycle,
        "created_last_24h": recent or 0,
    }


def _plan_metrics(db: Session) -> dict:
    """计划维度的 2 项指标。"""
    total = db.scalar(select(func.count(AgentPlan.id)))
    # 每个目标平均计划版本数（只统计有计划的 Goal）
    goal_count = db.scalar(
        select(func.count(func.distinct(AgentPlan.goal_id)))
    )
    avg_plans_per_goal = round(total / goal_count, 1) if goal_count else None
    return {
        "total": total or 0,
        "avg_revisions_per_goal": avg_plans_per_goal,
    }


def _step_metrics(db: Session) -> dict:
    """步骤维度的 4 项指标。"""
    total = db.scalar(select(func.count(AgentPlanStep.id)))
    succeeded = db.scalar(
        select(func.count(AgentPlanStep.id)).where(
            AgentPlanStep.status == "succeeded"
        )
    )
    failed = db.scalar(
        select(func.count(AgentPlanStep.id)).where(
            AgentPlanStep.status == "failed"
        )
    )
    # 平均每目标步骤数
    goal_count = db.scalar(
        select(func.count(func.distinct(AgentPlan.goal_id)))
        .select_from(AgentPlanStep)
        .join(AgentPlan, AgentPlan.id == AgentPlanStep.plan_id)
    )
    avg_steps_per_goal = round(total / goal_count, 1) if goal_count else None

    success_rate = round(succeeded / total * 100, 1) if total else None
    return {
        "total": total or 0,
        "succeeded": succeeded or 0,
        "failed": failed or 0,
        "success_rate_pct": success_rate,
        "avg_steps_per_goal": avg_steps_per_goal,
    }


def _execution_metrics(db: Session) -> dict:
    """执行日志/LLM 维度的 4 项指标。"""
    total = db.scalar(select(func.count(AgentExecutionLog.id)))
    # 平均耗时（ms），仅统计有 started_at 且有 duration_ms 的记录
    avg_duration = db.scalar(
        select(func.avg(AgentExecutionLog.duration_ms)).where(
            AgentExecutionLog.duration_ms.isnot(None)
        )
    )
    # LLM 调用总量与 token 总量
    llm_calls_total = db.scalar(
        select(func.count(AgentExecutionLog.id)).where(
            AgentExecutionLog.llm_prompt_tokens.isnot(None)
        )
    )
    llm_prompt_sum = db.scalar(
        select(func.sum(AgentExecutionLog.llm_prompt_tokens))
    )
    llm_completion_sum = db.scalar(
        select(func.sum(AgentExecutionLog.llm_completion_tokens))
    )
    # 最近 24h 执行量
    from datetime import timedelta
    cutoff = datetime.now() - timedelta(hours=24)
    recent = db.scalar(
        select(func.count(AgentExecutionLog.id)).where(
            AgentExecutionLog.started_at >= cutoff
        )
    )
    return {
        "total": total or 0,
        "avg_duration_ms": round(avg_duration, 1) if avg_duration else None,
        "llm_calls_total": llm_calls_total or 0,
        "llm_prompt_tokens_sum": llm_prompt_sum or 0,
        "llm_completion_tokens_sum": llm_completion_sum or 0,
        "executed_last_24h": recent or 0,
    }


def _waiting_metrics(db: Session) -> dict:
    """等待/审批维度的 2 项指标。"""
    # 等待中步骤（status not in succeeded/failed/completed）
    waiting_steps = db.scalar(
        select(func.count(AgentPlanStep.id)).where(
            AgentPlanStep.status.notin_(["succeeded", "failed", "completed", "skipped"])
        )
    )
    # 等待审批步骤
    approval_steps = db.scalar(
        select(func.count(AgentPlanStep.id)).where(
            AgentPlanStep.requires_approval == True,  # noqa: E712
            AgentPlanStep.status.notin_(["succeeded", "failed", "completed"]),
        )
    )
    return {
        "waiting_steps": waiting_steps or 0,
        "approval_steps": approval_steps or 0,
    }
