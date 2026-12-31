"""Execution Manager：Agent Runtime 步骤执行编排（Phase 2.2）。

职责：
- Step 执行：PlanStep → 服务端参数注入 → agent_tool_catalog.invoke → 回写结果
- Tool Selection：根据 Pipeline Stage/权限/前置条件动态筛选可用工具
- Policy Gate：工具审批 / 高风险门禁统一由网关内的策略引擎判定
- 执行锁：plan_step 级别的并发控制（防止重复执行）
- 超时 + Retry：每 Step 独立 timeout_seconds + max_retries
- 执行日志：每次执行写 agent_execution_log（started/succeeded/failed）
- Async Job 追踪：Job 创建后通过 job_id 追踪，完成后 bridge 恢复

设计约束：
- 模型只负责选择与解释，工具调用由确定性代码执行
- 工具执行只能走统一目录 agent_tool_catalog.invoke，禁止直接调用注册表里的 fn
  （直接调用会跳过 input_model 校验、preconditions 与错误分类）
- 同步步骤不再创建 Task/TaskStage：AgentPlanStep 是计划状态，
  Task/TaskStage/Job 只在真正产生生产任务（Job）时由 task_orchestrator 关联
"""
from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum
from typing import Any
import uuid

from sqlalchemy.orm import Session

from app.services.agent_governance import (
    PolicyDecision,
    evaluate_tool_policy,
)
from app.services.agent_runtime import (
    ExecutionRecord,
    log_execution,
    log_step_end,
    log_step_start,
    StepResult,
)


# ── 常量 ──────────────────────────────────────────────────────────────

class ExecutionStatus(Enum):
    """执行状态（对齐 plan_step status）。"""

    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    WAITING_JOB = "waiting_job"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_USER = "waiting_user"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


# 执行锁超时（秒）：一个 step 在 running 状态超过此时间自动解锁
EXECUTION_LOCK_TIMEOUT_SECONDS = 1800  # 30 分钟


# ── 工具加载 ──────────────────────────────────────────────────────────

def _get_tool_registry() -> dict:
    """获取工具注册表（C0：经统一目录合并三套注册表）。"""
    try:
        from app.services.agent_tool_catalog import all_raw_specs

        return all_raw_specs()
    except ImportError:
        return {}


def _get_tool_spec(tool_name: str) -> dict | None:
    """获取工具注册信息（C0：经统一目录）。"""
    return _get_tool_registry().get(tool_name)


# ── 执行锁 ────────────────────────────────────────────────────────────

def _acquire_step_lock(db: Session, step_id: str) -> str | None:
    """原子获取步骤执行锁（A11：条件 UPDATE，不再「读状态 → 判断 → 写」）。

    只有 status ∈ (pending, ready) 时才能把状态置为 running 并写入 lock_owner；
    以 rowcount == 1 判定抢锁成功。返回 lock_owner（失败返回 None）。

    超时回收不在抢锁路径里做：由 reclaim_stale_steps() 显式调用，
    避免把仍在运行的同步工具误判为死锁并改成 failed。
    """
    from sqlalchemy import update

    from app.models.agent import AgentPlanStep

    owner = str(uuid.uuid4())
    now = datetime.now()
    result = db.execute(
        update(AgentPlanStep)
        .where(
            AgentPlanStep.id == step_id,
            AgentPlanStep.status.in_(("pending", "ready")),
        )
        .values(status="running", started_at=now, lock_owner=owner)
    )
    if result.rowcount != 1:
        db.flush()
        return None
    db.flush()
    return owner


def _release_step_lock(
    db: Session,
    step_id: str,
    *,
    status: str = "succeeded",
    result: dict | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    lock_owner: str | None = None,
    confirmation_id: str | None = None,
) -> bool:
    """释放步骤执行锁并更新状态。

    传入 lock_owner 时校验持有者，防止 A 线程释放 B 线程的锁（返回 False 表示不是持有者）。
    """
    from sqlalchemy import update

    from app.models.agent import AgentPlanStep

    values: dict[str, Any] = {
        "status": status,
        "completed_at": datetime.now(),
        "lock_owner": None,
    }
    if result is not None:
        values["result"] = result
    if error_code is not None:
        values["error_code"] = error_code
    if error_message is not None:
        values["error_message"] = error_message
    if confirmation_id is not None:
        values["confirmation_id"] = confirmation_id

    stmt = update(AgentPlanStep).where(AgentPlanStep.id == step_id)
    if lock_owner is not None:
        stmt = stmt.where(AgentPlanStep.lock_owner == lock_owner)
    res = db.execute(stmt.values(**values))
    db.flush()
    return res.rowcount == 1


def reclaim_stale_steps(
    db: Session,
    *,
    now: datetime | None = None,
    timeout_seconds: int | None = None,
) -> dict:
    """回收超时的 running 步骤（A11）。

    规则：
    - running 超过 timeout_seconds × 2（默认 1800s × 2）→ 回到 pending，retry_count + 1
    - retry_count 达到 max_retries → failed(error_code="lock_timeout")

    Phase A 只提供函数与测试，不接入调度（Phase B 由 Worker 调用）。
    返回 {"reclaimed": [...], "failed": [...]}。
    """
    from sqlalchemy import select

    from app.models.agent import AgentPlanStep

    now = now or datetime.now()
    base_timeout = timeout_seconds or EXECUTION_LOCK_TIMEOUT_SECONDS
    rows = db.scalars(
        select(AgentPlanStep).where(AgentPlanStep.status == "running")
    ).all()

    reclaimed: list[str] = []
    failed: list[str] = []
    for step in rows:
        if step.started_at is None:
            continue
        step_timeout = (step.timeout_seconds or base_timeout) * 2
        elapsed = (now - step.started_at).total_seconds()
        if elapsed <= step_timeout:
            continue

        retry_count = (step.retry_count or 0) + 1
        step.retry_count = retry_count
        step.lock_owner = None
        max_retries = step.max_retries if step.max_retries is not None else 3
        if retry_count >= max_retries:
            step.status = "failed"
            step.error_code = "lock_timeout"
            step.error_message = f"执行锁超时 ({int(elapsed)}s)，已达最大重试次数 {max_retries}"
            failed.append(step.id)
        else:
            step.status = "pending"
            step.started_at = None
            reclaimed.append(step.id)
    if reclaimed or failed:
        db.flush()
    return {"reclaimed": reclaimed, "failed": failed}


# ── Goal 级锁（A11）────────────────────────────────────────────────────

GOAL_LOCK_TTL_SECONDS = 300


def _acquire_goal_lock(db: Session, goal_id: str, *, ttl_seconds: int = GOAL_LOCK_TTL_SECONDS) -> bool:
    """原子获取 Goal 级执行锁（条件 UPDATE）。

    只有 locked_until 为空或已过期时才能写入新的 locked_until；
    拿不到锁返回 False（调用方应返回 status="busy"，不执行任何步骤）。
    """
    from sqlalchemy import and_, or_, update

    from app.models.agent import AgentGoal

    now = datetime.now()
    locked_until = now + timedelta(seconds=ttl_seconds)
    result = db.execute(
        update(AgentGoal)
        .where(
            AgentGoal.id == goal_id,
            or_(AgentGoal.locked_until.is_(None), AgentGoal.locked_until < now),
        )
        .values(locked_until=locked_until)
    )
    db.flush()
    return result.rowcount == 1


def _release_goal_lock(db: Session, goal_id: str) -> None:
    """释放 Goal 级执行锁。"""
    from sqlalchemy import update

    from app.models.agent import AgentGoal

    db.execute(
        update(AgentGoal).where(AgentGoal.id == goal_id).values(locked_until=None)
    )
    db.flush()


# ── 审批粒度（A7 / P0-8）──────────────────────────────────────────────

# 被视为高风险的等级（与 agent_governance.evaluate_tool_policy 保持一致）
_HIGH_RISK = "high"


def _step_needs_approval(spec: dict, step) -> bool:
    """步骤是否需要审批：工具 spec 要求 OR 高风险 OR 计划中显式声明（取 OR）。"""
    return bool(
        spec.get("requires_approval")
        or spec.get("risk_level") == _HIGH_RISK
        or getattr(step, "requires_approval", False)
    )


def _step_is_approved(db: Session, step) -> tuple[bool, str | None]:
    """步骤是否已获得绑定到它的、尚未被消费的审批。

    返回 (approved, confirmation_id)。判定条件：
    - step.confirmation_id 非空
    - 对应 AgentConfirmation.status == "approved"
    - 该审批尚未被本步骤消费过（step.result["executed_confirmation_id"] 不等于它）
    """
    from app.models.agent import AgentConfirmation

    confirmation_id = getattr(step, "confirmation_id", None)
    if not confirmation_id:
        return False, None
    confirmation = db.get(AgentConfirmation, confirmation_id)
    if confirmation is None or confirmation.status != "approved":
        return False, None
    result = step.result if isinstance(step.result, dict) else {}
    if result.get("executed_confirmation_id") == confirmation_id:
        return False, None
    return True, confirmation_id


def _ensure_step_confirmation(
    db: Session,
    *,
    step,
    session_id: str | None,
    args: dict,
) -> str | None:
    """B4：步骤需要审批但还没有绑定审批记录时，自动创建（幂等）。

    使用 approvals.create_confirmation_in_transaction（只 add/flush，不 commit）：
    事务所有权归 Runtime 入口，让审批记录、AgentTask 与 PlanStep 的
    waiting_approval / confirmation_id 落在同一事务里，中途异常整体回滚，
    不会残留孤立审批记录，也不会提前提交步骤锁（Phase G / P0-1）。
    同会话同工具同入参复用 pending 记录，因此同一步骤重复 tick 只会有 1 条审批。
    没有 session_id 时无法归属审批，返回 None（步骤仍进入 waiting_approval）。
    """
    if not session_id:
        return None
    from app.services import approvals

    confirmation = approvals.create_confirmation_in_transaction(
        db,
        session_id=session_id,
        tool_name=step.tool_name or "",
        args=args or {},
        goal=(step.description or f"执行 {step.tool_name}（需人工审批）")[:200],
    )
    return confirmation.id


def apply_confirmation_execution(
    db: Session,
    *,
    confirmation_id: str,
    data: dict | None = None,
    ok: bool = True,
    error_code: str | None = None,
    error_message: str | None = None,
    goal=None,
    session_id: str | None = None,
    project_id: str | None = None,
) -> int:
    """C5：审批在页面执行后，把执行结果同步回绑定该审批的 Runtime 步骤。

    合成 / 导出 / 返工等非幂等工具若被页面执行过一次，下一轮 Runtime 恢复不能再执行
    第二次。这里把 `executed_confirmation_id` 写进步骤结果，`_step_is_approved` 与
    `_resume_step_after_approval` 都会据此视为已消费。返回被同步的步骤数。
    """
    from sqlalchemy import select

    from app.models.agent import AgentPlanStep

    rows = list(
        db.scalars(
            select(AgentPlanStep).where(
                AgentPlanStep.confirmation_id == confirmation_id,
                AgentPlanStep.status.in_(("waiting_approval", "pending")),
            )
        ).all()
    )
    if not rows:
        return 0

    payload = {
        "ok": ok,
        "data": data or {},
        "error_code": error_code,
        "error_message": error_message,
        "executed_confirmation_id": confirmation_id,
    }
    for step in rows:
        step.result = payload
        step.lock_owner = None
        if not ok:
            step.status = "failed"
            step.error_code = error_code or "approval_execute_failed"
            step.error_message = (error_message or "审批执行失败")[:1000]
            step.completed_at = datetime.now()
            continue
        job_id = (data or {}).get("job_id")
        if job_id:
            _route_job_result(
                db,
                step=step,
                job_id=str(job_id),
                result_payload=payload,
                session_id=session_id,
                project_id=project_id,
                goal=goal,
            )
        else:
            step.status = "succeeded"
            step.error_code = None
            step.error_message = None
            step.completed_at = datetime.now()
    db.flush()
    return len(rows)


# ── 结果分流（A5 / P0-6）──────────────────────────────────────────────

def ensure_goal_task(db: Session, goal):
    """取 Goal 的统一 Task（承载该目标下所有 Job 阶段），没有则新建并回写 goal.task_id。

    一个 Goal ↔ 一个 AgentTask ↔ 一个统一 Task（Phase B 通用约束）：
    调试接口创建的 Goal 没有 task_id 时才新建，正常链路由 /chat 复用已有 Task。
    """
    from app.models.task import Task
    from app.services import task_orchestrator

    task_id = getattr(goal, "task_id", None)
    if task_id:
        existing = db.get(Task, task_id)
        if existing is not None:
            return existing

    title = (getattr(goal, "description", "") or "Agent 目标")[:200]
    task = task_orchestrator.create_task(
        db,
        session_id=getattr(goal, "session_id", None),
        task_type="agent_goal",
        title=title,
        agent_task_id=getattr(goal, "agent_task_id", None),
        project_id=getattr(goal, "project_id", None),
    )
    goal.task_id = task.id
    db.flush()
    return task


def _ensure_task_stage_for_job(
    db: Session,
    *,
    step,
    job_id: str,
    session_id: str | None,
    project_id: str | None,
    goal=None,
):
    """把步骤产生的 Job 挂成统一 Task 的阶段，让 bridge_job_event 能闭环。

    幂等：同一 job_id 已有 TaskStage 时直接复用，不重复建 Task。
    传入 goal 时挂到 Goal 的统一 Task（B6），否则退回旧行为（一步一个 Task）。
    """
    from sqlalchemy import select

    from app.models.task import TaskStage
    from app.services import task_orchestrator

    existing = db.scalars(select(TaskStage).where(TaskStage.job_id == job_id)).first()
    if existing is not None:
        if goal is not None:
            # run_generate 等工具自己建过 Task：统一到 Goal 的 Task，保证
            # 一个 Goal 的所有 TaskStage 都挂同一个 Task（B6 验收口径）
            goal_task = ensure_goal_task(db, goal)
            if existing.task_id != goal_task.id:
                existing.task_id = goal_task.id
                db.flush()
        return existing

    title = (step.description or step.tool_name or "Agent 步骤")[:200]
    if goal is not None:
        task = ensure_goal_task(db, goal)
    else:
        task = task_orchestrator.create_task(
            db,
            session_id=session_id,
            task_type="agent_step",
            title=title,
            project_id=project_id,
        )
    return task_orchestrator.attach_job_stage(
        db,
        task,
        job_id=job_id,
        stage_key=(step.step_key or step.tool_name or "agent_step")[:64],
        stage_name=title,
    )


def _route_job_result(
    db: Session,
    *,
    step,
    job_id: str,
    result_payload: dict,
    session_id: str | None,
    project_id: str | None,
    goal=None,
) -> str:
    """Job 结果 → 步骤状态。Job 创建成功只代表进入 waiting_job（除非已终态）。

    返回最终写入的 step.status。
    """
    from app.models import Job

    step.job_id = job_id
    if goal is not None:
        # C7 目标预算：新创建（或首次路由）的 Job 计入账本，重复路由同一 Job 不会重复计数
        from app.services.goal_budget import record_job_created

        record_job_created(db, getattr(goal, "goal_id", None), job_id)
    _ensure_task_stage_for_job(
        db,
        step=step,
        job_id=job_id,
        session_id=session_id,
        project_id=project_id,
        goal=goal,
    )

    job = db.get(Job, job_id)
    now = datetime.now()
    if job is None:
        step.status = "failed"
        step.error_code = "job_not_found"
        step.error_message = f"工具返回的 Job {job_id} 不存在"
        step.completed_at = now
        step.result = result_payload
        db.flush()
        return step.status

    if job.status == "succeeded":
        # C8：Job 成功 ≠ 产物可用，按阶段 DAG 再校验一次（文件缺失/版本失效会在这里失败）
        from app.services.artifact_verifier import verify_job_artifact

        check = verify_job_artifact(db, job_id=job_id, project_id=project_id)
        if check is not None and not check.ok:
            step.status = "failed"
            step.error_code = "artifact_verification_failed"
            step.error_message = check.message[:1000]
        else:
            step.status = "succeeded"
        step.completed_at = now
    elif job.status in ("failed", "cancelled"):
        step.status = "failed"
        step.error_code = "job_failed" if job.status == "failed" else "job_cancelled"
        step.error_message = f"Job {job_id} 状态为 {job.status}"
        step.completed_at = now
    else:
        step.status = "waiting_job"
    step.result = result_payload
    # A11：步骤已离开 running（进入终态或等待态），释放执行锁
    step.lock_owner = None
    db.flush()
    return step.status


def _route_confirmation_result(
    db: Session,
    *,
    step,
    data: dict,
    result_payload: dict,
) -> str | None:
    """工具返回 confirmation_id 时进入 waiting_approval（审批与执行分离）。

    批量工具可能返回 confirmation_ids：全部存入 result，step.confirmation_id 取第一个。
    返回写入的 step.status，未命中返回 None。
    """
    from app.models.agent import AgentConfirmation

    ids: list[str] = []
    raw_ids = data.get("confirmation_ids")
    if isinstance(raw_ids, list):
        ids.extend([str(i) for i in raw_ids if i])
    single = data.get("confirmation_id")
    if single:
        ids.append(str(single))
    if not ids:
        return None

    pending = [
        cid
        for cid in ids
        if (db.get(AgentConfirmation, cid) is not None
            and db.get(AgentConfirmation, cid).status == "pending")
    ]
    if not pending:
        return None

    result_payload["confirmation_ids"] = ids
    step.confirmation_id = ids[0]
    step.status = "waiting_approval"
    step.result = result_payload
    db.flush()
    return step.status


# ── Task 映射 ─────────────────────────────────────────────────────────

# ── Tool Selection ────────────────────────────────────────────────────

def select_tools(
    *,
    pipeline_stage: str | None = None,
    permission: str | None = None,
    exclude_approval: bool = False,
    risk_max: str = "high",
) -> list[dict]:
    """动态工具筛选：根据 Pipeline Stage / 权限 / 风险等级返回可用工具。

    供 Planner.generate() 在 Context Snapshot 基础上缩小候选范围。
    """
    registry = _get_tool_registry()
    risk_order = {"low": 0, "medium": 1, "high": 2}

    tools = []
    for name, spec in registry.items():
        if permission and spec.get("permission") != permission:
            continue
        if exclude_approval and spec.get("requires_approval"):
            continue
        if risk_order.get(spec.get("risk_level", "low"), 0) > risk_order.get(risk_max, 2):
            continue
        tools.append(
            {
                "name": name,
                "description": spec.get("description", ""),
                "permission": spec.get("permission", "read"),
                "risk_level": spec.get("risk_level", "low"),
                "requires_approval": spec.get("requires_approval", False),
                "timeout_seconds": spec.get("timeout_seconds", 30),
                "params": spec.get("params", {}),
            }
        )
    return tools


# ── 步骤执行 ──────────────────────────────────────────────────────────

def execute_step(
    db: Session,
    *,
    step_id: str,
    plan_id: str | None = None,
    goal_id: str | None = None,
    session_id: str | None = None,
    project_id: str | None = None,
    agent_task_id: str | None = None,
    timeout_override: int | None = None,
    goal=None,
) -> dict:
    """执行单个 PlanStep。

    流程：
    1. 获取执行锁（CAS: pending/ready → running）
    2. 审批门禁（按步骤绑定的 AgentConfirmation）
    3. 预算检查
    4. 映射为 Task + TaskStage
    5. 写 agent_execution_log（started）
    6. 调用 Tool
    7. 回写结果 + 释放锁 + 完成日志

    返回 {"success": bool, "step_id": str, "result": dict, "policy": str, "error": str|None}
    """
    from app.models.agent import AgentPlanStep

    step = db.get(AgentPlanStep, step_id)
    if step is None:
        return {"success": False, "step_id": step_id, "result": {}, "policy": "DENY", "error": "step_not_found"}

    tool_name = step.tool_name or ""

    # 1. 获取执行锁（A11：条件 UPDATE，rowcount==1 才算拿到；失败直接返回，不执行工具）
    lock_owner = _acquire_step_lock(db, step_id)
    if not lock_owner:
        db.refresh(step)
        return {
            "success": False,
            "step_id": step_id,
            "result": {},
            "policy": "DENY",
            "error": f"无法获取执行锁，当前状态: {step.status}",
        }

    # 2. 服务端参数注入（审批记录需要与真正执行的参数一致，因此提前到门禁之前）
    from app.services.agent_tool_catalog import inject_args, invoke

    spec = _get_tool_spec(tool_name) or {}
    args = inject_args(
        tool_name,
        step.args,
        session_id=session_id,
        project_id=project_id,
    )

    # 3. 审批门禁（A7 / P0-8）：按步骤绑定的审批判定，不再接收循环级 approved 布尔值
    step_approved, bound_confirmation_id = _step_is_approved(db, step)
    if _step_needs_approval(spec, step) and not step_approved:
        # 需要审批但当前没有绑定到本步骤的可用批准 → 自动申请审批 + waiting_approval（B4）
        confirmation_id = _ensure_step_confirmation(
            db, step=step, session_id=session_id, args=args
        )
        _release_step_lock(
            db,
            step_id,
            status="waiting_approval",
            error_code="approval_required",
            lock_owner=lock_owner,
            confirmation_id=confirmation_id,
        )
        return {
            "success": False,
            "step_id": step_id,
            "step_status": "waiting_approval",
            "result": {},
            "policy": "REQUIRE_CONFIRMATION",
            "confirmation_id": confirmation_id,
            "error": f"工具 '{tool_name}' 需要人工审批",
        }
    # 3. 预算由目标级账本统一约束（C7）：创建 Job 前已在 Runtime / 工具层检查，
    #    这里不再接收单轮 ToolBudget，避免两套预算互相覆盖。

    # 4. 写执行日志（started）
    started_at = datetime.now()
    log_id = log_step_start(
        db,
        goal_id=goal_id or "",
        plan_id=plan_id,
        step_id=step_id,
        tool_name=tool_name,
        input_data=args,
    )

    # 5. 执行（唯一合法入口：统一工具目录 agent_tool_catalog.invoke）
    tool_result = invoke(db, tool_name, approved=step_approved, **args)
    duration_ms = int((datetime.now() - started_at).total_seconds() * 1000)
    # C7 目标预算：每次真实执行都计入步骤用量（等待审批/等待 Job 的重复进入不重复计数）
    from app.services.goal_budget import record_step_executed

    record_step_executed(db, goal_id)

    result_payload = {
        "ok": bool(tool_result.ok),
        "data": tool_result.data,
        "error_code": tool_result.error_code,
        "error_message": tool_result.error_message,
        "duration_ms": tool_result.duration_ms,
    }
    # A7：记录本步骤消费过的审批，保证同一审批不会被重复使用
    if step_approved and bound_confirmation_id:
        result_payload["executed_confirmation_id"] = bound_confirmation_id

    if tool_result.ok:
        data = tool_result.data if isinstance(tool_result.data, dict) else {}
        routed_status = None

        # a. 产生 Job → waiting_job（Job 已终态则直接收敛）
        job_id = data.get("job_id")
        if job_id:
            step.result = result_payload
            routed_status = _route_job_result(
                db,
                step=step,
                job_id=str(job_id),
                result_payload=result_payload,
                session_id=session_id,
                project_id=project_id,
                goal=goal,
            )
        else:
            # b. 产生审批记录 → waiting_approval
            routed_status = _route_confirmation_result(
                db, step=step, data=data, result_payload=result_payload
            )
            if routed_status is None:
                # d. 其他同步工具 → succeeded（落库型工具先做产物校验）
                from app.services.artifact_verifier import verify_sync_artifact

                check = verify_sync_artifact(
                    db, tool_name=tool_name, args=args, project_id=project_id
                )
                if check is not None and not check.ok:
                    step.status = "failed"
                    step.error_code = "artifact_verification_failed"
                    step.error_message = check.message[:1000]
                else:
                    step.status = "succeeded"
                step.completed_at = datetime.now()
                step.result = result_payload
                step.lock_owner = None
                db.flush()
                routed_status = step.status

        is_waiting = routed_status in ("waiting_job", "waiting_approval")
        log_step_end(
            db,
            goal_id=goal_id or "",
            plan_id=plan_id,
            step_id=step_id,
            tool_name=tool_name,
            result=StepResult.WAITING if is_waiting else StepResult.SUCCESS,
            output_data=result_payload,
            started_at=started_at,
        )
        return {
            "success": routed_status == "succeeded",
            "step_id": step_id,
            "step_status": routed_status,
            "task_id": None,
            "log_id": log_id,
            "result": result_payload,
            "policy": "ALLOW",
            "duration_ms": duration_ms,
            "error": None,
        }

    # 失败分流：审批等待 / 其余一律 failed，错误码原样写入
    if tool_result.error_code == "approval_required":
        confirmation_id = _ensure_step_confirmation(
            db, step=step, session_id=session_id, args=args
        )
        _release_step_lock(
            db,
            step_id,
            status="waiting_approval",
            result=result_payload,
            error_code="approval_required",
            error_message=tool_result.error_message,
            lock_owner=lock_owner,
            confirmation_id=confirmation_id,
        )
        log_step_end(
            db,
            goal_id=goal_id or "",
            plan_id=plan_id,
            step_id=step_id,
            tool_name=tool_name,
            result=StepResult.WAITING,
            output_data=result_payload,
            error_code="approval_required",
            error_message=tool_result.error_message,
            started_at=started_at,
        )
        return {
            "success": False,
            "step_id": step_id,
            "task_id": None,
            "log_id": log_id,
            "result": result_payload,
            "policy": "REQUIRE_CONFIRMATION",
            "duration_ms": duration_ms,
            "confirmation_id": confirmation_id,
            "error": tool_result.error_message or "需要人工审批",
        }

    _release_step_lock(
        db,
        step_id,
        status="failed",
        result=result_payload,
        error_code=tool_result.error_code,
        error_message=tool_result.error_message,
        lock_owner=lock_owner,
    )
    log_step_end(
        db,
        goal_id=goal_id or "",
        plan_id=plan_id,
        step_id=step_id,
        tool_name=tool_name,
        result=StepResult.FAILED,
        output_data=result_payload,
        error_code=tool_result.error_code,
        error_message=tool_result.error_message,
        started_at=started_at,
    )
    return {
        "success": False,
        "step_id": step_id,
        "task_id": None,
        "log_id": log_id,
        "result": result_payload,
        "policy": "ALLOW",
        "duration_ms": duration_ms,
        "error": tool_result.error_message or tool_result.error_code,
    }


# ── 批量执行 ──────────────────────────────────────────────────────────

def execute_pending_steps(
    db: Session,
    *,
    plan_id: str,
    goal_id: str,
    session_id: str | None = None,
    project_id: str | None = None,
    agent_task_id: str | None = None,
) -> list[dict]:
    """批量执行 Plan 中所有可执行的 pending steps（按并行组）。

    从 Planner.get_next_pending_steps 获取待执行列表，逐步骤执行。
    """
    from app.services.planner import get_next_pending_steps

    results: list[dict] = []

    pending = get_next_pending_steps(db, plan_id)
    for step_info in pending:
        result = execute_step(
            db,
            step_id=step_info["id"],
            plan_id=plan_id,
            goal_id=goal_id,
            session_id=session_id,
            project_id=project_id,
            agent_task_id=agent_task_id,
        )
        results.append(result)

    return results


# ── 状态查询 ──────────────────────────────────────────────────────────

def get_step_execution_status(db: Session, step_id: str) -> dict:
    """获取步骤执行状态（含关联 Task/Job 信息）。"""
    from app.models.agent import AgentPlanStep

    from sqlalchemy import select

    step = db.get(AgentPlanStep, step_id)
    if step is None:
        return {"found": False, "step_id": step_id}

    return {
        "found": True,
        "step_id": step.id,
        "plan_id": step.plan_id,
        "step_index": step.step_index,
        "tool_name": step.tool_name,
        "status": step.status,
        "retry_count": step.retry_count,
        "started_at": step.started_at.isoformat() if step.started_at else None,
        "completed_at": step.completed_at.isoformat() if step.completed_at else None,
        "error_code": step.error_code,
        "error_message": (step.error_message or "")[:200],
    }
