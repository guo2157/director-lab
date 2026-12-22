"""Agent Runtime 运维体检与安全修复（Phase F F8）。

默认只读：列出超过 N 小时无进展的非终态 Goal 及可能原因，不写库、不写执行日志。
`` --fix``（通过 CLI）只做安全修复：
- 复用 ``agent_resume.sweep(recover_crashed=False)`` 补打恢复标记、回收超时 running 步骤
- 释放已过期的 Goal 执行锁
- 不推进 tick、不改 Job / 审批 / 审核 / 产物等业务数据
每项实际修复写一条 ``AgentExecutionLog``（``trigger="manual"``、``tool_name="agent_doctor"``）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models import Asset, Job
from app.models.agent import AgentConfirmation, AgentExecutionLog, AgentGoal, AgentPlan, AgentPlanStep
from app.services.agent_heartbeat import heartbeat_path, read_heartbeat_file
from app.services.agent_runtime import ExecutionRecord, log_execution
from app.services.execution_manager import EXECUTION_LOCK_TIMEOUT_SECONDS

DEFAULT_STALE_HOURS = 6.0
TERMINAL_GOAL_STATUSES = frozenset({"completed", "failed", "cancelled", "superseded"})
TERMINAL_JOB_STATUSES = frozenset({"succeeded", "failed", "cancelled", "lost"})


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(sep=" ", timespec="seconds") if dt is not None else None


def _latest_plan(db: Session, goal_id: str) -> AgentPlan | None:
    plans = db.scalars(
        select(AgentPlan).where(AgentPlan.goal_id == goal_id).order_by(AgentPlan.revision.desc())
    ).all()
    if not plans:
        return None
    for plan in plans:
        if plan.status == "active":
            return plan
    return plans[0]


def _heartbeat_snapshot(*, now: datetime, data_dir: str | None) -> dict[str, Any]:
    path = heartbeat_path(data_dir)
    beats: dict[str, float] = {}
    exists = path.exists()
    if exists:
        beats = read_heartbeat_file(path)

    from app.core.config import get_settings

    cfg = get_settings()
    stale_after = float(getattr(cfg, "worker_heartbeat_stale_seconds", 120.0) or 120.0)
    now_ts = now.timestamp()
    worker_ts = beats.get("worker")
    agent_ts = beats.get("agent_resume")

    if agent_ts is None:
        status = "not_running"
    elif now_ts - agent_ts <= stale_after:
        status = "ok"
    else:
        status = "stale"

    return {
        "path": str(path),
        "exists": exists,
        "worker_last_beat": worker_ts,
        "agent_resume_last_beat": agent_ts,
        "agent_resume_age_seconds": round(now_ts - agent_ts, 1) if agent_ts is not None else None,
        "agent_resume_status": status,
        "stale_after_seconds": stale_after,
    }


def _job_terminal(job: Job | None) -> bool:
    return job is not None and job.status in TERMINAL_JOB_STATUSES


def _review_target_statuses(db: Session, step: AgentPlanStep) -> list[str]:
    targets = (step.args or {}).get("review_targets") or []
    statuses: list[str] = []
    for target in targets:
        asset_id = target.get("asset_id") if isinstance(target, dict) else None
        asset = db.get(Asset, asset_id) if asset_id else None
        if asset is None or asset.validity != "current":
            statuses.append("expired")
        else:
            statuses.append(asset.review_status or "")
    return statuses


def _reason(code: str, *, fixable: bool = False, detail: str = "", step: AgentPlanStep | None = None, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "code": code,
        "fixable": fixable,
        "detail": detail,
        "step_id": step.id if step is not None else None,
        "step_status": step.status if step is not None else None,
        "job_id": step.job_id if step is not None else None,
        "confirmation_id": step.confirmation_id if step is not None else None,
    }
    item.update(extra)
    return item


def diagnose(
    db: Session,
    *,
    hours: float = DEFAULT_STALE_HOURS,
    now: datetime | None = None,
    data_dir: str | None = None,
) -> dict[str, Any]:
    """只读诊断：返回超过 ``hours`` 小时无进展的非终态 Goal 及可能原因。"""
    now = now or datetime.now()
    cutoff = now - timedelta(hours=float(hours))
    heartbeat = _heartbeat_snapshot(now=now, data_dir=data_dir)

    goals = db.scalars(
        select(AgentGoal).where(AgentGoal.status.notin_(tuple(TERMINAL_GOAL_STATUSES)))
    ).all()

    stale_goals: list[dict[str, Any]] = []
    reason_counts: dict[str, int] = {}

    for goal in goals:
        plan = _latest_plan(db, goal.id)
        steps: list[AgentPlanStep] = []
        if plan is not None:
            steps = list(
                db.scalars(select(AgentPlanStep).where(AgentPlanStep.plan_id == plan.id)).all()
            )

        progress_times: list[datetime] = [
            t for t in (goal.updated_at, goal.last_tick_at) if t is not None
        ]
        if plan is not None and plan.updated_at is not None:
            progress_times.append(plan.updated_at)
        job_ids = {s.job_id for s in steps if s.job_id}
        jobs: dict[str, Job] = {}
        for jid in job_ids:
            job = db.get(Job, jid)
            if job is not None:
                jobs[jid] = job
                for t in (job.started_at, job.finished_at):
                    if t is not None:
                        progress_times.append(t)
        for step in steps:
            for t in (step.updated_at, step.started_at, step.completed_at, step.resume_requested_at):
                if t is not None:
                    progress_times.append(t)
        last_log_at = db.scalar(
            select(func.max(AgentExecutionLog.started_at)).where(
                AgentExecutionLog.goal_id == goal.id
            )
        )
        if last_log_at is not None:
            progress_times.append(last_log_at)

        last_progress = max(progress_times) if progress_times else goal.created_at
        if last_progress is not None and last_progress >= cutoff:
            continue

        reasons: list[dict[str, Any]] = []

        if goal.status == "paused" or goal.lifecycle_state == "paused":
            reasons.append(_reason("paused", detail="目标已暂停，等待用户继续"))

        if goal.locked_until is not None:
            if goal.locked_until < now:
                reasons.append(
                    _reason(
                        "goal_lock_expired",
                        fixable=True,
                        detail=f"Goal 锁已于 {_iso(goal.locked_until)} 过期",
                        locked_until=_iso(goal.locked_until),
                    )
                )
            else:
                reasons.append(
                    _reason(
                        "goal_lock_held",
                        detail=f"Goal 锁仍被持有到 {_iso(goal.locked_until)}",
                        locked_until=_iso(goal.locked_until),
                    )
                )

        saw_pending = False
        saw_waiting_user = False
        for step in steps:
            if step.status == "pending":
                saw_pending = True
            elif step.status == "running":
                base = EXECUTION_LOCK_TIMEOUT_SECONDS
                limit = float((step.timeout_seconds or base) * 2)
                if step.started_at is None:
                    reasons.append(
                        _reason(
                            "step_running_without_start",
                            step=step,
                            detail="步骤处于 running 但缺少 started_at，无法自动回收",
                        )
                    )
                else:
                    elapsed = (now - step.started_at).total_seconds()
                    if elapsed > limit:
                        reasons.append(
                            _reason(
                                "step_running_timeout",
                                fixable=True,
                                step=step,
                                detail=f"running 已 {int(elapsed)}s，超过回收阈值 {int(limit)}s",
                                elapsed_seconds=int(elapsed),
                            )
                        )
            elif step.status == "waiting_job":
                job = jobs.get(step.job_id) if step.job_id else None
                if step.resume_requested_at is not None:
                    reasons.append(
                        _reason(
                            "resume_marked_not_processed",
                            step=step,
                            detail=f"恢复标记已打（reason={step.resume_reason}），但步骤仍停在 waiting_job",
                        )
                    )
                elif job is None:
                    reasons.append(
                        _reason("job_missing", step=step, detail="waiting_job 步骤关联的 Job 不存在")
                    )
                elif _job_terminal(job):
                    reasons.append(
                        _reason(
                            "job_terminal_step_waiting",
                            fixable=True,
                            step=step,
                            detail=f"Job 已终态（{job.status}）但步骤仍等待，缺恢复标记",
                        )
                    )
                else:
                    reasons.append(
                        _reason(
                            "job_not_terminal",
                            step=step,
                            detail=f"关联 Job 仍在 {job.status}，等待执行完成",
                        )
                    )
            elif step.status == "waiting_approval":
                if step.step_type == "review_gate":
                    statuses = _review_target_statuses(db, step)
                    all_approved = bool(statuses) and all(s == "approved" for s in statuses)
                    any_blocked = any(
                        s in ("rejected", "revision_required", "expired") for s in statuses
                    )
                    if all_approved or any_blocked:
                        if step.resume_requested_at is None:
                            reasons.append(
                                _reason(
                                    "review_resolved_step_waiting",
                                    fixable=True,
                                    step=step,
                                    detail=f"审核已处理（{statuses}）但步骤未恢复",
                                    review_statuses=statuses,
                                )
                            )
                        else:
                            reasons.append(
                                _reason(
                                    "resume_marked_not_processed",
                                    step=step,
                                    detail="审核恢复标记已打，但步骤仍停在 waiting_approval",
                                )
                            )
                    else:
                        reasons.append(
                            _reason(
                                "waiting_review_pending",
                                step=step,
                                detail=f"等待人工审核（当前状态 {statuses}）",
                            )
                        )
                elif step.confirmation_id:
                    confirmation = db.get(AgentConfirmation, step.confirmation_id)
                    if confirmation is None:
                        reasons.append(
                            _reason("approval_missing", step=step, detail="审批记录不存在")
                        )
                    elif confirmation.status == "pending":
                        reasons.append(
                            _reason(
                                "waiting_approval_pending",
                                step=step,
                                detail="等待人工审批（正常等待）",
                            )
                        )
                    elif step.resume_requested_at is None:
                        reasons.append(
                            _reason(
                                "approval_resolved_step_waiting",
                                fixable=True,
                                step=step,
                                detail=f"审批已裁决（{confirmation.status}）但步骤未恢复",
                            )
                        )
                    else:
                        reasons.append(
                            _reason(
                                "resume_marked_not_processed",
                                step=step,
                                detail="审批恢复标记已打，但步骤仍停在 waiting_approval",
                            )
                        )
                else:
                    reasons.append(
                        _reason(
                            "waiting_approval_unknown",
                            step=step,
                            detail="waiting_approval 步骤既非 review_gate 也无 confirmation_id",
                        )
                    )
            elif step.status == "waiting_user":
                saw_waiting_user = True
                if step.error_code == "budget_exceeded":
                    reasons.append(
                        _reason(
                            "budget_exceeded",
                            step=step,
                            detail="目标预算超限，等待用户提高上限或结束",
                        )
                    )
                else:
                    reasons.append(
                        _reason(
                            "waiting_user",
                            step=step,
                            detail=f"等待用户处理（{step.error_code or 'waiting_user'}）",
                        )
                    )

        if saw_pending and goal.status == "active" and goal.lifecycle_state == "running":
            reasons.append(
                _reason(
                    "crashed_tick",
                    detail="Goal 处于 active/running 且有 pending 步骤，上次 tick 可能中断（等待 Worker sweep 重试）",
                )
            )

        if goal.lifecycle_state == "waiting_user" and not saw_waiting_user:
            reasons.append(_reason("waiting_user", detail="Goal 等待用户处理"))

        if heartbeat["agent_resume_status"] != "ok" and goal.status == "active":
            reasons.append(
                _reason(
                    "agent_resume_not_running",
                    detail=(
                        "agent-resume 线程心跳"
                        f"{'不存在' if heartbeat['agent_resume_status'] == 'not_running' else '已过期'}"
                        "（检查 Worker 是否运行 / DLAB_AGENT_RESUME_ENABLED）"
                    ),
                )
            )

        if not reasons:
            reasons.append(_reason("unknown_idle", detail="超过阈值无进展，但未匹配已知卡住模式"))

        for item in reasons:
            reason_counts[item["code"]] = reason_counts.get(item["code"], 0) + 1

        stale_goals.append(
            {
                "goal_id": goal.id,
                "project_id": goal.project_id,
                "status": goal.status,
                "lifecycle_state": goal.lifecycle_state,
                "last_tick_at": _iso(goal.last_tick_at),
                "last_progress_at": _iso(last_progress),
                "idle_hours": round((now - last_progress).total_seconds() / 3600.0, 2)
                if last_progress is not None
                else None,
                "locked_until": _iso(goal.locked_until),
                "plan_id": plan.id if plan is not None else None,
                "fixable": any(bool(r.get("fixable")) for r in reasons),
                "reasons": reasons,
            }
        )

    stale_goals.sort(key=lambda g: g.get("last_progress_at") or "")

    warnings: list[str] = []
    if heartbeat["agent_resume_status"] == "not_running":
        warnings.append("未找到 agent-resume 心跳（线程可能未运行或仍是旧版本 Worker）")
    elif heartbeat["agent_resume_status"] == "stale":
        warnings.append(
            "agent-resume 心跳已过期（"
            f"{heartbeat['agent_resume_age_seconds']}s > {heartbeat['stale_after_seconds']}s）"
        )

    return {
        "generated_at": _iso(now),
        "threshold_hours": float(hours),
        "heartbeat": heartbeat,
        "warnings": warnings,
        "summary": {
            "non_terminal_goals": len(goals),
            "stale_goals": len(stale_goals),
            "fixable_goals": sum(1 for g in stale_goals if g["fixable"]),
            "reasons": reason_counts,
        },
        "stale_goals": stale_goals,
    }


def _doctor_log(
    db: Session,
    *,
    goal_id: str | None,
    plan_id: str | None,
    step_id: str | None,
    action: str,
    detail: dict[str, Any],
    job_id: str | None = None,
    confirmation_id: str | None = None,
    now: datetime | None = None,
) -> str:
    payload = {"action": action}
    payload.update({k: v for k, v in detail.items() if v is not None})
    return log_execution(
        db,
        ExecutionRecord(
            goal_id=goal_id,
            plan_id=plan_id,
            step_id=step_id,
            tool_name="agent_doctor",
            input_data=payload,
            output_data={"result": "ok"},
            status="doctor_fix",
            trigger="manual",
            started_at=now or datetime.now(),
            job_id=job_id,
            confirmation_id=confirmation_id,
        ),
    )


def apply_fixes(
    session_factory=None,
    *,
    now: datetime | None = None,
    data_dir: str | None = None,
) -> dict[str, Any]:
    """执行安全修复并逐项写 manual 执行日志；不推进 tick、不改业务数据。"""
    from app.services import agent_resume
    from app.services.execution_manager import GOAL_LOCK_TTL_SECONDS

    if session_factory is None:
        from app.core.database import SessionLocal as session_factory

    now = now or datetime.now()
    sweep_out = agent_resume.sweep(session_factory, recover_crashed=False)

    db = session_factory()
    events: list[dict[str, Any]] = []
    logs_written = 0
    try:
        if not sweep_out.get("error"):
            for key, action in (
                ("marked_job_steps", "mark_job_resume"),
                ("marked_approval_steps", "mark_approval_resume"),
                ("marked_review_steps", "mark_review_resume"),
            ):
                for item in sweep_out.get(key, []):
                    _doctor_log(
                        db,
                        goal_id=item.get("goal_id"),
                        plan_id=item.get("plan_id"),
                        step_id=item.get("step_id"),
                        action=action,
                        detail=item,
                        job_id=item.get("job_id"),
                        confirmation_id=item.get("confirmation_id"),
                        now=now,
                    )
                    logs_written += 1
                    events.append({"action": action, **item})

            for key, action in (("reclaimed", "reclaim_stale_step"), ("failed", "reclaim_failed")):
                for step_id in sweep_out.get(key, []):
                    step = db.get(AgentPlanStep, step_id)
                    if step is None:
                        continue
                    plan = db.get(AgentPlan, step.plan_id)
                    goal_id = plan.goal_id if plan is not None else None
                    detail = {
                        "step_id": step.id,
                        "plan_id": step.plan_id,
                        "goal_id": goal_id,
                        "step_status": step.status,
                        "retry_count": step.retry_count,
                    }
                    _doctor_log(
                        db,
                        goal_id=goal_id,
                        plan_id=step.plan_id,
                        step_id=step.id,
                        action=action,
                        detail=detail,
                        now=now,
                    )
                    logs_written += 1
                    events.append({"action": action, **detail})

        expired = db.execute(
            select(AgentGoal.id, AgentGoal.locked_until).where(
                AgentGoal.locked_until.isnot(None),
                AgentGoal.locked_until < now,
            )
        ).all()
        released: list[dict[str, Any]] = []
        for goal_id, locked_until in expired:
            result = db.execute(
                update(AgentGoal)
                .where(
                    AgentGoal.id == goal_id,
                    AgentGoal.locked_until.isnot(None),
                    AgentGoal.locked_until < now,
                )
                .values(locked_until=None)
            )
            if not result.rowcount:
                continue
            detail = {
                "goal_id": goal_id,
                "locked_until": _iso(locked_until),
                "ttl_seconds": GOAL_LOCK_TTL_SECONDS,
            }
            _doctor_log(
                db,
                goal_id=goal_id,
                plan_id=None,
                step_id=None,
                action="release_expired_lock",
                detail=detail,
                now=now,
            )
            logs_written += 1
            released.append(detail)
            events.append({"action": "release_expired_lock", **detail})

        db.commit()
        return {
            "sweep": sweep_out,
            "lock_released": released,
            "events": events,
            "logs_written": logs_written,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_doctor(
    session_factory=None,
    *,
    fix: bool = False,
    hours: float = DEFAULT_STALE_HOURS,
    now: datetime | None = None,
    data_dir: str | None = None,
) -> dict[str, Any]:
    if session_factory is None:
        from app.core.database import SessionLocal as session_factory

    db = session_factory()
    try:
        report = diagnose(db, hours=hours, now=now, data_dir=data_dir)
    finally:
        db.close()

    report["mode"] = "fix" if fix else "read_only"
    if fix:
        report["fixes"] = apply_fixes(session_factory, now=now or datetime.now(), data_dir=data_dir)
    return report


def format_report(report: dict[str, Any]) -> str:
    """人类可读的体检报告（CLI 默认输出）。"""
    hb = report.get("heartbeat") or {}
    lines = [
        f"Agent Doctor（{'安全修复' if report.get('mode') == 'fix' else '只读'}）",
        f"检查时间：{report.get('generated_at')}",
        f"无进展阈值：{report.get('threshold_hours')} 小时",
        (
            "心跳：agent_resume="
            f"{hb.get('agent_resume_status')}"
            f"（last={hb.get('agent_resume_last_beat')}, age={hb.get('agent_resume_age_seconds')}s）"
        ),
    ]
    summary = report.get("summary") or {}
    lines.append(
        f"非终态 Goal：{summary.get('non_terminal_goals', 0)}，"
        f"超过阈值：{summary.get('stale_goals', 0)}，"
        f"可自动修复：{summary.get('fixable_goals', 0)}"
    )
    for warning in report.get("warnings") or []:
        lines.append(f"警告：{warning}")

    stale = report.get("stale_goals") or []
    if not stale:
        lines.append("没有超过阈值的非终态 Goal。")
    for idx, goal in enumerate(stale, 1):
        lines.append("")
        lines.append(
            f"[{idx}] Goal {goal['goal_id']}  project={goal['project_id']}  "
            f"status={goal['status']}  lifecycle={goal['lifecycle_state']}"
        )
        lines.append(
            f"    最后进展={goal['last_progress_at']}  空闲={goal['idle_hours']}h  "
            f"最后 tick={goal['last_tick_at']}  plan={goal['plan_id']}"
        )
        for reason in goal.get("reasons") or []:
            flag = "可修复" if reason.get("fixable") else "需人工"
            step = f" step={reason['step_id']}" if reason.get("step_id") else ""
            job = f" job={reason['job_id']}" if reason.get("job_id") else ""
            conf = f" confirmation={reason['confirmation_id']}" if reason.get("confirmation_id") else ""
            lines.append(
                f"    - [{flag}] {reason['code']}{step}{job}{conf}：{reason.get('detail')}"
            )

    fixes = report.get("fixes")
    if fixes is not None:
        lines.append("")
        lines.append(
            f"已执行修复：events={len(fixes.get('events') or [])}，"
            f"manual 执行日志={fixes.get('logs_written', 0)}"
        )
        for event in fixes.get("events") or []:
            lines.append(
                f"    - {event.get('action')} goal={event.get('goal_id')} step={event.get('step_id')}"
            )
        if (fixes.get("sweep") or {}).get("error"):
            lines.append("    - 兜底扫描失败，详见 Worker 日志")
        if not fixes.get("events"):
            lines.append("    - 没有需要安全修复的项")
    return "\n".join(lines)


def report_json(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2, default=str)
