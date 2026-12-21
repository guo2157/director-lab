"""RS5：对话慢步骤异步执行器（worker 侧）。

只由 ``worker/scheduler.py::_execute_job`` 按 job_type 调用：
- ``chat.video_script`` / ``chat.video_script_revise``：生成/修改剧本并写回确认卡；
- ``chat.music_lyrics``：写歌词（复用既有 ``music_handler._run_lyrics_job``）；
- ``chat.runtime_tick``：推进当前目标（复用既有 runtime 入口与互斥锁）。

状态纪律：
- 每个作业开始时 ``queued → running``；
- 写回前必须重新加载 Job / Task / 会话状态，Job 已取消或任务已终态时放弃，
  保证取消后不再产出确认卡或消息；
- 失败统一写说明消息（带 ``reply_to``）并流转任务/阶段。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from sqlalchemy.orm import Session

from app.models import AgentSession, Job, Task, TaskStage
from app.services import task_orchestrator as orch
from app.services.chat.messages import append_session_message

logger = logging.getLogger("director-lab.chat_async_executor")

_TERMINAL_TASK_STATUSES = ("completed", "failed", "cancelled")


def _session() -> Session:
    """动态取 SessionLocal（便于测试 monkeypatch ``app.core.database``）。"""
    from app.core import database as _database

    return _database.SessionLocal()


def _now() -> datetime:
    return datetime.now()


def execute_chat_job(job_id: str, job_type: str | None = None) -> dict:
    """对话异步 job 的统一入口（Worker 按 job_type 分支调用）。"""
    db = _session()
    try:
        job = db.get(Job, job_id)
        if job is None:
            return {"ok": False, "reason": "job_not_found"}
        jt = job_type or job.job_type
        if job.status != "queued":
            return {"ok": False, "reason": "not_queued", "status": job.status}
        job.status = "running"
        job.started_at = job.started_at or _now()
        job.attempts = int(job.attempts or 0) + 1
        db.commit()
        params = dict(job.params or {})
    finally:
        db.close()
    try:
        if jt in ("chat.video_script", "chat.video_script_revise"):
            return _run_video_script(job_id, jt, params)
        if jt == "chat.music_lyrics":
            return _run_music_lyrics(job_id, params)
        if jt == "chat.runtime_tick":
            return _run_runtime_tick(job_id, params)
        _fail_job_without_task(
            job_id,
            "unsupported_chat_job",
            f"unsupported job_type: {jt}",
        )
        return {"ok": False, "reason": "unsupported_job_type"}
    except Exception as exc:  # noqa: BLE001
        logger.exception("chat async job %s failed", job_id)
        _fail_job_without_task(job_id, "chat_async_error", str(exc))
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


def _load_running(db: Session, job_id: str) -> Job | None:
    db.expire_all()
    job = db.get(Job, job_id)
    if job is None or job.status != "running":
        return None
    return job


def _find_stage(db: Session, task: Task, job_id: str) -> TaskStage | None:
    stage = (
        db.query(TaskStage)
        .filter(TaskStage.task_id == task.id, TaskStage.job_id == job_id)
        .order_by(TaskStage.stage_index)
        .first()
    )
    if stage is not None:
        return stage
    return (
        db.query(TaskStage)
        .filter(TaskStage.task_id == task.id, TaskStage.ref_id.is_(None))
        .order_by(TaskStage.stage_index)
        .first()
    )


def _fail_job_without_task(job_id: str, error_code: str, error_msg: str) -> None:
    """兜底失败：把仍为 running 的 Job 置 failed，并尽量收敛任务/写说明消息。"""
    db = _session()
    try:
        job = _load_running(db, job_id)
        if job is None:
            return
        params = dict(job.params or {})
        session_id = params.get("session_id")
        session = db.get(AgentSession, session_id) if session_id else None
        task_id = params.get("task_id")
        task = db.get(Task, task_id) if task_id else None
        task_active = task is not None and task.status not in _TERMINAL_TASK_STATUSES
        if task_active:
            stage_row = _find_stage(db, task, job.id)
            if stage_row is not None and stage_row.status in ("pending", "running"):
                orch.finish_stage(
                    db, task, stage_row, "failed", result={"error": error_msg[:500]}
                )
            orch.fail_task(db, task, error_code=error_code, error_msg=error_msg[:1000])
        if session_id and task_active and session is not None and session.status != "archived":
            payload = _message_payload(
                job,
                params,
                {
                    "route_action": "async_failed",
                    "workflow": "async_failed",
                    "error_code": error_code,
                    "error_msg": error_msg[:500],
                    "task_id": task.id,
                    "task_status": "failed",
                },
            )
            append_session_message(
                db,
                session_id,
                role="assistant",
                content="任务执行失败，请稍后重试。",
                payload=payload,
                session=session,
                emit_event=True,
            )
        job.status = "failed"
        job.error_code = error_code
        job.error_msg = error_msg[:4000]
        job.finished_at = _now()
        db.commit()
    finally:
        db.close()


def _message_payload(
    job: Job,
    params: dict,
    payload: dict,
) -> dict:
    out = dict(payload)
    out.setdefault("job_id", job.id)
    out.setdefault("async_job_type", job.job_type or "")
    reply_to = params.get("reply_to")
    if reply_to:
        out["reply_to"] = reply_to
    return out


# ---------------------------------------------------------------------------
# chat.video_script / chat.video_script_revise
# ---------------------------------------------------------------------------


def _video_failed(
    job_id: str,
    params: dict,
    *,
    error_code: str,
    error_msg: str,
    user_message: str,
) -> None:
    from app.services import video_workflow as vw
    from app.services.chat.async_steps import restore_video_workflow_after_abort

    db = _session()
    try:
        job = _load_running(db, job_id)
        if job is None:
            return
        session_id = params.get("session_id")
        session = db.get(AgentSession, session_id) if session_id else None
        task_id = params.get("task_id")
        task = db.get(Task, task_id) if task_id else None
        task_active = task is not None and task.status not in _TERMINAL_TASK_STATUSES
        if session is not None:
            state = vw.get_workflow_state(session)
            if (state.get("stage") or "") == vw.STAGE_SCRIPT_GENERATING:
                restore_video_workflow_after_abort(db, session, job, cancel=False)
        if session_id and task_active:
            payload = _message_payload(
                job,
                params,
                {
                    "route_action": "video_workflow",
                    "workflow": "script_generating_failed",
                    "error_code": error_code,
                    "error_msg": error_msg,
                },
            )
            append_session_message(
                db,
                session_id,
                role="assistant",
                content=user_message,
                payload=payload,
                emit_event=True,
            )
        if task is not None and task_active:
            stage_row = _find_stage(db, task, job.id)
            if stage_row is not None:
                orch.finish_stage(
                    db, task, stage_row, "failed", result={"error": error_msg}
                )
            orch.fail_task(db, task, error_code=error_code, error_msg=error_msg)
        job.status = "failed"
        job.error_code = error_code
        job.error_msg = error_msg[:4000]
        job.finished_at = _now()
        db.commit()
    finally:
        db.close()


def _run_video_script(job_id: str, job_type: str, params: dict) -> dict:
    from app.api.v1 import agent as A
    from app.core.config import get_settings
    from app.services import review_confirmation as rc
    from app.services import video_workflow as vw

    project_name = str(params.get("project_name") or "")
    style = params.get("style")
    orientation = params.get("orientation")
    timeout = float(getattr(get_settings(), "llm_timeout_seconds", 600) or 600)
    urls: list = []
    if job_type == "chat.video_script":
        try:
            materials, urls = vw.search_web_materials(
                project_name, deadline=time.monotonic() + timeout
            )
        except Exception as exc:  # noqa: BLE001
            _video_failed(
                job_id,
                params,
                error_code="search_failed",
                error_msg=str(exc),
                user_message=f"搜索『{project_name}』网页资料失败：{exc}。您可以改为自己提供剧本，或稍后再让我搜索。",
            )
            return {"ok": False, "error": str(exc)}
        if not materials:
            _video_failed(
                job_id,
                params,
                error_code="search_failed",
                error_msg="web search returned no materials",
                user_message=(
                    f"搜索『{project_name}』网页资料失败（网络不可达或无有效资料）。"
                    "您可以改为自己提供剧本，或稍后再让我搜索。"
                ),
            )
            return {"ok": False, "reason": "search_failed"}
        try:
            draft = vw.generate_script_from_materials(
                project_name,
                materials,
                style=style,
                orientation=orientation,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            _video_failed(
                job_id,
                params,
                error_code="script_generation_failed",
                error_msg=str(exc),
                user_message=f"剧本生成失败：{exc}。您可以重试或改为自己提供剧本。",
            )
            return {"ok": False, "error": str(exc)}
    else:
        feedback = str(params.get("feedback") or "")
        base_draft = str(params.get("base_draft") or "")
        if not base_draft and params.get("session_id"):
            _db = _session()
            try:
                _s = _db.get(AgentSession, params["session_id"])
                if _s is not None:
                    base_draft = str(vw.get_workflow_state(_s).get("script_draft") or "")
            finally:
                _db.close()
        try:
            draft = vw.revise_script(
                project_name,
                base_draft,
                feedback,
                style=style,
                orientation=orientation,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            _video_failed(
                job_id,
                params,
                error_code="script_revise_failed",
                error_msg=str(exc),
                user_message=f"剧本修改失败：{exc}。请重试或直接说明修改方向。",
            )
            return {"ok": False, "error": str(exc)}

    db = _session()
    try:
        job = _load_running(db, job_id)
        if job is None:
            return {"ok": False, "reason": "job_not_running"}
        session_id = params.get("session_id")
        s = db.get(AgentSession, session_id) if session_id else None
        if s is None:
            job.status = "failed"
            job.error_code = "session_missing"
            job.error_msg = "会话不存在"
            job.finished_at = _now()
            db.commit()
            return {"ok": False, "reason": "session_missing"}
        task_id = params.get("task_id")
        task = db.get(Task, task_id) if task_id else None
        if task is not None and task.status in _TERMINAL_TASK_STATUSES:
            job.status = "cancelled" if task.status == "cancelled" else "failed"
            job.error_code = "task_inactive"
            job.error_msg = f"task {task.status}"
            job.finished_at = _now()
            db.commit()
            return {"ok": False, "reason": "task_inactive"}
        state = vw.get_workflow_state(s)
        if (state.get("stage") or "") != vw.STAGE_SCRIPT_GENERATING:
            job.status = "failed"
            job.error_code = "workflow_stage_changed"
            job.error_msg = f"stage changed to {state.get('stage')}"
            job.finished_at = _now()
            db.commit()
            return {"ok": False, "reason": "stage_changed"}

        if job_type == "chat.video_script":
            state["stage"] = vw.STAGE_SCRIPT_DRAFT
            state["script_draft"] = draft
            state["sources"] = urls
            vw.set_workflow_state(db, s, state, commit=False)
            card = A._open_script_review(db, s, state)
            message = (
                f"我已根据网页资料（{len(urls)} 个来源）生成剧本草稿：\n\n{draft}\n\n"
                "请您确认这份剧本是否可以？回复『可以』我将保存剧本；"
                "如需修改，请直接提出改进建议，我会按建议修改后再次请您确认。"
            )
            workflow = "script_draft"
            payload_extra = {"sources": urls}
        else:
            state["script_draft"] = draft
            state["revision_count"] = int(state.get("revision_count") or 0) + 1
            vw.set_workflow_state(db, s, state, commit=False)
            last = rc.latest_review(db, s.id)
            pid = state.get("project_id") or s.project_id
            latest_sv = rc.latest_script_version(db, pid)
            base_version = max(
                int(getattr(last, "target_version", 0) or 0),
                latest_sv.version if latest_sv is not None else 0,
            )
            next_version = base_version + 1 if base_version else None
            next_round = int(getattr(last, "round", 0) or 0) + 1
            card = A._open_script_review(
                db, s, state, target_version=next_version, round_no=next_round
            )
            message = (
                f"已按您的建议修改剧本（第 {state['revision_count']} 次修改）：\n\n{draft}\n\n"
                "请再次确认这份剧本是否可以？回复『可以』我将保存剧本；仍需修改请继续提出建议。"
            )
            workflow = "script_revised"
            payload_extra = {}

        payload = _message_payload(
            job,
            params,
            {
                "route_action": "video_workflow",
                "workflow": workflow,
                "confirmation": card,
                **payload_extra,
            },
        )
        if task is not None:
            payload["task_id"] = task.id
            payload["task_status"] = "completed"
        append_session_message(
            db,
            session_id,
            role="assistant",
            content=message,
            payload=payload,
            session=s,
            emit_event=True,
        )
        if task is not None:
            stage_row = _find_stage(db, task, job.id)
            if stage_row is not None:
                orch.finish_stage(
                    db, task, stage_row, "succeeded", result={"workflow": workflow}
                )
            orch.complete_task(
                db,
                task,
                summary="剧本草稿已生成并提交确认"
                if workflow == "script_draft"
                else "剧本已修改并提交确认",
            )
        job.status = "succeeded"
        job.result = {
            "workflow": workflow,
            "confirmation_id": card.get("id") if isinstance(card, dict) else None,
        }
        job.finished_at = _now()
        db.commit()
        return {"ok": True, "job_id": job.id, "workflow": workflow}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# chat.music_lyrics
# ---------------------------------------------------------------------------


def _run_music_lyrics(job_id: str, params: dict) -> dict:
    from app.services.chat import music_handler

    task_id = params.get("task_id")
    session_id = params.get("session_id")
    reply_to = params.get("reply_to")
    brief = {
        k: v
        for k, v in params.items()
        if k not in ("session_id", "reply_to", "task_id", "project_id")
    }
    db = _session()
    try:
        job = _load_running(db, job_id)
        if job is None:
            return {"ok": False, "reason": "job_not_running"}
        task = db.get(Task, task_id) if task_id else None
        if task is None or task.status in _TERMINAL_TASK_STATUSES:
            job.status = (
                "cancelled" if task is not None and task.status == "cancelled" else "failed"
            )
            job.error_code = "task_inactive"
            job.error_msg = "任务已结束" if task is not None else "任务不存在"
            job.finished_at = _now()
            db.commit()
            return {"ok": False, "reason": "task_inactive"}
    finally:
        db.close()

    music_handler._run_lyrics_job(
        task_id, session_id, brief, reply_to=reply_to, job_id=job_id
    )

    db = _session()
    try:
        db.expire_all()
        job = db.get(Job, job_id)
        if job is None:
            return {"ok": False, "reason": "job_not_found"}
        task = db.get(Task, task_id) if task_id else None
        if job.status != "running":
            if job.status == "cancelled" and task is not None and task.status not in _TERMINAL_TASK_STATUSES:
                orch.cancel_task(db, task, reason=job.error_msg or "用户取消")
                db.commit()
            return {"ok": False, "reason": "job_not_running", "status": job.status}
        if task is None:
            job.status = "failed"
            job.error_code = "task_missing"
            job.error_msg = "任务不存在"
        elif task.status == "completed":
            job.status = "succeeded"
            job.result = {"task_id": task.id}
        elif task.status == "failed":
            job.status = "failed"
            job.error_code = "music_lyrics_failed"
            job.error_msg = str(task.error_msg or "").strip() or "歌词生成失败"
        elif task.status == "cancelled":
            job.status = "cancelled"
            job.error_code = "cancelled"
            job.error_msg = "用户取消"
        else:
            stage_row = _find_stage(db, task, job.id)
            if stage_row is not None:
                orch.finish_stage(
                    db, task, stage_row, "failed", result={"error": "lyrics job crashed"}
                )
            orch.fail_task(db, task, error_code="music_lyrics_failed", error_msg="写歌词失败")
            job.status = "failed"
            job.error_code = "music_lyrics_failed"
            job.error_msg = "写歌词失败"
        job.finished_at = _now()
        db.commit()
        return {"ok": job.status == "succeeded", "status": job.status}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# chat.runtime_tick
# ---------------------------------------------------------------------------


def _run_runtime_tick(job_id: str, params: dict) -> dict:
    from app.api.v1 import agent as A
    from app.core.config import get_settings
    from app.services import agent_runtime
    from app.services.goal_spec import GoalSpec

    db = _session()
    try:
        job = _load_running(db, job_id)
        if job is None:
            return {"ok": False, "reason": "job_not_running"}
        session_id = params.get("session_id")
        mode = params.get("mode") or "new"
        goal_id = params.get("goal_id")
        task_id = params.get("task_id")
        task = db.get(Task, task_id) if task_id else None
        if task is not None and task.status in _TERMINAL_TASK_STATUSES:
            job.status = "cancelled" if task.status == "cancelled" else "failed"
            job.error_code = "task_inactive"
            job.error_msg = f"task {task.status}"
            job.finished_at = _now()
            db.commit()
            return {"ok": False, "reason": "task_inactive"}

        if mode in ("continue", "resume", "budget"):
            goal_result = (
                A._chat_runtime_tick(db, goal_id, trigger="chat") if goal_id else None
            )
        else:
            raw_spec = params.get("spec")
            spec = GoalSpec.model_validate(raw_spec) if raw_spec else None
            settings = get_settings()
            timeout_s = float(getattr(settings, "agent_tick_timeout_seconds", 60) or 60)
            max_steps = int(getattr(settings, "agent_max_steps_per_tick", 10) or 10)
            deadline = time.monotonic() + timeout_s

            def _runner():
                return agent_runtime.run_agent_loop(
                    db,
                    session_id=session_id,
                    description=str(params.get("description") or ""),
                    project_id=params.get("project_id"),
                    goal_type=params.get("goal_type") or "user_request",
                    constraints=params.get("constraints"),
                    success_criteria=params.get("success_criteria"),
                    spec=spec,
                    agent_task_id=params.get("agent_task_id"),
                    task_id=task_id,
                    max_steps=max_steps,
                    deadline=deadline,
                )

            goal_result = A._chat_runtime_loop_start(
                db,
                session_id,
                _runner,
                lambda d, g: A._chat_runtime_tick(d, g, trigger="chat"),
            )

        db.expire_all()
        job = db.get(Job, job_id)
        if job is None:
            return {"ok": False, "reason": "job_not_found"}
        if job.status != "running":
            return {"ok": False, "reason": "job_not_running", "status": job.status}
        reply_to = params.get("reply_to")
        task = db.get(Task, task_id) if task_id else None
        if goal_result is None:
            if task is not None and task.status not in _TERMINAL_TASK_STATUSES:
                stage_row = _find_stage(db, task, job.id)
                if stage_row is not None:
                    orch.finish_stage(
                        db, task, stage_row, "succeeded", result={"skipped": True}
                    )
                orch.complete_task(db, task, summary="目标正在推进中，本次跳过")
            job.status = "succeeded"
            job.result = {"skipped": True, "goal_id": goal_id}
            job.finished_at = _now()
            db.commit()
            return {"ok": True, "skipped": True}

        tick_dict = goal_result.to_dict() if hasattr(goal_result, "to_dict") else {}
        lifecycle = (
            getattr(goal_result, "lifecycle_state", None)
            or tick_dict.get("lifecycle_state")
            or "running"
        )
        result_goal_id = getattr(goal_result, "goal_id", None) or goal_id
        result_plan_id = getattr(goal_result, "plan_id", None) or tick_dict.get(
            "plan_id"
        )
        # 与同步入口一致：用确定性模板生成回复，等待审核时生成审核目标快照
        from app.services import agent_reply, chat_review
        from app.services.goal_manager import get_goal_by_id
        from app.services.planner import get_plan_steps

        plan_steps = get_plan_steps(db, result_plan_id) if result_plan_id else []
        goal_obj = get_goal_by_id(db, result_goal_id) if result_goal_id else None
        message = agent_reply.render_tick_reply(
            goal_result, goal=goal_obj, plan_steps=plan_steps
        ) or getattr(goal_result, "message", None) or "已推进当前目标。"
        review_payload = None
        if lifecycle == "waiting_approval" and result_goal_id:
            _review_step = chat_review.waiting_review_step(db, result_goal_id)
            if _review_step is not None:
                review_payload = chat_review.build_review_payload(db, _review_step)
                message = chat_review.render_review_reply(review_payload) or message
        payload = _message_payload(
            job,
            params,
            {
                "route_action": "agent_runtime",
                "goal_id": result_goal_id,
                "plan_id": result_plan_id,
                "lifecycle_state": lifecycle,
                "tick": tick_dict,
                "review": review_payload,
                "approval": None,
                "workflow": "runtime_tick",
            },
        )
        if task is not None:
            payload["task_id"] = task.id
            payload["task_status"] = task.status
        append_session_message(
            db,
            session_id,
            role="assistant",
            content=message,
            payload=payload,
            emit_event=True,
        )
        if task is not None and task.status not in _TERMINAL_TASK_STATUSES:
            stage_row = _find_stage(db, task, job.id)
            if lifecycle in ("completed", "succeeded"):
                if stage_row is not None:
                    orch.finish_stage(
                        db,
                        task,
                        stage_row,
                        "succeeded",
                        result={"goal_id": result_goal_id, "lifecycle_state": lifecycle},
                    )
                orch.complete_task(db, task, summary=message[:500] or "目标已推进")
            elif lifecycle == "failed":
                if stage_row is not None:
                    orch.finish_stage(
                        db,
                        task,
                        stage_row,
                        "failed",
                        result={"goal_id": result_goal_id, "lifecycle_state": lifecycle},
                    )
                orch.fail_task(
                    db,
                    task,
                    error_code="runtime_tick_failed",
                    error_msg=message[:500] or "目标推进失败",
                )
            else:
                orch.set_task_step(
                    db,
                    task,
                    step=str(lifecycle),
                    message=message[:200] or "目标推进中",
                )
        job.status = "succeeded"
        job.result = {
            "goal_id": result_goal_id,
            "plan_id": result_plan_id,
            "lifecycle_state": lifecycle,
        }
        job.finished_at = _now()
        db.commit()
        return {
            "ok": True,
            "goal_id": result_goal_id,
            "plan_id": result_plan_id,
            "lifecycle_state": lifecycle,
        }
    finally:
        db.close()
