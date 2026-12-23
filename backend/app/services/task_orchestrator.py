"""Task Orchestrator：统一任务编排层（对话式任务执行改造 Phase 2）。

设计约束（Phase 1 审计结论 + 十阶段方案）：
- Task 是编排层实体，Job 保持底层执行单元不变，不推倒重写执行层
- 所有状态由确定性代码写入；LLM 不得编造状态，事件流是唯一事实来源
- task_event 复用 job_event outbox 语义：全局递增 seq，断线重连以 seq 严格大于判定
- 进度事件不刷屏聊天记录：前端任务卡片按 task_id 动态更新，事件只进 outbox
- 幂等：同一 agent_task_id 只建一个 Task（重复创建返回已有 Task）
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.ids import task_id, task_result_id, task_stage_id
from app.models.production import Job
from app.models.task import Task, TaskEvent, TaskResult, TaskStage

def _utcnow() -> datetime:
    """UTC 无时区时间：与 created_at/updated_at 的数据库 func.now()（UTC）保持同一口径。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_utc(value: datetime | None) -> str | None:
    """UTC naive 时间序列化为带 Z 的 ISO 串，前端据此按 UTC 解析，避免时区偏移。"""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat() + "Z"


# Task 状态机（终态不可再变更）
_TASK_TRANSITIONS = {
    # queued：已受理待执行（异步任务提交后的初始态）；pending 为历史取值，等价处理
    "queued": {"running", "completed", "failed", "cancelled"},
    "pending": {"running", "completed", "failed", "cancelled"},
    "running": {"completed", "failed", "cancelled"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
}

# TaskStage 状态机
_STAGE_TRANSITIONS = {
    "pending": {"running", "succeeded", "failed", "skipped", "cancelled"},
    "running": {"succeeded", "failed", "cancelled"},
    "succeeded": set(),
    "failed": {"running"},  # failed 可重试回 running
    "skipped": set(),
    "cancelled": set(),
}

# DAG 调度器：最大并发阶段数（Phase 2）
MAX_CONCURRENT_STAGES = 8


# ── DAG 调度器（Phase 2） ────────────────────────────────────────


def schedule_ready_stages(db: Session, task: Task) -> int:
    """扫描任务内所有 pending 阶段，自动启动依赖已满足的阶段。

    - 依赖门禁：前置阶段（depends_on）均 succeeded 后启动
    - 并发控制：同时 running 数 ≤ MAX_CONCURRENT_STAGES；
      超限时优先无依赖阶段先发
    - 返回本次启动的阶段数
    """
    if task.status not in ("pending", "running"):
        return 0
    all_stages = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
    if not all_stages:
        return 0
    by_key = {s.stage_key: s for s in all_stages}
    running_count = sum(1 for s in all_stages if s.status == "running")
    remaining = max(0, MAX_CONCURRENT_STAGES - running_count)
    if remaining <= 0:
        return 0
    # 候选队列：pending + 依赖已满足，优先无依赖阶段
    candidates: list[TaskStage] = []
    for s in all_stages:
        if s.status != "pending":
            continue
        deps_ok = True
        for dep_key in (s.depends_on or []):
            dep = by_key.get(dep_key)
            if dep is None or dep.status != "succeeded":
                deps_ok = False
                break
        if deps_ok:
            candidates.append(s)
    # 无依赖的优先（排序稳定：低 index 先发）
    candidates.sort(key=lambda s: (0 if not s.depends_on else 1, s.stage_index))
    started = 0
    for s in candidates:
        if started >= remaining:
            break
        if start_stage(db, task, s):
            started += 1
    return started


def _skip_dependent_stages(db: Session, task: Task, failed_stage: TaskStage) -> None:
    """阶段失败时级联跳过依赖它的阶段：标记为 skipped 并记录阻塞原因。"""
    all_stages = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
    for s in all_stages:
        if s.status not in ("pending", "running"):
            continue
        if not s.depends_on:
            continue
        if failed_stage.stage_key not in s.depends_on:
            continue
        s.status = "skipped"
        s.result = {
            "blocked_by": failed_stage.stage_key,
            "reason": f"前置阶段 {failed_stage.stage_name} 执行失败",
        }
        write_event(
            db,
            task,
            "task.stage_skipped",
            {
                "stage_id": s.id,
                "stage_key": s.stage_key,
                "blocked_by": failed_stage.stage_key,
            },
        )


def write_event(
    db: Session,
    task: Task,
    event_type: str,
    payload: dict | None = None,
    *,
    flush: bool = True,
) -> None:
    """写任务事件（outbox）：任务状态的唯一事实来源。

    flush=False 仅用于 ChatTurn 声明任务时延迟写库（避免在 side_tx 前持有写锁）。
    """
    db.add(
        TaskEvent(
            task_id=task.id,
            event_type=event_type,
            payload=payload,
            created_at=datetime.now(),
        )
    )
    if flush:
        db.flush()


def create_task(
    db: Session,
    *,
    session_id: str | None,
    task_type: str,
    title: str,
    agent_task_id: str | None = None,
    project_id: str | None = None,
    message_id: str | None = None,
    series_id: str | None = None,
    episode_id: str | None = None,
    task_id_value: str | None = None,
    flush: bool = True,
) -> Task:
    """创建统一任务（幂等：同一 agent_task_id 已有 Task 时直接返回）。

    创建即写 task.created 事件；任务进入 running 由 start_task 显式触发。
    series_id / episode_id 用于系列单集分析任务的归属与恢复查询。
    task_id_value：调用方预分配任务 ID（ChatTurn seq 冲突重放时复用同一 ID）。
    flush=False：延迟 flush（ChatTurn 声明任务用，提交事务时才落库）。
    """
    if agent_task_id:
        existing = (
            db.query(Task)
            .filter(Task.agent_task_id == agent_task_id)
            .order_by(Task.created_at.desc())
            .first()
        )
        if existing is not None:
            return existing
    task = Task(
        id=task_id_value or task_id(),
        session_id=session_id,
        agent_task_id=agent_task_id,
        project_id=project_id,
        series_id=series_id,
        episode_id=episode_id,
        task_type=task_type,
        title=title[:200],
        status="queued",
        progress=0,
        message_id=message_id,
        current_step="queued",
        current_message="任务已提交，等待执行",
    )
    db.add(task)
    if flush:
        db.flush()
    write_event(
        db, task, "task.created", {"task_type": task_type, "title": task.title}, flush=flush
    )
    return task


def start_task(db: Session, task: Task) -> bool:
    """任务启动：queued/pending → running（幂等：已 running 返回 True）。

    同时记录 started_at：耗时一律由该时间与当前时间计算，不依赖前端累加。
    """
    if task.status == "running":
        return True
    if "running" not in _TASK_TRANSITIONS.get(task.status, set()):
        return False
    task.status = "running"
    if task.started_at is None:
        task.started_at = _utcnow()
    db.flush()
    write_event(db, task, "task.started", {"started_at": _iso_utc(task.started_at)})
    return True


def set_task_step(db: Session, task: Task, *, step: str, message: str,
                  progress: int | None = None) -> None:
    """更新任务当前执行步骤与展示文案（由确定性代码写入，不由 LLM 生成）。

    用于异步任务向用户暴露真实进展：step 为机器可读标识，message 为面向文案。
    进度仍以阶段聚合为准，此处可显式覆盖（无阶段的任务直接给进度）。
    """
    task.current_step = (step or "")[:64]
    task.current_message = (message or "")[:500]
    if progress is not None:
        task.progress = max(0, min(100, int(progress)))
    db.flush()
    write_event(
        db, task, "task.step",
        {"step": task.current_step, "message": task.current_message, "progress": task.progress},
    )


def add_stage(
    db: Session,
    task: Task,
    *,
    stage_key: str,
    stage_name: str,
    job_id: str | None = None,
    depends_on: list[str] | None = None,
    agent_name: str | None = None,
) -> TaskStage:
    """追加任务阶段（stage_index 任务内递增；depends_on 声明前置阶段依赖）。"""
    last = (
        db.query(TaskStage)
        .filter(TaskStage.task_id == task.id)
        .order_by(TaskStage.stage_index.desc())
        .first()
    )
    stage = TaskStage(
        id=task_stage_id(),
        task_id=task.id,
        stage_index=(last.stage_index + 1) if last else 0,
        stage_key=stage_key,
        stage_name=stage_name,
        status="pending",
        progress=0,
        job_id=job_id,
        depends_on=depends_on,
        agent_name=agent_name,
    )
    db.add(stage)
    db.flush()
    write_event(
        db,
        task,
        "task.stage_added",
        {"stage_id": stage.id, "stage_key": stage_key, "stage_name": stage_name, "job_id": job_id},
    )
    return stage


def attach_job_stage(
    db: Session,
    task: Task,
    *,
    job_id: str | None,
    stage_key: str,
    stage_name: str,
) -> TaskStage | None:
    """把已提交的 Job 挂为任务阶段，让 Job 终态能桥接闭环并回写结果。

    适用场景：对话里「提交即完成」的轻任务（随手生成）——提交动作不是终态，
    真正的终态由 Job 决定。Job 可能已经跑完（极快成功/失败），因此建阶段后
    立即按 Job 当前状态收敛一次，不依赖后续事件。
    """
    if not job_id:
        return None
    job = db.get(Job, job_id)
    if job is None:
        return None
    if not start_task(db, task):
        return None
    stage = add_stage(db, task, stage_key=stage_key, stage_name=stage_name, job_id=job_id)
    start_stage(db, task, stage)
    if job.status in ("queued", "running"):
        set_task_step(db, task, step="generating", message="生成中，完成后结果会出现在对话里")
        return stage
    stage_status = _JOB_STATUS_TO_STAGE.get(job.status, "succeeded")
    finish_stage(db, task, stage, stage_status, result=job.result)
    _auto_close_task_if_done(db, task)
    return stage


def write_task_card_message(
    db: Session,
    *,
    session_id: str,
    project_id: str | None,
    task: Task,
    content: str,
) -> str | None:
    """把统一任务写成一条带任务卡片的 assistant 消息。

    页面/操作条发起的生成没有聊天回合，不写这条消息的话任务卡没有宿主气泡，
    导演台只能看到最终产物、看不到过程进度。进度由 task_event/SSE 动态更新。
    """
    from sqlalchemy import func

    from app.models.agent import AgentMessage, AgentSession
    from app.models.ids import agent_message_id
    from app.services.workspace_event import write_workspace_event

    session = db.get(AgentSession, session_id)
    if session is None or session.status == "archived":
        return None
    # 统一取号（P5/P21）：与聊天分支共用取号入口，并同事务发 session.message.created，
    # 前端收到事件后补拉消息，任务卡气泡才能可靠出现。
    from app.services.chat.messages import append_session_message

    message_id = append_session_message(
        db,
        session_id,
        role="assistant",
        content=content,
        payload={
            "task_card": task_payload(db, task),
            "task_id": task.id,
            "source": "producer",
        },
        emit_event=True,
    ).id
    task.message_id = message_id
    db.flush()
    write_workspace_event(
        db,
        "task.card.created",
        session_id=session_id,
        project_id=project_id,
        payload={"task_id": task.id, "message_id": message_id},
    )
    return message_id


def track_jobs_as_task(
    db: Session,
    *,
    project_id: str,
    session_id: str | None,
    task_type: str,
    title: str,
    stage_key: str,
    stage_name: str,
    jobs: list[Job],
    content: str,
) -> Task | None:
    """把已提交的一批 Job 纳入统一任务，并在会话里写任务卡片消息。

    - 会话：显式传入优先（须属同项目且未归档），否则回退项目最近活跃会话；
      都没有时不建任务（没有展示宿主，避免产生无归属任务）
    - 每个 Job 挂一个阶段，Job 终态经 bridge_job_event 桥接、产物由任务回写
    """
    valid_jobs = [j for j in jobs if j is not None and j.id]
    if not valid_jobs:
        return None
    from app.services.session_artifacts import resolve_notify_session

    resolved = resolve_notify_session(db, project_id, session_id)
    if not resolved:
        return None
    task = create_task(
        db, session_id=resolved, task_type=task_type, title=title, project_id=project_id
    )
    if not start_task(db, task):
        return None
    for idx, job in enumerate(valid_jobs):
        add_stage(
            db,
            task,
            stage_key=f"{stage_key}_{idx}",
            stage_name=stage_name,
            job_id=job.id,
        )
    write_task_card_message(
        db, session_id=resolved, project_id=project_id, task=task, content=content
    )
    return task


def start_stage(db: Session, task: Task, stage: TaskStage) -> bool:
    if stage.status == "running":
        return True
    if "running" not in _STAGE_TRANSITIONS.get(stage.status, set()):
        return False
    # 依赖门禁（Phase 5）：前置阶段未全部 succeeded 时不可启动（等待人工审核/前置完成）
    if stage.depends_on:
        deps = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
        by_key = {d.stage_key: d for d in deps}
        for dep_key in stage.depends_on:
            dep = by_key.get(dep_key)
            if dep is None or dep.status != "succeeded":
                write_event(
                    db, task, "task.stage_blocked",
                    {"stage_id": stage.id, "stage_key": stage.stage_key,
                     "blocked_by": dep_key, "dep_status": dep.status if dep else "missing"},
                )
                return False
    stage.status = "running"
    _refresh_task_running(db, task)
    db.flush()
    write_event(db, task, "task.stage_started", {"stage_id": stage.id, "stage_key": stage.stage_key})
    return True


def update_stage_progress(db: Session, task: Task, stage: TaskStage, progress: int) -> None:
    """更新阶段进度（0-100 截断），并聚合任务进度。"""
    stage.progress = max(0, min(100, int(progress)))
    _aggregate_progress(db, task)
    db.flush()
    write_event(
        db,
        task,
        "task.stage_progress",
        {"stage_id": stage.id, "stage_key": stage.stage_key, "progress": stage.progress, "task_progress": task.progress},
    )


def finish_stage(
    db: Session,
    task: Task,
    stage: TaskStage,
    status: str,
    result: dict | None = None,
) -> bool:
    """阶段终态流转：succeeded / failed / skipped / cancelled（failed 可重试回 running）。"""
    if status not in _STAGE_TRANSITIONS.get(stage.status, set()):
        return False
    stage.status = status
    if result is not None:
        stage.result = result
    if status == "succeeded":
        stage.progress = 100
    _aggregate_progress(db, task)
    db.flush()
    write_event(
        db,
        task,
        f"task.stage_{status}",
        {"stage_id": stage.id, "stage_key": stage.stage_key, "result": result},
    )
    # Phase 2 失败级联：阶段失败时跳过依赖它的后置阶段
    if status == "failed":
        _skip_dependent_stages(db, task, stage)
    # Phase 2 自动调度：任一阶段终态后尝试启动下一批就绪阶段
    schedule_ready_stages(db, task)
    return True


def complete_task(db: Session, task: Task, *, summary: str, result_data: dict | None = None) -> bool:
    """任务完成：写终态事件与结构化结果卡片。"""
    if "completed" not in _TASK_TRANSITIONS.get(task.status, set()):
        return False
    task.status = "completed"
    task.progress = 100
    # 终态必须覆盖排队文案，否则任务卡片会一直显示「任务已提交，等待执行」
    task.current_step = "completed"
    task.current_message = summary[:500]
    if result_data is not None:
        db.add(
            TaskResult(
                id=task_result_id(),
                task_id=task.id,
                result_type=result_data.get("result_type", "summary"),
                data=result_data,
            )
        )
    db.flush()
    write_event(db, task, "task.finished", {"summary": summary[:2000]})
    return True


def fail_task(db: Session, task: Task, *, error_code: str, error_msg: str) -> bool:
    if "failed" not in _TASK_TRANSITIONS.get(task.status, set()):
        return False
    task.status = "failed"
    task.current_step = "failed"
    task.current_message = error_msg[:500]
    task.error_code = error_code[:48]
    task.error_msg = error_msg[:4000]
    task.current_step = "failed"
    task.current_message = error_msg[:500]
    db.flush()
    write_event(db, task, "task.failed", {"error_code": task.error_code, "error_msg": task.error_msg})
    return True


def cancel_task(db: Session, task: Task, reason: str | None = None) -> bool:
    if "cancelled" not in _TASK_TRANSITIONS.get(task.status, set()):
        return False
    # Phase 2 取消传播：将所有非终态阶段标记为 cancelled
    stages = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
    for s in stages:
        if s.status in ("pending", "running"):
            s.status = "cancelled"
            write_event(
                db,
                task,
                "task.stage_cancelled",
                {"stage_id": s.id, "stage_key": s.stage_key, "reason": reason},
            )
    task.status = "cancelled"
    task.current_step = "cancelled"
    task.current_message = (reason or "任务已取消")[:500]
    db.flush()
    write_event(db, task, "task.cancelled", {"reason": reason})
    return True


# ---------- Job 事件桥接：job_event → task_event ----------

# Job 状态 → 阶段状态映射
_JOB_STATUS_TO_STAGE = {
    "succeeded": "succeeded",
    "failed": "failed",
    "cancelled": "cancelled",
}

# 终止型 Job 事件 → 兜底状态（job.finished 的 payload 自带 status，恢复路径的
# job.succeeded / job.failed 只带统计字段，需按事件名兜底）
_TERMINAL_JOB_EVENTS = {
    "job.finished": None,
    "job.succeeded": "succeeded",
    "job.failed": "failed",
    "job.cancelled": "cancelled",
    # 剧本解析走 script_agent，它发的是 agent.* 事件名；不识别会让 parse 阶段
    # 永远停在 pending、任务卡不闭环（结果虽已落库，对话里却看不到）
    "agent.succeeded": "succeeded",
    "agent.cancelled": "cancelled",
}

def mark_agent_steps_for_job(db: Session, job_id: str, *, reason: str = "job_terminal") -> int:
    """Job 进入终态时给关联的 Agent 步骤打恢复标记（B3）。

    - 只打 waiting_job 且尚无标记的步骤，条件 UPDATE 保证幂等
    - 与 bridge_job_event 的业务写入同一事务（只 flush，不 commit）
    - 即使 Job 没有关联 TaskStage 也必须打标记，所以调用点在 stages 提前 return 之前
    """
    from sqlalchemy import update

    from app.models.agent import AgentPlanStep

    stmt = (
        update(AgentPlanStep)
        .where(
            AgentPlanStep.job_id == job_id,
            AgentPlanStep.status == "waiting_job",
            AgentPlanStep.resume_requested_at.is_(None),
        )
        .values(resume_requested_at=datetime.now(), resume_reason=reason)
    )
    rowcount = int(db.execute(stmt).rowcount or 0)
    db.flush()
    return rowcount


def bridge_job_event(
    db: Session,
    *,
    job_id: str,
    event_type: str,
    payload: dict | None = None,
) -> int:
    """把 Job 事件桥接为 Task 事件（按 task_stage.job_id 找归属任务）。

    - job.started → task.stage_started（阶段 running）
    - job.finished / job.succeeded / job.failed / job.cancelled → 阶段终态
      （正常执行发 job.finished；worker 重启后的恢复/对账路径直接发 job.succeeded，
      只认 job.finished 会让阶段永远 running、结果图也回写不到对话）
    - job.retry / job.quality_retry → task.stage_progress（透传进度信息）
    返回桥接的事件数（0 表示该 Job 不属于任何任务）。
    """
    # B3：Job 终态 → 给 Agent 步骤打恢复标记（必须在 stages 提前 return 之前，
    # 否则没有 TaskStage 的 Job 永远等不到恢复）
    if event_type in _TERMINAL_JOB_EVENTS:
        mark_agent_steps_for_job(db, job_id)

    stages = db.query(TaskStage).filter(TaskStage.job_id == job_id).all()
    if not stages:
        return 0
    bridged = 0
    for stage in stages:
        task = db.get(Task, stage.task_id)
        if task is None:
            continue
        if event_type == "job.started":
            start_stage(db, task, stage)
        elif event_type in _TERMINAL_JOB_EVENTS:
            job_status = (payload or {}).get("status") or _TERMINAL_JOB_EVENTS[event_type]
            if not job_status:
                job = db.get(Job, job_id)
                job_status = getattr(job, "status", None) if job else None
            stage_status = _JOB_STATUS_TO_STAGE.get(job_status or "succeeded", "succeeded")
            finish_stage(db, task, stage, stage_status, result=payload)
        elif event_type in ("job.retry", "job.quality_retry"):
            write_event(
                db,
                task,
                "task.stage_progress",
                {"stage_id": stage.id, "stage_key": stage.stage_key, "source": event_type, **(payload or {})},
            )
            # 同步回写上层 AgentTask：failed → running，保持两层状态一致
            _sync_agent_task_retry(db, task, event_type)
        else:
            write_event(
                db,
                task,
                "task.job_event",
                {"stage_id": stage.id, "stage_key": stage.stage_key, "source": event_type, **(payload or {})},
            )
            # 过程阶段事件（解析的 agent.stage 等带 label 的真实阶段上报）：
            # 同步为任务当前步骤文案，运行期间任务卡才有可见进展（进度仍按阶段聚合，不虚构）
            label = str((payload or {}).get("label") or "").strip()
            if label:
                set_task_step(
                    db, task,
                    step=str((payload or {}).get("stage") or event_type)[:64],
                    message=label,
                )
        bridged += 1
        # Phase 2 自动调度：Job 状态变更后尝试启动下一批就绪阶段
        schedule_ready_stages(db, task)
        # 全阶段终态时自动闭环任务（阶段结果作为任务结果卡片数据）
        _auto_close_task_if_done(db, task)
    return bridged


def _sync_agent_task_retry(db: Session, task: Task, source: str) -> None:
    """job.retry / job.quality_retry 时同步回写上层 AgentTask（failed → running）。
    - 仅当统一 Task 关联 agent_task_id 且上层任务处于 failed 时回写
    - 局部导入避免 task_orchestrator 与 parent_agent 循环依赖
    """
    if not task.agent_task_id:
        return
    from app.models.agent import AgentTask
    from app.services.parent_agent import retry_task
    agent_task = db.get(AgentTask, task.agent_task_id)
    if agent_task is None or agent_task.status != "failed":
        return
    retry_task(db, agent_task, note="agent task retried by " + source)


def _assets_of_task(db: Session, task: Task) -> list[dict]:
    """按任务下各阶段的 job_id 查真实产出资产。

    恢复/对账路径的终态 payload 只有 {"assets": N} 这类统计字段，没有资产明细；
    此时以资产表为准，保证结果图仍能回写到对话气泡。
    """
    from app.models import Asset

    job_ids = [
        s.job_id
        for s in db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
        if s.job_id
    ]
    if not job_ids:
        return []
    rows = (
        db.query(Asset)
        .filter(Asset.source_job_id.in_(job_ids))
        .order_by(Asset.id)
        .all()
    )
    seen: set[str] = set()
    refs: list[dict] = []
    for a in rows:
        if a.id in seen:
            continue
        seen.add(a.id)
        refs.append(
            {
                "asset_id": a.id,
                "asset_type": a.asset_type or "",
                "name": a.name or "",
                "has_thumb": (a.asset_type or "") not in ("clip", "video"),
            }
        )
    return refs


def _stage_job_key(db: Session, task: Task) -> str | None:
    """任务首个阶段绑定的 job_id（会话消息去重键：同一 Job 只回写一条消息）。"""
    row = (
        db.query(TaskStage)
        .filter(TaskStage.task_id == task.id, TaskStage.job_id.isnot(None))
        .order_by(TaskStage.stage_index)
        .first()
    )
    return row.job_id if row else None


def _has_notice(db: Session, session_id: str, job_key: str) -> bool:
    from app.models.agent import AgentMessage

    rows = (
        db.query(AgentMessage)
        .filter(AgentMessage.session_id == session_id, AgentMessage.role == "assistant")
        .all()
    )
    for m in rows:
        payload = m.payload or {}
        if payload.get("job_id") == job_key or job_key in (payload.get("job_ids") or []):
            return True
    return False


def _notify_session_failed(db: Session, task: Task, error_msg: str) -> None:
    """生成任务失败时在会话里说明原因，避免气泡只停在「已提交」。"""
    if task.task_type not in ("generate", "generate_request") or not task.session_id:
        return
    from sqlalchemy import func

    from app.models.agent import AgentMessage, AgentSession
    from app.models.ids import agent_message_id

    session = db.get(AgentSession, task.session_id)
    if session is None or session.status == "archived":
        return
    job_key = _stage_job_key(db, task)
    if job_key and _has_notice(db, task.session_id, job_key):
        return
    # 统一取号（P5/P21）：失败通知同样发 session.message.created，
    # 否则用户停留在对话页时看不到后台写入的失败说明。
    from app.services.chat.messages import append_session_message

    append_session_message(
        db,
        task.session_id,
        role="assistant",
        content=f"生成失败：{error_msg}",
        payload={"task_id": task.id, "generated": False, "error": error_msg, "job_id": job_key},
        emit_event=True,
    )
    db.flush()


def _asset_rows_from_result(db: Session, result_data: dict | None) -> list["Asset"]:
    """从 job.result["assets"] 的 id 取真实资产行（拿到 shot_id/version/review_status）。

    恢复/对账路径的终态 payload 只有 {"assets": N}，没有资产明细，此时返回空列表。
    """
    from app.models import Asset

    raw = (result_data or {}).get("assets")
    if not isinstance(raw, list):
        return []
    ids = [a["asset_id"] for a in raw if isinstance(a, dict) and a.get("asset_id")]
    if not ids:
        return []
    rows = db.query(Asset).filter(Asset.id.in_(ids)).all()
    order = {aid: i for i, aid in enumerate(ids)}
    return sorted(rows, key=lambda r: order.get(r.id, len(order)))


def _asset_rows_of_task(db: Session, task: Task) -> list["Asset"]:
    """按任务各阶段的 job_id 查真实产出资产行（明细缺失时的兜底）。"""
    from app.models import Asset

    job_ids = [
        s.job_id
        for s in db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
        if s.job_id
    ]
    if not job_ids:
        return []
    rows = (
        db.query(Asset)
        .filter(Asset.source_job_id.in_(job_ids))
        .order_by(Asset.id)
        .all()
    )
    seen: set[str] = set()
    out: list[Asset] = []
    for a in rows:
        if a.id in seen:
            continue
        seen.add(a.id)
        out.append(a)
    return out


def _notify_session_generated(
    db: Session, task: Task, result_data: dict | None, *, dedupe_by_job: bool = True
) -> None:
    """生成任务完成后把产出回写为会话产物消息，导演台气泡内直接展示与操作。

    约束：
    - 只处理归属会话的 generate 任务；API 通道任务无 session_id，跳过
    - artifacts 只引用真实产出的资产行，不臆造
    - 归档会话不再追加消息；同一 job 只回写一次
    - dedupe_by_job=False：失败任务补写部分成功产物时，避免与失败消息的去重键互斥
    """
    if task.task_type not in ("generate", "generate_request") or not task.session_id:
        return
    from app.services.session_artifacts import (
        build_asset_artifacts,
        describe_artifacts,
        write_artifact_message,
    )

    rows = _asset_rows_from_result(db, result_data) or _asset_rows_of_task(db, task)
    artifacts = build_asset_artifacts(db, rows)
    if not artifacts:
        return
    job_key = _stage_job_key(db, task) if dedupe_by_job else None
    project_id = task.project_id or artifacts[0].get("project_id") or ""
    write_artifact_message(
        db,
        session_id=task.session_id,
        project_id=project_id,
        content=describe_artifacts(artifacts),
        artifacts=artifacts,
        job_id=job_key,
        source="chat",
        task_id=task.id,
    )


def notify_project_generated(
    db: Session, *, project_id: str, job_id: str, job_params: dict | None,
    result_data: dict | None, source: str = "asset_library",
) -> None:
    """项目页（API 通道）生成完成后，回写一条会话产物消息。

    资产库/分镜图/分镜视频页面直接调 API 建 Job，任务没有 session_id，
    此前结果只更新项目子页面，导演台对话看不到。这里按项目取最近活跃的非归档
    会话补一条 assistant 消息；已被带会话的 Task 通知过的 job 直接跳过，
    同一 job 只回写一次，找不到会话就静默跳过。
    """
    from app.services.session_artifacts import (
        build_asset_artifacts,
        describe_artifacts,
        resolve_notify_session,
        write_artifact_message,
    )

    # 聊天发起的任务由 _notify_session_generated 负责；此处避免重复气泡
    attached = (
        db.query(Task.id)
        .join(TaskStage, TaskStage.task_id == Task.id)
        .filter(TaskStage.job_id == job_id, Task.session_id.isnot(None))
        .first()
    )
    if attached is not None:
        return
    rows = _asset_rows_from_result(db, result_data)
    artifacts = build_asset_artifacts(db, rows)
    if not artifacts:
        return
    params = job_params or {}
    session_id = resolve_notify_session(db, project_id, params.get("session_id"))
    if session_id is None:
        return
    if _has_notice(db, session_id, job_id):
        return
    write_artifact_message(
        db,
        session_id=session_id,
        project_id=project_id,
        content=describe_artifacts(artifacts),
        artifacts=artifacts,
        job_id=job_id,
        source=source,
    )


def notify_project_asset_generated(
    db: Session, *, project_id: str, job_id: str, job_params: dict | None,
    result_data: dict | None,
) -> None:
    """兼容旧调用点：资产库通道回写会话（现由 notify_project_generated 统一处理）。"""
    notify_project_generated(
        db, project_id=project_id, job_id=job_id,
        job_params=job_params, result_data=result_data, source="asset_library",
    )


def notify_project_render_generated(
    db: Session, *, project_id: str, job_id: str, job_type: str,
    result_data: dict | None = None,
) -> None:
    """合成/导出任务成功后回写会话产物消息，并提交事务。

    执行器在成功事务提交后调用；会话归属从 Job.params["session_id"] 读取
    （聊天审批发起时透传），缺省回退到项目最近活跃会话。通知失败不影响 job 终态。
    """
    from app.models import Job
    from app.services.session_artifacts import (
        build_compose_artifact,
        build_export_artifact,
        resolve_notify_session,
        write_artifact_message,
    )

    job = db.get(Job, job_id)
    if job is None or job.project_id != project_id:
        return
    result = result_data if isinstance(result_data, dict) else (job.result or {})
    artifact: dict | None = None
    content = ""
    if job_type == "compose":
        artifact = build_compose_artifact(db, project_id, result.get("composition_id"))
        duration = result.get("duration") or (artifact or {}).get("duration")
        content = (
            f"合成成片已完成（{duration:.1f} 秒），可在对话内预览"
            if isinstance(duration, (int, float))
            else "合成成片已完成，可在对话内预览"
        )
    elif job_type == "export":
        artifact = build_export_artifact(db, project_id, result.get("export_id"))
        content = "成片已导出，可在对话内预览或直接下载"
    else:
        return
    if artifact is None:
        return
    params = job.params or {}
    session_id = resolve_notify_session(db, project_id, params.get("session_id"))
    if session_id is None:
        return
    write_artifact_message(
        db,
        session_id=session_id,
        project_id=project_id,
        content=content,
        artifacts=[artifact],
        job_id=job_id,
        source=job_type,
    )
    db.commit()


def _auto_close_task_if_done(db: Session, task: Task) -> None:
    """所有阶段到达终态时闭环任务：全 succeeded → completed（写结果卡片）；任一 failed → failed。"""
    if task.status not in ("queued", "pending", "running"):
        return
    stages = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
    if not stages or any(s.status in ("pending", "running") for s in stages):
        return
    if any(s.status == "failed" for s in stages):
        failed = next(s for s in stages if s.status == "failed")
        error_msg = str((failed.result or {}).get("error_msg") or failed.stage_name)[:2000]
        if fail_task(
            db, task,
            error_code=(failed.result or {}).get("error_code", "stage_failed"),
            error_msg=error_msg,
        ):
            # 失败同样回写会话：气泡里给出真实失败原因，不静默
            _notify_session_failed(db, task, error_msg)
            # 部分成功也要展示：批量任务里其他阶段已产出的图片不能因一个失败被吞掉
            _notify_session_generated(db, task, None, dedupe_by_job=False)
    else:
        last_ok = next((s for s in reversed(stages) if s.status == "succeeded" and s.result), None)
        result_data = None
        summary = "任务完成"
        if last_ok is not None and isinstance(last_ok.result, dict):
            r = dict(last_ok.result)
            # job.finished payload 的 result 为嵌套字段：解包为卡片数据
            inner = r.get("result")
            if isinstance(inner, dict):
                r = {**{k: v for k, v in r.items() if k not in ("status", "result")}, **inner}
            result_data = {"result_type": "shots", **{k: v for k, v in r.items() if k != "status"}}
            assets = r.get("assets")
            if task.task_type in ("generate", "generate_request"):
                count = len(assets) if isinstance(assets, list) else len(_assets_of_task(db, task))
                summary = f"生成完成：{count} 个结果"
            elif task.task_type == "compose":
                summary = "合成完成"
            elif task.task_type == "export":
                summary = "导出完成"
            else:
                summary = f"解析完成：{r.get('shots', 0)} 个镜头"
        if complete_task(db, task, summary=summary, result_data=result_data):
            # 生成结果回写会话：任务卡片之外，气泡内直接展示产出图片
            _notify_session_generated(db, task, result_data)


def set_task_step_by_job(db: Session, job_id: str, *, step: str, message: str,
                         progress: int | None = None) -> int:
    """按 job_id 更新归属任务的当前步骤与文案（执行器里程碑用），返回更新数。

    解析等异步任务的执行器只有 job_id，无法直接持有 Task 对象；
    该入口让执行器把『正在读取剧本 / 正在解析结构 / 正在归一化 / 正在落库』
    这类真实阶段写到任务上，供对话与任务卡片读取（不模拟进度）。
    """
    stages = db.query(TaskStage).filter(TaskStage.job_id == job_id).all()
    seen: set[str] = set()
    for stage in stages:
        if stage.task_id in seen:
            continue
        seen.add(stage.task_id)
        task = db.get(Task, stage.task_id)
        if task is None:
            continue
        set_task_step(db, task, step=step, message=message, progress=progress)
    return len(seen)


def update_stage_progress_by_job(db: Session, job_id: str, progress: int) -> int:
    """按 job_id 更新关联阶段进度（执行器里程碑进度用），返回更新数。"""
    stages = db.query(TaskStage).filter(TaskStage.job_id == job_id).all()
    for stage in stages:
        task = db.get(Task, stage.task_id)
        if task is None:
            continue
        update_stage_progress(db, task, stage, progress)
    return len(stages)


# ---------- 查询辅助 ----------


def _media_block(db: Session, stages: list[TaskStage]) -> dict | None:
    """媒体任务信息块（MC3）：任务卡片展示排队位次与预计剩余时间。

    音乐 / MV 任务走独立表、不产生 Job，前端只能靠这段信息判断在队列里排第几、
    还要等多久（P15 / P16）；非媒体任务返回 None，保持旧 payload 形状不变。
    """
    stage = next((s for s in stages if s.ref_type and s.ref_id), None)
    if stage is None:
        return None
    from app.services import media_task_bridge

    return {
        "ref_type": stage.ref_type,
        "ref_id": stage.ref_id,
        "queue_position": media_task_bridge.queue_position(
            db, stage.ref_type, stage.ref_id
        ),
        "eta_seconds": media_task_bridge.eta_seconds(
            db, stage.ref_type, stage.ref_id
        ),
    }


def _media_assets_block(db: Session, stages: list[TaskStage]) -> list[dict] | None:
    """MV 任务的形象资产缩略图列表（「生成形象资产」阶段在任务卡片展示）。

    音乐任务无此块返回 None；MV 任务返回角色定妆/场景基准/道具锚定的
    名称、类型、状态与缩略图 URL，供前端按生成进度逐张点亮。
    """
    from app.models.mv import MvAsset
    from app.services import media_task_bridge

    stage = next((s for s in stages if s.ref_type == media_task_bridge.REF_MV and s.ref_id), None)
    if stage is None:
        return None
    rows = (
        db.query(MvAsset)
        .filter(MvAsset.task_id == stage.ref_id)
        .order_by(MvAsset.seq)
        .all()
    )
    if not rows:
        return None
    return [
        {
            "asset_id": a.id,
            "asset_type": a.asset_type,
            "name": a.name,
            "status": a.status,
            "image_url": (
                f"/api/mv/tasks/{stage.ref_id}/assets/{a.id}/image"
                if a.image_path
                else None
            ),
        }
        for a in rows
    ]


def task_payload(db: Session, task: Task) -> dict:
    """任务卡片数据（chat 端点 payload / 前端任务卡片渲染）。"""
    stages = (
        db.query(TaskStage)
        .filter(TaskStage.task_id == task.id)
        .order_by(TaskStage.stage_index)
        .all()
    )
    result = (
        db.query(TaskResult)
        .filter(TaskResult.task_id == task.id)
        .order_by(TaskResult.created_at.desc())
        .first()
    )
    # 耗时一律由后端 started_at 推导，前端不得自行累加
    base = task.started_at or task.created_at
    elapsed = 0
    if base is not None:
        if base.tzinfo is not None:
            base = base.replace(tzinfo=None)
        end = task.updated_at or _utcnow()
        if end.tzinfo is not None:
            end = end.astimezone(timezone.utc).replace(tzinfo=None)
        elapsed = max(0, int((end - base).total_seconds()))
    return {
        "task_id": task.id,
        "project_id": task.project_id,
        "series_id": getattr(task, "series_id", None),
        "episode_id": getattr(task, "episode_id", None),
        "conversation_id": task.session_id,
        "message_id": task.message_id,
        "task_type": task.task_type,
        "title": task.title,
        "status": task.status,
        "progress": task.progress,
        "current_step": task.current_step,
        "current_message": task.current_message,
        "started_at": _iso_utc(base),
        "updated_at": _iso_utc(task.updated_at),
        "elapsed_seconds": elapsed,
        "error_code": task.error_code,
        "error_msg": task.error_msg,
        "stages": [
            {
                "stage_id": s.id,
                "stage_index": s.stage_index,
                "stage_key": s.stage_key,
                "stage_name": s.stage_name,
                "status": s.status,
                "progress": s.progress,
                "job_id": s.job_id,
                "ref_type": s.ref_type,
                "ref_id": s.ref_id,
            }
            for s in stages
        ],
        "result": result.data if result else None,
        "media": _media_block(db, stages),
        "media_assets": _media_assets_block(db, stages),
    }


# ---------- 内部 ----------


def _aggregate_progress(db: Session, task: Task) -> None:
    """任务进度 = 各阶段进度均值（无阶段时保持原值）。"""
    stages = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
    if not stages:
        return
    task.progress = round(sum(s.progress for s in stages) / len(stages))


def _refresh_task_running(db: Session, task: Task) -> None:
    """任一阶段 running 时任务应为 running（幂等）。

    queued 与历史 pending 同为『已受理待执行』，阶段真正启动时都必须推进为 running，
    否则任务卡片会一直停在『等待执行』。
    """
    if task.status in ("queued", "pending"):
        task.status = "running"
        if task.started_at is None:
            task.started_at = _utcnow()


def bridge_approval_resolved(db: Session, *, confirmation_id: str, approve: bool, comment: str | None = None) -> int:
    """审批裁决事件桥接：按 agent_task_id 关联的统一 Task 写 task.approval_resolved 事件。

    返回桥接的事件数（0 表示该审批无关联统一 Task）。
    """
    from app.models.agent import AgentConfirmation
    confirmation = db.get(AgentConfirmation, confirmation_id)
    if confirmation is None:
        return 0
    tasks = db.query(Task).filter(Task.agent_task_id == confirmation.task_id).all()
    bridged = 0
    for task in tasks:
        write_event(
            db, task, "task.approval_resolved",
            {"confirmation_id": confirmation_id, "approve": approve, "comment": comment},
        )
        bridged += 1
    return bridged


def _reconcile_media_stages(db: Session, task: Task, stages: list[TaskStage]) -> bool:
    """MC3：媒体任务（音乐 / MV）恢复对账。

    媒体任务不产生 Job，worker 重启或桥接丢失后统一 Task 会一直停在 running。
    这里按媒体任务的实际状态补一次桥接：
    - 媒体任务已终态：阶段收敛，必要时闭环 Task
    - 媒体任务记录已被清理：非终态阶段标记 skipped，避免任务永久悬挂
    - 媒体任务仍在进行中：不处理，等待下一次钩子
    返回是否有阶段被推进。
    """
    from app.models.music import MusicTask
    from app.models.mv import MvTask
    from app.services import media_task_bridge as bridge

    touched = False
    for stage in stages:
        if stage.ref_type == bridge.REF_MUSIC:
            row = db.get(MusicTask, stage.ref_id)
        elif stage.ref_type == bridge.REF_MV:
            row = db.get(MvTask, stage.ref_id)
        else:
            continue
        if row is None:
            if stage.status in ("pending", "running"):
                finish_stage(db, task, stage, "skipped", result={"reason": "media_missing"})
                touched = True
            continue
        if stage.ref_type == bridge.REF_MUSIC:
            synced = bridge.sync_music_task(db, row)
        else:
            synced = bridge.sync_mv_task(db, row)
        if synced:
            touched = True
    if not touched:
        return False
    remaining = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
    if remaining and all(s.status in ("succeeded", "skipped") for s in remaining):
        complete_task(db, task, summary="任务完成（媒体任务恢复对账闭环）")
    return True


def is_task_active(db: Session, task_id: str) -> bool:
    """只读检查：任务是否仍在可推进状态（queued / pending / running）。

    后台线程（如写歌词）在长时间 LLM 调用之后用它复核任务是否已被用户取消，
    避免把已取消的任务改成 completed（FX6）。
    """
    from sqlalchemy import select

    status = db.scalar(select(Task.status).where(Task.id == task_id))
    return status in ("queued", "pending", "running")


def fail_interrupted_lyrics_tasks(db: Session) -> int:
    """启动自检：把「写歌词」中断任务闭环（FX6）。

    写歌词的线程活在进程内，进程重启后必然已丢失，任务却停在 queued/running，
    reconcile_orphan_tasks 又因为这类任务阶段既不挂 Job 也没有 ref 而跳过，
    会话会一直提示「歌词正在创作中」。
    """
    rows = (
        db.query(Task)
        .filter(Task.task_type == "music_lyrics", Task.status.in_(("queued", "running")))
        .all()
    )
    count = 0
    for task in rows:
        if fail_task(
            db,
            task,
            error_code="lyrics_interrupted",
            error_msg="服务重启，写歌词中断，请重新发起",
        ):
            count += 1
    if count:
        db.commit()
    return count


def _lyrics_task_stale(task) -> bool:
    """写歌词任务是否已长时间无进展（判定线程已死，FX6）。"""
    from datetime import timezone

    from app.core.config import get_settings

    if task.task_type != "music_lyrics":
        return False
    settings = get_settings()
    stale_after = float(getattr(settings, "llm_timeout_seconds", 600.0) or 600.0) + 120.0
    updated = task.updated_at or task.created_at
    if updated is None:
        return False
    # 时间戳由 func.now() 写成 UTC，必须用 UTC 比较（本机是 UTC+8）
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return (now - updated).total_seconds() > stale_after


def _reconcile_chat_async_jobs(db: Session) -> int:
    """RS5：对账对话异步 Job（worker 重启残留 running → failed + 说明消息）。

    - 新 chat job 不再由 ``_recover_interrupted_jobs`` 重置回 queued（避免重跑覆盖）；
    - 重启后残留 running 的 chat job 统一置 failed，关联 Task 活跃则失败；
    - 视频剧本生成中的阶段按草稿恢复（无草稿回 idle），并写说明消息。
    """
    from app.models.agent import AgentSession
    from app.services import video_workflow as vw
    from app.services.chat.async_steps import (
        ASYNC_JOB_TYPES,
        VIDEO_SCRIPT_JOB_TYPES,
        restore_video_workflow_after_abort,
    )
    from app.services.chat.messages import append_session_message

    jobs = (
        db.query(Job)
        .filter(
            Job.job_type.in_(tuple(ASYNC_JOB_TYPES)),
            Job.status == "running",
        )
        .all()
    )
    reconciled = 0
    for job in jobs:
        params = dict(job.params or {})
        session_id = params.get("session_id")
        reply_to = params.get("reply_to")
        job.status = "failed"
        job.error_code = "worker_restarted"
        job.error_msg = "服务重启，任务中断"
        job.finished_at = datetime.now()
        task_pk = params.get("task_id")
        task = db.get(Task, task_pk) if task_pk else None
        if task is not None and task.status not in ("completed", "failed", "cancelled"):
            stage_row = (
                db.query(TaskStage)
                .filter(
                    TaskStage.task_id == task.id,
                    TaskStage.job_id == job.id,
                )
                .order_by(TaskStage.stage_index)
                .first()
            )
            if stage_row is not None and stage_row.status in ("pending", "running"):
                finish_stage(
                    db,
                    task,
                    stage_row,
                    "failed",
                    result={"error": "服务重启，任务中断"},
                )
            fail_task(db, task, error_code="worker_restarted", error_msg="服务重启，任务中断")
        session = db.get(AgentSession, session_id) if session_id else None
        if job.job_type in VIDEO_SCRIPT_JOB_TYPES and session is not None:
            state = vw.get_workflow_state(session)
            if (state.get("stage") or "") == vw.STAGE_SCRIPT_GENERATING:
                restore_video_workflow_after_abort(db, session, job, cancel=False)
        if session is not None and session.status != "archived":
            payload = {
                "route_action": "async_interrupted",
                "workflow": "async_interrupted",
                "job_id": job.id,
                "async_job_type": job.job_type or "",
                "error_code": "worker_restarted",
                "error_msg": "服务重启，任务中断",
            }
            if reply_to:
                payload["reply_to"] = reply_to
            if task is not None:
                payload["task_id"] = task.id
                payload["task_status"] = "failed"
            append_session_message(
                db,
                session_id,
                role="assistant",
                content="服务重启，之前的任务已中断，请重新发起。",
                payload=payload,
                emit_event=True,
            )
        reconciled += 1
    if reconciled:
        db.flush()
    return reconciled


def reconcile_orphan_tasks(db: Session) -> int:
    """恢复对账（Phase 7）：worker 重启/桥接丢失后闭环孤儿统一 Task。

    规则：
    - pending/running 的 Task，其阶段关联的 Job 已全部到终态（succeeded/failed/cancelled）
      但 Task 未闭环（桥接丢失）：按 Job 终态闭环（succeeded → completed + 结果卡片；failed → failed）
    - 任一 Job 仍 queued/running（含恢复重置回 queued 的续跑任务）：保持 Task 现状，等待事件桥接
    - 无阶段或阶段无 Job 关联的 Task：不处理（由业务侧显式闭环）
    返回对账闭环数。
    """
    closed = _reconcile_chat_async_jobs(db)
    # queued 必须纳入：媒体任务的宿主 Task 在排队期就是 queued（媒体桥不提前置 running），
    # 只取 pending/running 会让这类任务永远进不了恢复对账
    candidates = db.query(Task).filter(Task.status.in_(["queued", "pending", "running"])).all()
    for task in candidates:
        if task.task_type == "music_lyrics":
            # FX6：写歌词线程在本进程内，不能无条件判死（会误杀活跃任务），
            # 只有长时间无进展才置 failed；重启场景由启动自检兜底。
            if _lyrics_task_stale(task):
                if fail_task(
                    db,
                    task,
                    error_code="lyrics_interrupted",
                    error_msg="服务重启，写歌词中断，请重新发起",
                ):
                    closed += 1
            continue
        stages = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
        if not stages:
            continue
        # MC3：媒体任务阶段（音乐 / MV）不挂 Job，按媒体任务实际状态对账
        ref_stages = [s for s in stages if s.ref_type and s.ref_id]
        if ref_stages and not any(s.job_id for s in stages):
            if _reconcile_media_stages(db, task, ref_stages):
                closed += 1
            continue
        job_ids = [s.job_id for s in stages if s.job_id]
        if not job_ids:
            continue
        jobs = db.query(Job).filter(Job.id.in_(job_ids)).all()
        if not jobs:
            continue
        # 任一 Job 未到终态：等待事件桥接，不动
        if any(j.status in ("queued", "running") for j in jobs):
            continue
        # 同步阶段状态（桥接丢失补偿）
        job_by_id = {j.id: j for j in jobs}
        for stage in stages:
            if stage.job_id and stage.status in ("pending", "running"):
                job = job_by_id.get(stage.job_id)
                if job is None:
                    continue
                stage_status = _JOB_STATUS_TO_STAGE.get(job.status, "succeeded")
                finish_stage(db, task, stage, stage_status, result=job.result)
        if any(j.status == "failed" for j in jobs):
            failed_job = next(j for j in jobs if j.status == "failed")
            fail_task(
                db, task,
                error_code=failed_job.error_code or "job_failed",
                error_msg=(failed_job.error_msg or "")[:2000],
            )
        else:
            last_ok = next((j for j in reversed(jobs) if j.result), None)
            result_data = None
            summary = "任务完成（恢复对账闭环）"
            if last_ok is not None and isinstance(last_ok.result, dict):
                result_data = {"result_type": "shots", **last_ok.result}
                if task.task_type in ("generate", "generate_request"):
                    assets = last_ok.result.get("assets")
                    count = len(assets) if isinstance(assets, list) else len(_assets_of_task(db, task))
                    summary = f"生成完成：{count} 个结果"
                else:
                    summary = f"解析完成：{last_ok.result.get('shots', 0)} 个镜头"
            if complete_task(db, task, summary=summary, result_data=result_data):
                # 恢复对账闭环同样回写结果图，避免气泡缺图
                _notify_session_generated(db, task, result_data)
        closed += 1
    if closed:
        db.commit()
    return closed
