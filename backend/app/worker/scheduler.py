"""Worker 调度主循环（D-03 修订：并发 = 可用 ComfyUI 实例数）。
- 数据库表 + 单 worker 进程轮询，不引入外部消息队列（D-02）
- 启动时恢复：扫描 running/submission_unknown 任务，按 ARCHITECTURE.md §5.4 决定续跑
- 并发规则（D-18 修订 D-03）：
  * Mock 模式 / 单实例：串行执行，同一时刻只执行一个任务（与旧行为一致）
  * 多实例：并发 = 启用实例数，任务由实例池加权轮询分发（负载均衡），
    单实例同一时刻至多执行一个任务（实例侧 ComfyUI 本身为串行队列）
  * LLM 任务解耦（llm_job_concurrency）：LLM 任务不占 GPU，配置 >0 时按该额度
    单独限流、与渲染任务并行，避免三路分析在单实例环境被串行排队
- 调度模型：主循环为唯一取任务者（无取任务竞态），执行线程池按并发度消费；
  线程崩溃残留的 running 任务由下次启动恢复逻辑重置
"""
import os
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.integrations import comfyui_pool
from app.models import Job
from app.worker.compose_executor import execute_compose_job
from app.worker.executor import execute_generate_job
from app.worker.export_executor import execute_export_job

_RUNNING = True

# 调度进程互斥锁的持有句柄（进程内单例）。两个 worker 同时消费同一批任务会互相
# 把对方的 running 任务重置为 queued，导致同一任务被重复提交到 ComfyUI。
_WORKER_LOCK_HANDLE = None

# 对账性能约束：失联 ComfyUI 实例下，单轮最多对账任务数 & 单实例请求超时（秒）。
# 避免大量失败任务 + 失联实例时，对账循环长时间持有 DB 事务拖垮整个服务。
_RECONCILE_BATCH = 5
_RECONCILE_TIMEOUT = 3.0


def _handle_signal(signum, frame):
    global _RUNNING
    _RUNNING = False


def heartbeat_path():
    """worker 心跳文件路径：与数据库同目录，随实例部署一起走。"""
    return Path(get_settings().data_dir) / "worker_heartbeat"


def _write_heartbeat() -> None:
    """每轮主循环落一次心跳（写入 epoch 秒）。

    为什么需要它：`/api/health` 过去把 worker 硬编码为 "ok"，worker 没启动时
    任务会长期停在 queued，而健康检查仍报正常 —— 前端只能靠「排队超过 60 秒」
    猜测后端没在消费，用户则完全看不出问题。心跳让健康检查反映真实情况。
    """
    try:
        from app.services.agent_heartbeat import write_heartbeat

        write_heartbeat("worker", path=heartbeat_path())
    except Exception as e:  # noqa: BLE001
        # 心跳失败不能拖垮调度主循环
        print(f"[worker] 写入心跳失败（不影响调度）: {e}")


def acquire_worker_lock() -> bool:
    """抢占调度互斥锁（跨进程文件锁），成功返回 True。

    API 内嵌调度、独立 `python -m app.worker.scheduler`、桌面版的子进程 worker
    可能同时存在，必须保证全局只有一个消费者。锁随进程退出由操作系统自动释放，
    不会因崩溃留下死锁。同一进程内重复调用是幂等的。
    """
    global _WORKER_LOCK_HANDLE
    if _WORKER_LOCK_HANDLE is not None:
        return True
    p = Path(get_settings().data_dir) / "worker.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = open(p, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False
    _WORKER_LOCK_HANDLE = fh
    return True


def release_worker_lock() -> None:
    """释放调度互斥锁（正常退出路径使用；进程被杀时由操作系统回收）。"""
    global _WORKER_LOCK_HANDLE
    fh = _WORKER_LOCK_HANDLE
    _WORKER_LOCK_HANDLE = None
    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        fh.close()


def request_stop() -> None:
    """请求调度主循环退出（内嵌在 API 进程时由 lifespan 关闭钩子调用）。"""
    global _RUNNING
    _RUNNING = False


def _reconcile_submission_unknown(db: Session) -> int:
    """submission_unknown 自动对账（D-23，§5.4 优先续跑）：
    - 查远端 history：有结果 → 置回 queued 续跑（executor 会走 submission_unknown 分支续跑下载）
    - 无结果且队列中无该 prompt_id → 确认未提交成功，重置 queued 安全重提
    - 无结果但仍在远端队列 → 保持 submission_unknown，下轮启动再对账
    返回对账处理数。

    性能约束：每轮最多对账 _RECONCILE_BATCH 个任务，单实例超时 3s，
    避免失联实例 + 大量失败任务时单轮占用 DB 事务过久（SQLite 写锁阻塞其他写入）。
    """
    from app.integrations.comfyui import ComfyUIClient, ComfyUIError

    reconciled = 0
    unknown_jobs = (
        db.query(Job)
        .filter(Job.status == "submission_unknown", Job.prompt_id.isnot(None))
        .limit(_RECONCILE_BATCH)
        .all()
    )
    # 先把需要的信息取出，关闭会话期间再做网络调用，避免长时间占着 DB 事务
    pending = [
        (job.id, job.prompt_id, (job.input_snapshot or {}).get("comfyui_instance"))
        for job in unknown_jobs
    ]
    db.close()
    actions = []  # (job_id, new_status, prompt_id, submission_state)
    for job_id, prompt_id, base_url in pending:
        if not base_url:
            continue
        try:
            client = ComfyUIClient(base_url=base_url, timeout=_RECONCILE_TIMEOUT)
            history = client.get_history(prompt_id)
        except (ComfyUIError, Exception):
            continue  # 实例不可达：保持现状，下轮再对账
        if history is not None:
            # 远端有结果：保持 submission_unknown，executor 续跑分支直接下载产物（D-23 修复）
            reconciled += 1
            continue
        # 远端无结果：检查是否仍在队列中
        try:
            queue = client.get_queue()
        except (ComfyUIError, Exception):
            continue
        in_queue = any(
            item and len(item) > 1 and item[1] == prompt_id
            for item in (queue.get("queue_pending", []) + queue.get("queue_running", []))
        )
        if not in_queue:
            # 确认未提交成功：重置 queued 安全重提
            actions.append((job_id, "queued", None, "not_submitted"))
            reconciled += 1
    if actions:
        db2 = SessionLocal()
        try:
            for job_id, status, prompt_id, sub_state in actions:
                j = db2.get(Job, job_id)
                if j is None:
                    continue
                j.status = status
                j.prompt_id = prompt_id
                j.submission_state = sub_state
            db2.commit()
        finally:
            db2.close()
    return reconciled


def _reconcile_comfy_timeout_jobs(db: Session) -> int:
    """comfy_timeout/comfy_unreachable 任务对账：本地等待超时或实例失联判失败，
    但远端 ComfyUI 并不会停止渲染（失联多为瞬时网络抖动/实例过载）。
    对 failed 且 error_code in (comfy_timeout, comfy_unreachable, comfy_execution_error)、
    带 prompt_id 的任务（comfy_execution_error 纳入：本地执行器异常会把已提交、
    远端已渲染成功的任务误判为失败，必须以远端 history 为准纠正），
    按提交时绑定的实例（input_snapshot.comfyui_instance）查远端 history；
    发现已成功完成则重置为 queued 并打 resume_prompt 标记，由 executor 续跑分支
    直接下载产物（不重复提交、不浪费算力）。
    返回对账处理数。"""
    from app.integrations.comfyui import ComfyUIClient, ComfyUIError
    reconciled = 0
    timeout_jobs = (
        db.query(Job)
        .filter(
            Job.status == "failed",
            Job.error_code.in_(("comfy_timeout", "comfy_unreachable", "comfy_execution_error")),
            Job.prompt_id.isnot(None),
        )
        .limit(_RECONCILE_BATCH)
        .all()
    )
    pending = [
        (job.id, job.prompt_id, (job.input_snapshot or {}).get("comfyui_instance"))
        for job in timeout_jobs
    ]
    db.close()
    actions = []  # job_ids to reset to queued for resume
    for job_id, prompt_id, base_url in pending:
        if not base_url:
            continue
        try:
            client = ComfyUIClient(base_url=base_url, timeout=_RECONCILE_TIMEOUT)
            history = client.get_history(prompt_id)
        except (ComfyUIError, Exception):
            continue  # 实例不可达：保持现状，下轮再对账
        if history is None:
            continue
        try:
            done, err = client.is_job_done(history)
        except Exception:
            continue
        if not done or err:
            continue
        # 远端已成功完成：重置为 queued 续跑（executor 走续跑分支直接下载产物）
        actions.append(job_id)
        reconciled += 1
    if actions:
        db2 = SessionLocal()
        try:
            for job_id in actions:
                j = db2.get(Job, job_id)
                if j is None:
                    continue
                j.status = "queued"
                j.error_code = None
                j.error_msg = None
                j.finished_at = None
                j.submission_state = "submitted"
                _snap = dict(j.input_snapshot or {})
                _snap["resume_prompt"] = True
                j.input_snapshot = _snap
            db2.commit()
        finally:
            db2.close()
    return reconciled


def _recover_interrupted_jobs(db: Session) -> int:
    """启动恢复：将 worker 宕机时残留的 running/submission_unknown 任务重置为 queued 续跑。
    规则（§5.4）：优先续跑，确认远端无该任务后再重跑；此处采用保守策略——
    running 重置为 queued；submission_unknown 交由 _reconcile_submission_unknown 自动对账。
    """
    recovered = 0
    from app.services.chat.async_steps import ASYNC_JOB_TYPES

    stale = (
        db.query(Job)
        .filter(
            Job.status == "running",
            Job.job_type.notin_(tuple(ASYNC_JOB_TYPES)),
        )
        .all()
    )
    for job in stale:
        job.status = "queued"
        recovered += 1
    db.commit()
    return recovered


def _recover_stalled_llm_jobs(db: Session, active_job_ids: set) -> int:
    """运行期自愈：回收长时间无进展的 LLM 任务（script_agent / parse）。

    背景：LLM 流式中途停摆时任务线程可能永久阻塞，串行队列被堵死。
    llm.py 的流式空闲超时是第一道防线，此处做第二道兜底：
    running 且 started_at 早于 llm_job_stall_seconds 之前、且本进程没有对应执行线程的任务，
    按重试上限决定重新入队（未达上限）或标记失败（已达上限）。
    """
    settings = get_settings()
    stall_seconds = float(getattr(settings, "llm_job_stall_seconds", 300.0) or 300.0)
    max_attempts = int(getattr(settings, "job_max_attempts", 3) or 3)
    deadline = datetime.now() - timedelta(seconds=stall_seconds)
    stale = (
        db.query(Job)
        .filter(
            Job.status == "running",
            Job.job_type.in_(("script_agent", "parse")),
            Job.started_at.isnot(None),
            Job.started_at < deadline,
        )
        .all()
    )
    recovered = 0
    for job in stale:
        if job.id in active_job_ids:
            continue
        if (job.attempts or 0) < max_attempts:
            job.status = "queued"
        else:
            job.status = "failed"
            job.error_code = "job_stalled"
            job.error_msg = f"任务运行超过 {stall_seconds:.0f} 秒无进展，已达重试上限"
            job.finished_at = datetime.now()
        recovered += 1
    if recovered:
        db.commit()
    return recovered


# 纯 LLM 任务：不占 ComfyUI 实例，可按 llm_job_concurrency 单独并发
_LLM_JOB_TYPES = frozenset(
    {
        "script_agent",
        "parse",
        "series_agent",
        "series_narrative_agent",
        "series_knowledge_agent",
        "series_extract_entities",
        "series_generate_scripts",
        "series_check_scripts",
        "series_batch_analysis",
    }
)

# 编排型任务：本身不直接调用 ComfyUI，而是在执行器内部入队并等待子任务
# （如 series_render_entities 等待 generate_keyframe 完成）。
# 这类任务不能占用渲染槽位，也不能计入并发等待门槛，否则单实例环境下
# 父任务占住唯一渲染槽位等子任务、子任务又因槽位已满无法调度，形成死锁。
_ORCHESTRATION_JOB_TYPES = frozenset({"series_render_entities", "series_batch_compose_export"})
_ORCH_MAX_WORKERS = 2


def _next_job(
    db: Session,
    *,
    llm_allowed: bool = True,
    other_allowed: bool = True,
    orch_allowed: bool = True,
    exclude_ids: set[str] | None = None,
) -> Job | None:
    """按优先级取下一个 queued 任务：priority 降序，同优先级按入队顺序（先进先出）。
    重试任务（attempts>0）在调度时提升优先级（+100），保障失败任务尽快重跑（D-22）。

    ``llm_allowed`` / ``other_allowed`` 用于按类别限流：某类配额已满时只在该类
    之外取任务，避免「LLM 配额满了却把渲染任务也一起挡住」。
    ``orch_allowed`` 控制编排型任务额度（独立线程池已满时不再取）；
    ``exclude_ids`` 排除本进程已在途的任务，避免队首在途任务反复挡住后续任务。
    """
    from sqlalchemy import case

    query = db.query(Job).filter(Job.status == "queued")
    if exclude_ids:
        query = query.filter(Job.id.notin_(tuple(exclude_ids)))
    if not orch_allowed:
        query = query.filter(Job.job_type.notin_(tuple(_ORCHESTRATION_JOB_TYPES)))
    if not (llm_allowed and other_allowed):
        if llm_allowed:
            allowed = _LLM_JOB_TYPES | (
                _ORCHESTRATION_JOB_TYPES if orch_allowed else frozenset()
            )
            query = query.filter(Job.job_type.in_(tuple(allowed)))
        elif other_allowed:
            query = query.filter(Job.job_type.notin_(tuple(_LLM_JOB_TYPES)))
        else:
            # 渲染与 LLM 配额都满时，仍允许编排型任务被取走（不占 GPU）
            if not orch_allowed:
                return None
            query = query.filter(Job.job_type.in_(tuple(_ORCHESTRATION_JOB_TYPES)))
    return (
        query.order_by(
            (Job.priority + case((Job.attempts > 0, 100), else_=0)).desc(),
            Job.created_at,
        )
        .first()
    )


def _compute_concurrency() -> int:
    """计算执行并发度：Mock 模式固定 1；否则为启用 ComfyUI 实例数（至少 1）。
    实例配置运行时生效，每轮调度前重算（实例增减后无需重启 worker）。"""
    settings = get_settings()
    if settings.render_mock:
        return 1
    try:
        return max(1, len(comfyui_pool.enabled_instances()))
    except Exception:
        return 1


def _llm_slots(settings) -> int:
    """LLM 任务独立并发额度（0 表示不解耦，与渲染任务共用同一个池）。"""
    raw = getattr(settings, "llm_job_concurrency", 0)
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _allows_new_job(
    *, llm_slots: int, render_slots: int, active_types: list[str]
) -> tuple[bool, bool]:
    """按类别配额判断还能不能接新任务：(能否接 LLM 任务, 能否接渲染/其他任务)。

    ``llm_slots == 0``（解耦关闭）时两类别都不限制，保持旧的共用池行为。
    """
    if llm_slots <= 0:
        return True, True
    llm_running = sum(1 for t in active_types if t in _LLM_JOB_TYPES)
    render_running = sum(
        1
        for t in active_types
        if t not in _LLM_JOB_TYPES and t not in _ORCHESTRATION_JOB_TYPES
    )
    return llm_running < llm_slots, render_running < render_slots


_GENERATE_TYPES = {"generate_keyframe", "generate_clip", "generate_audio", "generate_bgm", "generate_sfx"}


def _execute_job(job_id: str, job_type: str) -> dict:
    """在工作线程中执行单个任务（每线程独立数据库会话由执行器内部创建）。"""
    if job_type in _GENERATE_TYPES:
        return execute_generate_job(job_id)
    if job_type == "script_agent":
        from app.services.script_agent import execute_script_agent_job
        return execute_script_agent_job(job_id)
    if job_type == "series_agent":
        from app.worker.series_executor import execute_series_agent_job
        return execute_series_agent_job(job_id)
    if job_type == "series_narrative_agent":
        from app.worker.series_analysis_executor import execute_narrative_job
        return execute_narrative_job(job_id)
    if job_type == "series_knowledge_agent":
        from app.worker.series_analysis_executor import execute_knowledge_job
        return execute_knowledge_job(job_id)
    if job_type == "series_extract_entities":
        from app.worker.series_novel_executor import execute_series_extract_entities_job
        return execute_series_extract_entities_job(job_id)
    if job_type == "series_generate_scripts":
        from app.worker.series_novel_executor import execute_series_generate_scripts_job
        return execute_series_generate_scripts_job(job_id)
    if job_type == "series_check_scripts":
        from app.worker.series_novel_executor import execute_series_check_scripts_job
        return execute_series_check_scripts_job(job_id)
    if job_type == "series_batch_analysis":
        from app.worker.series_novel_executor import execute_series_batch_analysis_job
        return execute_series_batch_analysis_job(job_id)
    if job_type == "series_render_entities":
        from app.worker.series_novel_executor import execute_series_render_entities_job
        return execute_series_render_entities_job(job_id)
    if job_type == "series_sync_refs":
        from app.worker.series_novel_executor import execute_series_sync_refs_job
        return execute_series_sync_refs_job(job_id)
    if job_type == "series_batch_compose_export":
        from app.worker.series_novel_executor import execute_series_batch_compose_export_job
        return execute_series_batch_compose_export_job(job_id)
    if job_type == "parse":
        # 链路统一：parse 类型已迁移至 script_agent 执行，保留兼容分发
        from app.services.script_agent import execute_script_agent_job
        return execute_script_agent_job(job_id)
    if job_type == "compose":
        return execute_compose_job(job_id)
    if job_type == "export":
        return execute_export_job(job_id)
    if job_type in (
        "chat.video_script",
        "chat.video_script_revise",
        "chat.music_lyrics",
        "chat.runtime_tick",
    ):
        from app.worker.chat_async_executor import execute_chat_job
        return execute_chat_job(job_id, job_type)
    # 未支持类型：直接置失败
    db = SessionLocal()
    try:
        j = db.get(Job, job_id)
        if j is not None and j.status == "queued":
            j.status = "failed"
            j.error_code = "unsupported_job_type"
            j.error_msg = f"任务类型 {job_type} 的执行器尚未接入"
            db.commit()
    finally:
        db.close()
    return {"ok": False, "reason": "unsupported_job_type"}


def _execute_music_task(task_id: str) -> None:
    """线程池入口：音乐任务执行异常兜底（避免任务永久停留在 running）。"""
    try:
        from app.music.executor import execute_task
        execute_task(task_id)
    except Exception as e:  # noqa: BLE001
        print(f"[worker] 音乐任务 {task_id} 执行异常: {type(e).__name__}: {e}")
        try:
            from app.music.executor import _fail
            _fail(task_id, "internal_error", str(e))
        except Exception:  # noqa: BLE001
            pass


def _execute_mv_task(task_id: str) -> None:
    """线程池入口：MV 关键帧 / 拼接执行异常兜底（避免任务永久停留在执行态）。"""
    try:
        from app.mv.executor import execute_task
        execute_task(task_id)
    except Exception as e:  # noqa: BLE001
        print(f"[worker] MV 任务 {task_id} 执行异常: {type(e).__name__}: {e}")
        try:
            from app.core.database import SessionLocal as _SessionLocal
            from app.models.mv import MvSegment as _MvSegment
            from app.models.mv import MvTask as _MvTask
            from app.mv import service as _mv_service

            db = _SessionLocal()
            try:
                task = db.get(_MvTask, task_id)
                if task is not None and task.status == "generating_keyframes":
                    seg = (
                        db.query(_MvSegment)
                        .filter(
                            _MvSegment.task_id == task_id,
                            _MvSegment.status == "generating_keyframe",
                        )
                        .first()
                    )
                    _mv_service.fail_keyframe(
                        db,
                        task,
                        seg,
                        error_code="mv_keyframe_failed",
                        error_message=f"{type(e).__name__}: {e}",
                    )
                elif task is not None and task.status == "concatenating":
                    _mv_service.fail_concatenation(
                        db,
                        task,
                        error_code="mv_processing_failed",
                        error_message=f"{type(e).__name__}: {e}",
                    )
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            pass


def _execute_mv_subtask(task_id: str, segment_id: str) -> None:
    """线程池入口：MV 分段视频执行异常兜底（避免分段永久停留在 generating_video）。"""
    try:
        from app.mv.executor import execute_subtask

        execute_subtask(task_id, segment_id)
    except Exception as e:  # noqa: BLE001
        print(f"[worker] MV 分段 {segment_id} 执行异常: {type(e).__name__}: {e}")
        try:
            from app.core.database import SessionLocal as _SessionLocal
            from app.models.mv import MvSegment as _MvSegment
            from app.models.mv import MvTask as _MvTask
            from app.mv import service as _mv_service

            db = _SessionLocal()
            try:
                task = db.get(_MvTask, task_id)
                seg = db.get(_MvSegment, segment_id)
                if task is not None and seg is not None and seg.status == "generating_video":
                    _mv_service.fail_segment(
                        db,
                        task,
                        seg,
                        error_code="mv_processing_failed",
                        error_message=f"{type(e).__name__}: {e}",
                    )
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            pass


def run_worker(once: bool = False, install_signal_handlers: bool = True) -> None:
    """启动 worker 主循环。

    - once=True：只执行一轮（测试用，等价旧串行行为）
    - install_signal_handlers=False：内嵌在 API 进程的线程中运行时必须关闭
      （signal.signal 只能在主线程注册），改由 lifespan 调用 request_stop 退出
    """
    global _RUNNING
    if not acquire_worker_lock():
        print("[worker] 已有调度进程在运行（worker.lock 被占用），本进程跳过调度")
        return
    settings = get_settings()
    if install_signal_handlers:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
    db = SessionLocal()
    recovered = _recover_interrupted_jobs(db)
    if recovered:
        print(f"[worker] 恢复 {recovered} 个中断任务为 queued")
    reconciled = _reconcile_submission_unknown(db)
    if reconciled:
        print(f"[worker] 对账 {reconciled} 个 submission_unknown 任务")
    resumed = _reconcile_comfy_timeout_jobs(db)
    if resumed:
        print(f"[worker] 对账取回 {resumed} 个远端已完成的 comfy_timeout 任务")
    # 统一任务编排层恢复对账（Phase 7）：闭环桥接丢失的孤儿 Task
    try:
        from app.services.task_orchestrator import reconcile_orphan_tasks
        closed_tasks = reconcile_orphan_tasks(db)
        if closed_tasks:
            print(f"[worker] 对账闭环 {closed_tasks} 个孤儿统一任务")
    except Exception as e:  # noqa: BLE001
        print(f"[worker] 统一任务对账失败（不影响主循环）: {e}")
    # 音乐小工具：running 任务无法跨进程续跑，统一置 failed；queued 保留
    try:
        from app.music import service as music_service
        backfilled = music_service.ensure_machine_backfill(db)
        if backfilled:
            print(f"[worker] 音乐历史回填 machine_id：{backfilled} 条")
        music_recovered = music_service.recover_interrupted(db)
        if music_recovered:
            print(f"[worker] 音乐任务恢复：{music_recovered} 个中断任务置为 failed")
    except Exception as e:  # noqa: BLE001
        print(f"[worker] 音乐任务恢复失败（不影响主循环）: {e}")
    # MV 小工具：执行中的任务无法跨进程续跑，统一置 failed（等待确认的保持原状）
    try:
        from app.mv import service as mv_service

        mv_recovered = mv_service.recover_interrupted(db)
        if mv_recovered:
            print(f"[worker] MV 任务恢复：{mv_recovered} 个中断任务置为 failed")
    except Exception as e:  # noqa: BLE001
        print(f"[worker] MV 任务恢复失败（不影响主循环）: {e}")
    # MV 小工具：清理超过 24 小时未提交的临时上传 / 切片目录
    try:
        from app.mv import audio_jobs
        from app.mv import media as mv_media

        removed = mv_media.cleanup_orphan_uploads(
            protect=audio_jobs.protected_upload_names(db)
        )
        if removed:
            print(f"[worker] MV 临时上传孤儿清理：{removed} 项")
    except Exception as e:  # noqa: BLE001
        print(f"[worker] MV 临时上传清理失败（不影响主循环）: {e}")
    db.close()
    # Phase B B5：启动对账后先跑一次 agent-resume 兜底扫描（补回重启期间丢失的标记）
    resume_thread = None
    resume_stop = None
    try:
        from app.services import agent_resume

        if bool(getattr(settings, "agent_resume_enabled", True)):
            agent_resume.sweep(SessionLocal)
    except Exception as e:  # noqa: BLE001 - 恢复扫描失败不能阻止 Worker 启动
        print(f"[worker] agent-resume 启动扫描失败（不影响调度）: {e}")
    # 启动 ComfyUI 实例健康心跳（熔断机制后台探测，幂等）
    comfyui_pool.start_heartbeat()
    _write_heartbeat()
    # Phase B B5：agent-resume 守护线程（2s 认领标记 / 30s 兜底扫描）
    try:
        from app.services import agent_resume as _agent_resume

        started = _agent_resume.start_resume_thread(SessionLocal)
        if started is not None:
            resume_thread, resume_stop = started
            print("[worker] agent-resume 线程已启动")
    except Exception as e:  # noqa: BLE001
        print(f"[worker] agent-resume 线程启动失败（不影响调度）: {e}")
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dlab-worker")
    # 编排型任务独立线程池：不占渲染/LLM 配额，也不进入并发等待门槛，
    # 保证其子任务（如 generate_keyframe）始终能被主循环调度到。
    orch_pool = ThreadPoolExecutor(max_workers=_ORCH_MAX_WORKERS, thread_name_prefix="dlab-orch")
    orch_in_flight: dict = {}
    # future -> job_id 映射：运行期失联回收时据此排除本进程正在执行的任务
    in_flight: dict = {}
    # job_id -> job_type：按类别判断在途配额（LLM 任务与渲染任务分开限流）
    in_flight_type: dict = {}
    last_stall_check = 0.0
    try:
        while _RUNNING:
            _write_heartbeat()
            # 每轮重算并发度（实例配置运行时生效）；线程池按需扩容。
            # 总并发 = 渲染并发（ComfyUI 实例数）+ LLM 独立并发（0 表示解耦关闭）。
            llm_slots = _llm_slots(settings)
            render_slots = _compute_concurrency()
            concurrency = render_slots + llm_slots
            if pool._max_workers != concurrency:
                pool.shutdown(wait=False)
                pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="dlab-worker")
                # 旧线程池的在途任务仍保留在 in_flight，避免被失联回收误判
            # 回收已完成任务
            in_flight = {f: jid for f, jid in in_flight.items() if not f.done()}
            orch_in_flight = {
                f: jid for f, jid in orch_in_flight.items() if not f.done()
            }
            active_ids = set(in_flight.values())
            in_flight_type = {jid: t for jid, t in in_flight_type.items() if jid in active_ids}
            # 类别配额：LLM 任务不占 GPU，与渲染任务各用各的额度
            llm_allowed, other_allowed = _allows_new_job(
                llm_slots=llm_slots,
                render_slots=render_slots,
                active_types=list(in_flight_type.values()),
            )
            db = SessionLocal()
            try:
                # 运行期自愈（节流 30 秒）：LLM 类任务长时间无进展且本进程无执行线程时重新入队
                now_ts = time.monotonic()
                if now_ts - last_stall_check >= 30.0:
                    last_stall_check = now_ts
                    stalled = _recover_stalled_llm_jobs(db, set(in_flight.values()))
                    if stalled:
                        print(f"[worker] 回收 {stalled} 个长时间无进展的 LLM 任务为 queued")
                    resumed = _reconcile_comfy_timeout_jobs(db)
                    if resumed:
                        print(f"[worker] 对账取回 {resumed} 个远端已完成的 comfy_timeout 任务")
                orch_allowed = len(orch_in_flight) < _ORCH_MAX_WORKERS
                job = _next_job(
                    db,
                    llm_allowed=llm_allowed,
                    other_allowed=other_allowed,
                    orch_allowed=orch_allowed,
                    exclude_ids=active_ids | set(orch_in_flight.values()),
                )
                # 优先级：主业务 queued > MV 工作单元 > 音乐 queued。
                # MV 全局同时只允许 1 个工作单元（关键帧任务 mv_ / 视频段 mvs_）。
                # 为什么 MV 优先于音乐：MV 是「关键帧 → 人工确认 → 逐段视频 → 拼接」的
                # 多阶段长链路，提前推进可缩短用户等待；音乐是单次生成即结束，
                # 延后执行对整体体验影响更小。
                mv_task = None
                mv_subtask = None
                music_task = None
                if job is None:
                    mv_busy = any(
                        str(jid).startswith(("mv_", "mvs_")) for jid in in_flight.values()
                    )
                    if not mv_busy:
                        try:
                            from app.mv import service as _mv_service

                            mv_task = _mv_service.claim_next_task(db)
                            if mv_task is None:
                                mv_subtask = _mv_service.claim_next_subtask(db)
                        except Exception as _mve:  # noqa: BLE001
                            print(f"[worker] MV 任务认领失败（不影响主循环）: {type(_mve).__name__}: {_mve}")
                    if mv_task is None and mv_subtask is None:
                        try:
                            from app.music import service as _music_service
                            music_task = _music_service.claim_next_task(db)
                        except Exception as _me:  # noqa: BLE001
                            print(f"[worker] 音乐任务认领失败（不影响主循环）: {type(_me).__name__}: {_me}")
            finally:
                db.close()
            if job is None and mv_task is None and mv_subtask is None and music_task is None:
                if once:
                    break
                time.sleep(settings.worker_poll_interval_seconds)
                continue
            if mv_task is not None:
                _mv_stage = "拼接" if mv_task.status == "concatenating" else "关键帧"
                print(f"[worker] 调度 MV 任务 {mv_task.id}（{_mv_stage}），并发={concurrency}，在途={len(in_flight)}")
                fut = pool.submit(_execute_mv_task, mv_task.id)
                in_flight[fut] = mv_task.id
            elif mv_subtask is not None:
                print(
                    f"[worker] 调度 MV 任务 {mv_subtask[0].id}（视频段 {mv_subtask[1].id}），"
                    f"并发={concurrency}，在途={len(in_flight)}"
                )
                fut = pool.submit(_execute_mv_subtask, mv_subtask[0].id, mv_subtask[1].id)
                in_flight[fut] = mv_subtask[1].id
            elif music_task is not None:
                print(f"[worker] 调度音乐任务 {music_task.id}，并发={concurrency}，在途={len(in_flight)}")
                fut = pool.submit(_execute_music_task, music_task.id)
                in_flight[fut] = music_task.id
            elif job.job_type in _ORCHESTRATION_JOB_TYPES:
                print(
                    f"[worker] 调度编排任务 {job.id} ({job.job_type})，并发={concurrency}，在途={len(in_flight)}"
                )
                fut = orch_pool.submit(_execute_job, job.id, job.job_type)
                orch_in_flight[fut] = job.id
                if once:
                    fut.result()
                    break
                continue
            else:
                print(f"[worker] 调度任务 {job.id} ({job.job_type})，并发={concurrency}，在途={len(in_flight)}")
                fut = pool.submit(_execute_job, job.id, job.job_type)
                in_flight[fut] = job.id
                in_flight_type[job.id] = job.job_type
            if once:
                # 测试模式：等待该任务完成后结束（保持旧串行语义）
                fut.result()
                break
            # 并发已满时等待任一任务完成再继续取任务，避免任务在内存中堆积。
            # 注意：该等待段可能持续数分钟（视频生成耗时），必须在此继续执行周期性对账，
            # 否则只要有一个任务在跑，comfy_timeout/comfy_unreachable 任务的取回就会停摆。
            while len(in_flight) >= concurrency and _RUNNING:
                time.sleep(0.2)
                _write_heartbeat()
                in_flight = {f: jid for f, jid in in_flight.items() if not f.done()}
                now_ts = time.monotonic()
                if now_ts - last_stall_check >= 30.0:
                    last_stall_check = now_ts
                    db2 = SessionLocal()
                    try:
                        resumed = _reconcile_comfy_timeout_jobs(db2)
                        if resumed:
                            print(f"[worker] 对账取回 {resumed} 个远端已完成的 comfy_timeout 任务")
                    except Exception as _re:
                        print(f"[worker] 等待期对账异常: {type(_re).__name__}: {_re}")
                    finally:
                        db2.close()
        # 优雅停止：等待在途任务完成，但必须有界。
        #
        # 实测事故（2026-11-20）：重启 worker 时 systemd 发 SIGTERM，旧实现这里
        # 用 ``f.result()`` 无限等待在途的 script_agent 任务。该任务正阻塞在 LLM
        # 流式调用上（单次实测 100s+），systemd 等满 TimeoutStopSec 后发 SIGKILL。
        # 进程被强杀 → 数据库里任务仍是 running → 下次启动 _recover_interrupted_jobs
        # 把它重置为 queued → 整个解析从头再跑一遍。用户看到的就是「同一个任务
        # 跑了 3 次、耗时 776s」，实际 32% 是重复劳动的浪费。
        #
        # 修正：收到停止信号后先给在途任务发协作式取消信号（job_cancel 会通过
        # DB 轮询 + 掐断 socket 让 LLM 调用尽快返回），再按有界超时等待。
        # 超时仍未结束就不再等——让进程干净退出，未完成任务由下次启动的
        # stall 回收逻辑接管，而不是阻塞到被 SIGKILL。
        _grace = float(getattr(settings, "worker_shutdown_grace_seconds", 20.0) or 20.0)
        all_in_flight = {**in_flight, **orch_in_flight}
        if all_in_flight:
            from app.services import job_cancel
            for jid in list(all_in_flight.values()):
                try:
                    job_cancel.request(jid)
                except Exception:  # noqa: BLE001
                    pass
            print(f"[worker] 正在等待 {len(all_in_flight)} 个在途任务退出（上限 {_grace:.0f}s）")
            _deadline = time.monotonic() + _grace
            for f, jid in list(all_in_flight.items()):
                _left = max(0.0, _deadline - time.monotonic())
                try:
                    f.result(timeout=_left)
                except FutureTimeout:
                    print(f"[worker] 任务 {jid} 超过 {_grace:.0f}s 未退出，放弃等待（下次启动按 stall 规则接管）")
                except Exception as e:  # noqa: BLE001
                    print(f"[worker] 任务线程异常: {e}")
    finally:
        if resume_stop is not None:
            resume_stop.set()
        if resume_thread is not None:
            resume_thread.join(timeout=5)
        pool.shutdown(wait=False)
        orch_pool.shutdown(wait=False)
        release_worker_lock()
    print("[worker] 停止")


if __name__ == "__main__":
    run_worker()
