"""Agent Goal 状态查询接口（Phase B B8）。

状态全部来自数据库（agent_goal / agent_plan / agent_plan_step /
agent_execution_log），不读取聊天消息，因此页面刷新后看到的就是真实执行状态。
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.agent import AgentGoal, AgentSession
from app.services.agent_runtime import (
    cancel_goal_run,
    get_goal_status_by_id,
    pause_goal,
    resume_goal_control,
)
from app.services.errors import biz_error

router = APIRouter(prefix="/api/agent", tags=["agent-goals"])


def _session_goal_query(session_id: str):
    return select(AgentGoal).where(AgentGoal.session_id == session_id)


@router.get("/{session_id}/goal")
def get_current_goal(session_id: str, db: Session = Depends(get_db)) -> dict:
    """当前 active Goal 的完整状态；没有 active Goal 时返回 {"goal": null}。"""
    session = db.get(AgentSession, session_id)
    if session is None:
        raise biz_error(code="agent_session_not_found", http=404, message="会话不存在")

    # 优先返回 active Goal；没有 active 时回退到最近一个未被替代的 Goal，
    # 这样目标刚完成/失败后页面刷新仍能看到真实终态（B10 门禁要求）。
    goal = db.scalars(
        _session_goal_query(session_id)
        .where(AgentGoal.status == "active")
        .order_by(AgentGoal.updated_at.desc())
        .limit(1)
    ).first()
    if goal is None:
        goal = db.scalars(
            _session_goal_query(session_id)
            .where(AgentGoal.status != "superseded")
            .order_by(AgentGoal.updated_at.desc())
            .limit(1)
        ).first()
    if goal is None:
        return {"goal": None}
    return get_goal_status_by_id(db, goal.id)


@router.get("/{session_id}/goals")
def list_session_goals(
    session_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    """该会话的历史 Goal 列表（按 updated_at 倒序分页）。"""
    session = db.get(AgentSession, session_id)
    if session is None:
        raise biz_error(code="agent_session_not_found", http=404, message="会话不存在")

    q = _session_goal_query(session_id)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = db.scalars(
        q.order_by(AgentGoal.updated_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    # E6：计划版本数由计划表聚合一次查出（避免逐目标额外请求）
    plan_counts: dict[str, int] = {}
    if rows:
        from app.models.agent import AgentPlan

        goal_ids = [row.id for row in rows]
        count_rows = db.execute(
            select(AgentPlan.goal_id, func.count(AgentPlan.id))
            .where(AgentPlan.goal_id.in_(goal_ids))
            .group_by(AgentPlan.goal_id)
        ).all()
        plan_counts = {gid: int(cnt or 0) for gid, cnt in count_rows}
    return {
        "items": [
            {
                "goal_id": row.id,
                "description": row.description,
                "goal_type": row.goal_type,
                "status": row.status,
                "lifecycle_state": row.lifecycle_state,
                "project_id": row.project_id,
                "fingerprint": row.fingerprint,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                "plan_count": plan_counts.get(row.id, 0),
            }
            for row in rows
        ],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }

@router.get("/projects/{project_id}/goal")
def get_project_goal(project_id: str, db: Session = Depends(get_db)) -> dict:
    """项目横幅用：返回该项目第一个非终态目标的摘要；没有时返回空目标。"""
    from app.services.goal_manager import list_goals_by_project

    terminal_states = ("completed", "failed", "cancelled")
    picked = None
    for row in list_goals_by_project(db, project_id):
        if row.status != "active":
            continue
        if (row.lifecycle_state or "") in terminal_states:
            continue
        picked = row
        break
    if picked is None:
        return {"goal": None}
    status = get_goal_status_by_id(db, picked.goal_id, log_limit=0)
    headline = ""
    for stage in status.get("stage_progress") or []:
        total = stage.get("total") or 0
        if total <= 0:
            continue
        done = stage.get("done") or 0
        reviewed = stage.get("reviewed") or 0
        label = stage.get("label") or stage.get("stage") or ""
        headline = f"{label} {done}/{total}（已审 {reviewed}）"
        break
    waiting = status.get("waiting") or {}
    waiting_count = 0
    for key in ("approvals", "jobs", "user", "reviews"):
        waiting_count += len(waiting.get(key) or [])
    return {
        "goal": {
            "goal_id": picked.goal_id,
            "session_id": picked.session_id,
            "description": picked.description,
            "lifecycle_state": picked.lifecycle_state,
            "waiting_count": waiting_count,
            "headline": headline,
        }
    }


@router.get("/goals/{goal_id}")
def get_goal_by_goal_id(goal_id: str, db: Session = Depends(get_db)) -> dict:
    """按 goal_id 查询完整状态（与 /{session_id}/goal 同一份载荷）。"""
    status = get_goal_status_by_id(db, goal_id)
    if not status.get("goal"):
        raise biz_error(code="agent_goal_not_found", http=404, message="目标不存在")
    return status


class CancelGoalRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=200)


def _control_response(db: Session, goal_id: str, outcome: dict) -> dict:
    if not outcome.get("ok"):
        if outcome.get("error") == "goal_not_found":
            raise biz_error(code="agent_goal_not_found", http=404, message="目标不存在")
        raise biz_error(
            code="agent_goal_terminal",
            http=409,
            message=f"目标已结束（{outcome.get('status')}），不能再操作",
        )
    db.commit()
    return get_goal_status_by_id(db, goal_id)


@router.post("/goals/{goal_id}/pause")
def pause_goal_endpoint(goal_id: str, db: Session = Depends(get_db)) -> dict:
    """暂停目标：不再推进新步骤；已在跑的 Job 不取消。"""
    return _control_response(db, goal_id, pause_goal(db, goal_id))


@router.post("/goals/{goal_id}/resume")
def resume_goal_endpoint(goal_id: str, db: Session = Depends(get_db)) -> dict:
    """恢复目标并立即同步推进一次（受 MAX_STEPS 与 60 秒上限约束）。"""
    from app.services.agent_runtime import tick

    outcome = resume_goal_control(db, goal_id)
    _control_response(db, goal_id, outcome)
    tick(None, goal_id, trigger="manual", db=db)
    db.commit()
    return get_goal_status_by_id(db, goal_id)


@router.post("/goals/{goal_id}/cancel")
def cancel_goal_endpoint(
    goal_id: str,
    payload: CancelGoalRequest | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """取消目标：在途 Job 与 pending 审批一并取消，执行记录保留。"""
    reason = payload.reason if payload is not None else None
    return _control_response(db, goal_id, cancel_goal_run(db, goal_id, reason=reason))


class GoalBudgetRequest(BaseModel):
    """调整目标预算（只允许提高，或降低到不低于当前用量）。"""

    max_jobs: int | None = Field(default=None, ge=1)
    max_llm_calls: int | None = Field(default=None, ge=1)
    max_wall_seconds: int | None = Field(default=None, ge=1)
    max_steps: int | None = Field(default=None, ge=1)


@router.post("/goals/{goal_id}/budget")
def adjust_goal_budget_endpoint(
    goal_id: str,
    payload: GoalBudgetRequest,
    db: Session = Depends(get_db),
) -> dict:
    """调整目标级预算；提高上限后自动解除预算等待态并继续推进一次（C7）。"""
    from app.services.agent_runtime import tick
    from app.services.goal_budget import set_limits

    _, error = set_limits(
        db,
        goal_id,
        max_jobs=payload.max_jobs,
        max_llm_calls=payload.max_llm_calls,
        max_wall_seconds=payload.max_wall_seconds,
        max_steps=payload.max_steps,
    )
    if error == "goal_not_found":
        raise biz_error(code="agent_goal_not_found", http=404, message="目标不存在")
    if error == "cannot_lower_below_usage":
        raise biz_error(
            code="budget_below_usage",
            http=400,
            message="新上限不能低于当前已用量",
        )
    db.commit()
    tick(None, goal_id, trigger="manual", db=db)
    db.commit()
    return get_goal_status_by_id(db, goal_id)


# ── E1：计划历史 ────────────────────────────────────────────────────

@router.get("/goals/{goal_id}/plans")
def list_goal_plans(goal_id: str, db: Session = Depends(get_db)) -> dict:
    """该目标所有 plan revision 的摘要（按 revision 倒序）。

    返回：plan_id、revision、status、parent_plan_id、reason、created_at、steps_count。
    reason 优先取 goal_spec 中的描述，兜底按 revision 与 parent_plan_id 推断。
    """
    from app.models.agent import AgentPlan, AgentPlanStep

    goal = db.get(AgentGoal, goal_id)
    if goal is None:
        raise biz_error(code="agent_goal_not_found", http=404, message="目标不存在")

    plan_rows = db.scalars(
        select(AgentPlan)
        .where(AgentPlan.goal_id == goal_id)
        .order_by(AgentPlan.revision.desc())
    ).all()

    # 预取各 plan 的步骤数（批量，避免 N+1）
    plan_ids = [p.id for p in plan_rows]
    step_counts: dict[str, int] = {}
    if plan_ids:
        from sqlalchemy import and_
        count_rows = db.execute(
            select(AgentPlanStep.plan_id, func.count(AgentPlanStep.id))
            .where(AgentPlanStep.plan_id.in_(plan_ids))
            .group_by(AgentPlanStep.plan_id)
        ).all()
        step_counts = {row[0]: row[1] for row in count_rows}

    items = []
    for p in plan_rows:
        reason = _plan_reason(p, db)
        items.append({
            "plan_id": p.id,
            "revision": p.revision,
            "status": p.status,
            "parent_plan_id": getattr(p, "parent_plan_id", None),
            "reason": reason,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "steps_count": step_counts.get(p.id, 0),
        })
    return {"items": items, "goal_id": goal_id}


def _plan_reason(plan: "AgentPlan", db: Session) -> str | None:
    """从 plan_json 或上下文推断本条 revision 的触发原因。"""
    plan_json = getattr(plan, "plan_json", None) or {}
    if isinstance(plan_json, dict):
        spec_reason = plan_json.get("reason") or plan_json.get("trigger")
        if spec_reason:
            return str(spec_reason)
    # 兜底：revision 为 1 时是初始计划，否则标为重新规划
    if plan.revision == 1:
        return "初始计划"
    return "重新规划"


@router.get("/goals/{goal_id}/plans/{plan_id}")
def get_goal_plan_detail(goal_id: str, plan_id: str, db: Session = Depends(get_db)) -> dict:
    """指定 revision 的完整步骤列表（只读）。"""
    from app.models.agent import AgentPlan
    from app.services.planner import get_plan_steps

    goal = db.get(AgentGoal, goal_id)
    if goal is None:
        raise biz_error(code="agent_goal_not_found", http=404, message="目标不存在")
    plan = db.get(AgentPlan, plan_id)
    if plan is None or plan.goal_id != goal_id:
        raise biz_error(code="agent_plan_not_found", http=404, message="计划版本不存在或不属于该目标")

    steps = get_plan_steps(db, plan_id)
    return {
        "plan_id": plan.id,
        "revision": plan.revision,
        "status": plan.status,
        "parent_plan_id": getattr(plan, "parent_plan_id", None),
        "reason": _plan_reason(plan, db),
        "created_at": plan.created_at.isoformat() if plan.created_at else None,
        "steps": steps,
    }


# ── E1：单步重试 ────────────────────────────────────────────────────

class RetryStepRequest(BaseModel):
    """单步重试（可选是否跳过当前步骤）。"""
    skip: bool = False


@router.post("/goals/{goal_id}/steps/{step_id}/retry")
def retry_goal_step(
    goal_id: str,
    step_id: str,
    payload: RetryStepRequest | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """单步重试：仅允许 status ∈ {failed, waiting_user} 且 error_code 不属于确定性错误的步骤。

    不允许时返回 409 并说明原因（复用 Replanner 的 classify_error 分类表）。
    行为：重置为 pending、retry_count+1、写执行日志（trigger=manual），然后调用一次 tick。
    """
    from app.models.agent import AgentGoal, AgentPlanStep
    from app.services.agent_runtime import tick
    from app.services.replanner import ErrorContext, ReplanAction, classify_error

    goal = db.get(AgentGoal, goal_id)
    if goal is None:
        raise biz_error(code="agent_goal_not_found", http=404, message="目标不存在")
    step = db.get(AgentPlanStep, step_id)
    if step is None:
        raise biz_error(code="agent_step_not_found", http=404, message="步骤不存在")
    if str(step.plan_id) not in _goal_plan_ids(db, goal_id):
        raise biz_error(code="agent_step_not_found", http=404, message="步骤不属于该目标")

    skip = bool(payload and payload.skip)
    status_now = step.status or ""

    if status_now not in ("failed", "waiting_user"):
        raise biz_error(
            code="agent_step_not_retryable",
            http=409,
            message=f"步骤当前状态为 {status_now}，只有 failed 或 waiting_user 的步骤可以重试",
        )

    # 复用 Replanner 的错误分类：确定性错误不允许重试
    if not skip:
        ctx = ErrorContext(
            step_id=step_id,
            tool_name=step.tool_name or "",
            error_code=step.error_code,
            error_message=step.error_message,
            retry_count=step.retry_count or 0,
        )
        action = classify_error(ctx)
        if action in (ReplanAction.FAIL, ReplanAction.CANCEL):
            raise biz_error(
                code="agent_step_not_retryable",
                http=409,
                message=f"该步骤的错误（{step.error_code or '未指定'}）属于确定性错误（{action.value}），重试无意义。"
                        " 可以调整目标或跳过该步骤后重新规划",
            )

    # 重置为 pending，retry_count+1
    step.status = "pending"
    step.retry_count = (step.retry_count or 0) + 1
    step.error_code = None
    step.error_message = None
    step.result = None
    db.flush()

    # 写执行日志
    from app.models.agent import AgentExecutionLog
    log = AgentExecutionLog(
        id=_exec_log_id(),
        goal_id=goal_id,
        plan_id=step.plan_id,
        step_id=step_id,
        tool_name=step.tool_name,
        status="pending",
        error_code=None,
        error_message="",
        duration_ms=0,
        started_at=datetime.now(),
    )
    db.add(log)
    db.flush()

    db.commit()
    tick(None, goal_id, trigger="manual", db=db)
    db.commit()
    return get_goal_status_by_id(db, goal_id)


# ── E1：调整目标规格 ────────────────────────────────────────────────

class GoalSpecPatchRequest(BaseModel):
    """调整目标规格（target_stage / scope / stop_before / allow_regenerate）。
    指纹变化时 supersede 旧目标、创建新目标（在途 Job 由新计划 track）。
    """
    target_stage: str | None = Field(default=None, max_length=32)
    scope: dict | None = None
    stop_before: list[str] | None = None
    allow_regenerate: bool | None = None


@router.post("/goals/{goal_id}/spec")
def adjust_goal_spec(
    goal_id: str,
    payload: GoalSpecPatchRequest,
    db: Session = Depends(get_db),
) -> dict:
    """调整目标规格：服务端用 GoalSpec 模型校验；指纹变化时 supersede 旧目标并创建新目标。

    不提供「直接编辑计划步骤」的接口（计划由代码根据状态生成，这是已确认的决策）。
    """
    from app.services.goal_manager import Goal, compute_fingerprint, get_or_create_goal
    from app.services.goal_spec import GoalSpec, GoalScope

    goal_row = db.get(AgentGoal, goal_id)
    if goal_row is None:
        raise biz_error(code="agent_goal_not_found", http=404, message="目标不存在")
    if goal_row.status != "active":
        raise biz_error(
            code="agent_goal_terminal",
            http=409,
            message=f"目标已结束（{goal_row.status}），不能再调整",
        )

    # 基于当前约束构建原 GoalSpec（不全的部分用新值覆盖）
    constraints = dict(goal_row.constraints or {})
    existing_spec_raw = constraints.get("goal_spec") or {}
    if not isinstance(existing_spec_raw, dict):
        existing_spec_raw = {}

    target_stage = payload.target_stage or existing_spec_raw.get("target_stage", "keyframes")
    scope_data = payload.scope if payload.scope is not None else existing_spec_raw.get("scope", {})
    stop_before = payload.stop_before if payload.stop_before is not None else existing_spec_raw.get("stop_before", [])
    allow_regenerate = (
        payload.allow_regenerate
        if payload.allow_regenerate is not None
        else bool(existing_spec_raw.get("allow_regenerate"))
    )
    budget_raw = existing_spec_raw.get("budget")
    from app.services.goal_spec import GoalBudgetSpec as GBS
    budget = GBS(**budget_raw) if isinstance(budget_raw, dict) else None

    scope = GoalScope(**scope_data) if isinstance(scope_data, dict) else GoalScope()
    spec = GoalSpec(
        target_stage=target_stage,
        scope=scope,
        allow_regenerate=allow_regenerate,
        stop_before=stop_before if isinstance(stop_before, list) else [],
        budget=budget,
        source="rules",
    )

    # 指纹是否变化：新旧都按 GoalSpec 计算，确保同口径比较
    old_fingerprint = goal_row.fingerprint
    if not old_fingerprint:
        # 从已有 constraints 重建旧 GoalSpec，统一用 spec 路径计算指纹
        old_spec = GoalSpec(
            target_stage=existing_spec_raw.get("target_stage", "keyframes"),
            scope=scope,
            allow_regenerate=bool(existing_spec_raw.get("allow_regenerate")),
            stop_before=list(existing_spec_raw.get("stop_before") or []),
            budget=budget,
            source="rules",
        )
        old_fingerprint = compute_fingerprint(
            project_id=goal_row.project_id,
            goal_type=goal_row.goal_type,
            spec=old_spec,
        )
    new_fingerprint = compute_fingerprint(
        project_id=goal_row.project_id,
        goal_type=goal_row.goal_type,
        spec=spec,
    )

    if new_fingerprint == old_fingerprint:
        # 指纹未变：只更新 spec 存储，不创建新目标
        constraints["goal_spec"] = spec.model_dump()
        goal_row.constraints = constraints
        db.commit()
        return get_goal_status_by_id(db, goal_id)

    # 指纹变化：supersede 旧目标 + 创建新目标
    goal_row.status = "superseded"
    goal_row.lifecycle_state = "cancelled"
    constraints["goal_spec"] = spec.model_dump()
    goal_row.constraints = constraints
    db.flush()

    from app.services.agent_runtime import tick
    new_goal = get_or_create_goal(
        db,
        session_id=goal_row.session_id,
        description=goal_row.description,
        project_id=goal_row.project_id,
        goal_type=goal_row.goal_type,
        constraints=dict(goal_row.constraints or {}),
        success_criteria=list(goal_row.success_criteria or []),
        spec=spec,
    )
    db.commit()
    tick(None, new_goal.goal_id, trigger="manual", db=db)
    db.commit()
    return get_goal_status_by_id(db, new_goal.goal_id)


# ── 辅助函数 ────────────────────────────────────────────────────────

def _goal_plan_ids(db: Session, goal_id: str) -> set[str]:
    """该目标所有 plan 的 id 集合。"""
    from app.models.agent import AgentPlan
    rows = db.scalars(
        select(AgentPlan.id).where(AgentPlan.goal_id == goal_id)
    ).all()
    return {str(r) for r in rows}


def _exec_log_id() -> str:
    import uuid
    return uuid.uuid4().hex[:32]


# ── F0 全链路追踪 ─────────────────────────────────────────────────────
@router.get("/goals/{goal_id}/trace")
def get_goal_trace(
    goal_id: str,
    db: Session = Depends(get_db),
    limit: int = Query(100, ge=1, le=500),
) -> dict:
    """返回目标的全链路执行追踪（脱敏后），按 started_at 倒序。"""
    from app.models.agent import AgentExecutionLog
    from app.services.redaction import redact_logs

    logs = db.scalars(
        select(AgentExecutionLog)
        .where(AgentExecutionLog.goal_id == goal_id)
        .order_by(AgentExecutionLog.started_at.desc())
        .limit(limit)
    ).all()

    raw = [
        {
            "id": log.id,
            "goal_id": log.goal_id,
            "plan_id": log.plan_id,
            "step_id": log.step_id,
            "tool_name": log.tool_name,
            "input": log.input,
            "output": log.output,
            "status": log.status,
            "error_code": log.error_code,
            "error_message": log.error_message,
            "started_at": log.started_at.isoformat() if log.started_at else None,
            "completed_at": log.completed_at.isoformat() if log.completed_at else None,
            "duration_ms": log.duration_ms,
            "trigger": log.trigger,
            "job_id": log.job_id,
            "confirmation_id": log.confirmation_id,
            "message_id": log.message_id,
            "llm_prompt_tokens": log.llm_prompt_tokens,
            "llm_completion_tokens": log.llm_completion_tokens,
        }
        for log in logs
    ]

    return {
        "goal_id": goal_id,
        "count": len(raw),
        "limit": limit,
        "logs": redact_logs(raw),
    }


# ── F2 Agent 运行统计 ─────────────────────────────────────────────────
@router.get("/metrics")
def get_agent_metrics(db: Session = Depends(get_db)) -> dict:
    """返回 Agent Runtime 16 项运行指标。"""
    from app.services.agent_metrics import build_metrics
    return build_metrics(db)


# ── F4 记忆管理接口 ───────────────────────────────────────────────────
def _memory_out(m: "AgentMemory") -> dict:
    return {
        "id": m.id,
        "memory_type": m.memory_type,
        "project_id": m.project_id,
        "content": m.content,
        "source": m.source,
        "source_ref": m.source_ref,
        "status": m.status,
        "superseded_by": m.superseded_by,
        "scope_entity": m.scope_entity,
        "expires_at": m.expires_at.isoformat() if m.expires_at else None,
        "last_used_at": m.last_used_at.isoformat() if m.last_used_at else None,
        "use_count": int(m.use_count or 0),
        "created_at": m.created_at.isoformat() if m.created_at else None,
        "updated_at": m.updated_at.isoformat() if m.updated_at else None,
    }


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise biz_error(code="invalid_datetime", http=422, message="时间格式无效（需 ISO 8601）")


@router.get("/memories")
def list_memories_endpoint(
    project_id: str | None = Query(default=None),
    type: str | None = Query(default=None, description="记忆类型：project/preference/experience"),
    status: str | None = Query(default=None, description="默认 active；可传 candidate/superseded/deleted"),
    limit: int = Query(default=100, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    """记忆列表（管理接口）。不带 project_id 时只返回全局记忆（与检索隔离规则一致）。"""
    from app.services import agent_memory as mem_svc

    if type is not None and type not in mem_svc._MEMORY_TYPE_LABELS:
        raise biz_error(code="invalid_memory_type", http=422, message=f"非法记忆类型：{type}")
    try:
        rows = mem_svc.list_memories(
            db,
            project_id=project_id,
            memory_type=type,
            status=status,
            include_deleted=True,
            include_expired=True,
            limit=limit,
        )
    except ValueError as e:
        raise biz_error(code="invalid_memory_status", http=422, message=str(e))
    return {"items": [_memory_out(m) for m in rows], "total": len(rows)}


class MemoryPatchRequest(BaseModel):
    content: str | None = None
    expires_at: str | None = None
    clear_expires_at: bool = False


@router.patch("/memories/{memory_id}")
def patch_memory_endpoint(
    memory_id: str,
    payload: MemoryPatchRequest,
    db: Session = Depends(get_db),
) -> dict:
    """修改记忆：改内容 = supersede（旧记忆保留、新记忆生效）；修改/清除过期时间。"""
    from app.services import agent_memory as mem_svc

    expires = _parse_dt(payload.expires_at)
    try:
        mem, replaced = mem_svc.update_memory(
            db,
            memory_id,
            content=payload.content,
            expires_at=expires,
            clear_expires_at=bool(payload.clear_expires_at),
        )
        db.commit()
    except ValueError as e:
        db.rollback()
        raise biz_error(code="memory_update_failed", http=400, message=str(e))
    return {"memory": _memory_out(mem), "replaced": replaced}


@router.delete("/memories/{memory_id}")
def delete_memory_endpoint(memory_id: str, db: Session = Depends(get_db)) -> dict:
    """软删除记忆（status=deleted，保留记录，不再注入）。"""
    from app.services import agent_memory as mem_svc

    try:
        mem = mem_svc.soft_delete_memory(db, memory_id)
        db.commit()
    except ValueError as e:
        db.rollback()
        raise biz_error(code="memory_delete_failed", http=400, message=str(e))
    return {"memory": _memory_out(mem), "deleted": True}


@router.post("/memories/{memory_id}/confirm")
def confirm_memory_endpoint(memory_id: str, db: Session = Depends(get_db)) -> dict:
    """确认候选记忆（candidate → active），F5 经验记忆生效入口。"""
    from app.services import agent_memory as mem_svc

    try:
        mem = mem_svc.confirm_memory(db, memory_id)
        db.commit()
    except ValueError as e:
        db.rollback()
        raise biz_error(code="memory_confirm_failed", http=400, message=str(e))
    return {"memory": _memory_out(mem), "status": mem.status}
