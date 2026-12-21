"""RS5：超预算慢步骤的异步 Job 声明与取消。

约定：
- 本模块位于 ``services/chat/**``，只做 flush，不提交事务（AST 门禁）；
  业务事务统一由 ``ChatTurn.commit`` 或调用方负责；
- 四类 chat job 的执行体放在 ``app/worker/chat_async_executor.py``（可在
  独立 Session 内提交）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models.agent import AgentSession
from app.models.ids import job_id as new_job_id
from app.models.production import Job

ASYNC_JOB_TYPES: tuple[str, ...] = (
    "chat.video_script",
    "chat.video_script_revise",
    "chat.runtime_tick",
    "chat.music_lyrics",
)
VIDEO_SCRIPT_JOB_TYPES: tuple[str, ...] = (
    "chat.video_script",
    "chat.video_script_revise",
)


def ensure_async_job(db: Session, spec: Any, unified_task: Any = None) -> Job:
    """按 AsyncSpec 幂等创建 Job（并挂统一任务卡/阶段），只 flush 不提交。"""
    from app.models.task import TaskStage
    from app.services import task_orchestrator as orch

    session_id = getattr(spec, "session_id", None)
    session = db.get(AgentSession, session_id) if session_id else None
    if session is None:
        raise ValueError("async job requires an existing session_id")

    ref_id = getattr(spec, "ref_id", None)
    if ref_id:
        existing = db.get(Job, ref_id)
        if existing is not None:
            return existing

    project_id = getattr(spec, "project_id", None) or session.project_id
    if not project_id:
        from app.api.v1.agent import _ensure_quick_project

        project_id = _ensure_quick_project(db).id

    job_type = getattr(spec, "job_type", "") or getattr(spec, "kind", "")
    task_def = dict(getattr(spec, "task_def", None) or {})
    reply_to = getattr(spec, "reply_to", None)

    task = unified_task if getattr(spec, "link_task", False) else None
    if task is None and task_def:
        task = orch.create_task(
            db,
            session_id=session_id,
            task_type=task_def.get("task_type") or job_type,
            title=task_def.get("title") or "异步任务",
            project_id=project_id,
            message_id=reply_to,
            flush=True,
        )
    if task is not None:
        orch.start_task(db, task)

    job = Job(
        id=ref_id or new_job_id(),
        project_id=project_id,
        job_type=job_type,
        status="queued",
        params={
            "session_id": session_id,
            "reply_to": reply_to,
            "task_id": task.id if task is not None else None,
            "project_id": project_id,
            **dict(getattr(spec, "job_params", None) or {}),
        },
        input_snapshot=dict(getattr(spec, "job_params", None) or {}),
        created_at=datetime.now(),
    )
    db.add(job)
    db.flush()

    if task is not None:
        stage_key = task_def.get("stage_key") or job_type
        stage_name = task_def.get("stage_name") or "异步任务"
        existing_stage = (
            db.query(TaskStage).filter(TaskStage.job_id == job.id).first()
        )
        stage = existing_stage or orch.add_stage(
            db, task, stage_key=stage_key, stage_name=stage_name, job_id=job.id
        )
        if getattr(stage, "status", "pending") == "pending":
            orch.start_stage(db, task, stage)
        orch.set_task_step(
            db,
            task,
            step="running",
            message=task_def.get("message") or "任务执行中",
        )
        payload = getattr(spec, "payload", None)
        if isinstance(payload, dict):
            payload["task_card"] = orch.task_payload(db, task)
            payload.setdefault("task_id", task.id)
            payload.setdefault("task_status", task.status)
    return job


def active_session_jobs(
    db: Session, session_id: str, *, kinds: tuple[str, ...] | None = None
) -> list[Job]:
    """会话内仍在排队/执行的 chat 异步 Job。"""
    types = tuple(kinds) if kinds else ASYNC_JOB_TYPES
    rows = (
        db.query(Job)
        .filter(Job.job_type.in_(types), Job.status.in_(("queued", "running")))
        .order_by(Job.created_at.asc())
        .all()
    )
    out: list[Job] = []
    for job in rows:
        params = job.params or {}
        if params.get("session_id") == session_id:
            out.append(job)
    return out


def restore_video_workflow_after_abort(
    db: Session, session: AgentSession | None, job: Job, *, cancel: bool = False
) -> None:
    """取消/重启对账后把 ``script_generating`` 阶段还原。

    - 取消：回到 idle（保留项目/风格等字段），用户可重新发起；
    - 重启对账：有草稿则回到 script_draft，否则回到 idle。
    """
    from app.services import video_workflow as vw

    if session is None or job.job_type not in VIDEO_SCRIPT_JOB_TYPES:
        return
    state = vw.get_workflow_state(session)
    if (state.get("stage") or "") != vw.STAGE_SCRIPT_GENERATING:
        return
    new_state = dict(state)
    if not cancel and new_state.get("script_draft"):
        new_state["stage"] = vw.STAGE_SCRIPT_DRAFT
    else:
        new_state["stage"] = vw.STAGE_IDLE
    vw.set_workflow_state(db, session, new_state, commit=False)


def cancel_session_jobs(
    db: Session,
    session: "AgentSession | str",
    *,
    kinds: tuple[str, ...] | None = None,
    reason: str = "用户取消",
) -> int:
    """取消会话内排队/执行中的 chat 异步 Job（RS1 通用取消联动）。

    只改状态不提交；关联统一任务同步取消，视频生成中阶段还原到 idle。
    """
    from app.services import job_cancel, task_orchestrator as orch
    from app.models.task import Task

    if isinstance(session, str):
        session_id = session
        session_obj = db.get(AgentSession, session_id)
    else:
        session_obj = session
        session_id = session.id

    jobs = active_session_jobs(db, session_id, kinds=kinds)
    if not jobs:
        return 0
    for job in jobs:
        job.status = "cancelled"
        job.finished_at = datetime.now()
        job.error_code = "cancelled"
        job.error_msg = reason
        # best-effort：通知执行线程尽快放弃（正在跑的慢步骤结束后会重读 Job.status）
        try:
            job_cancel.request(job.id)
        except Exception:  # noqa: BLE001
            pass
        params = job.params or {}
        task_id = params.get("task_id")
        if task_id:
            task = db.get(Task, task_id)
            if task is not None and task.status not in ("completed", "failed", "cancelled"):
                orch.cancel_task(db, task, reason=reason)
        if job.job_type in VIDEO_SCRIPT_JOB_TYPES:
            restore_video_workflow_after_abort(db, session_obj, job, cancel=True)
    db.flush()
    return len(jobs)


__all__ = [
    "ASYNC_JOB_TYPES",
    "VIDEO_SCRIPT_JOB_TYPES",
    "active_session_jobs",
    "cancel_session_jobs",
    "ensure_async_job",
    "restore_video_workflow_after_abort",
]
