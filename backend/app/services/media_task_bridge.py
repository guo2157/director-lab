'''媒体任务桥（MC3）：把音乐 / MV 任务挂到统一 Task / TaskStage 上。

依据 docs/agent-media/media-chat-plan.md §8 MC3 与决策：
- P9：TaskStage 通过 ref_type / ref_id 挂媒体任务（音乐 / MV 不走 Job 流水线）
- P15：媒体任务需要 queue_position / eta_seconds 供任务卡片展示
- P16：前端按 started_at + eta_seconds 估算进度，不自行累加耗时
- P29：媒体任务可能不归属项目，Task.project_id 允许为空

职责边界：
- 只做「媒体任务状态 → 统一 TaskStage 状态」的确定性映射，不改媒体任务自身状态机
- 只 flush 不 commit，由媒体执行器在同一事务内提交
- 桥接异常由 safe_* 包装吞掉：生成不能因为任务卡片同步失败而失败
'''
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.music import MusicTask
from app.models.mv import MvSegment, MvTask
from app.models.task import Task, TaskStage
from app.services import task_orchestrator as orch
from app.services.session_artifacts import (
    build_music_artifact,
    build_mv_assets_artifact,
    build_mv_keyframes_artifact,
    build_mv_output_artifact,
    write_artifact_message,
)

logger = logging.getLogger(__name__)

REF_MUSIC = 'music_task'
REF_MV = 'mv_task'

# failed 不算终态：编排层允许 failed 阶段重试回 running（重新生成关键帧 / 重试失败分段）
_TERMINAL_STAGE_STATUS = ('succeeded', 'cancelled', 'skipped')

_MUSIC_STAGE_STATUS = {
    'queued': 'pending',
    'running': 'running',
    'succeeded': 'succeeded',
    'failed': 'failed',
}

_MV_STAGE_STATUS = {
    'queued': 'pending',
    'generating_assets': 'running',
    'generating_keyframes': 'running',
    'awaiting_keyframe_confirmation': 'running',
    'generating_segments': 'running',
    'concatenating': 'running',
    'succeeded': 'succeeded',
    'failed': 'failed',
}

_MUSIC_MESSAGE = {
    'queued': '已进入音乐队列，等待执行',
    'running': '正在生成音乐',
    'succeeded': '音乐生成完成',
    'failed': '音乐生成失败',
}

_MV_MESSAGE = {
    'queued': '已进入 MV 队列，等待执行',
    'generating_assets': '正在生成形象资产（角色/场景/道具）',
    'generating_keyframes': '正在生成关键帧',
    'awaiting_keyframe_confirmation': '关键帧待确认',
    'generating_segments': '正在生成分段视频',
    'concatenating': '正在拼接成片',
    'succeeded': 'MV 生成完成',
    'failed': 'MV 生成失败',
}


def _utcnow() -> datetime:
    '''UTC 无时区时间：与媒体任务的 started_at / finished_at 口径一致。'''
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _progress_pct(value) -> int:
    '''媒体任务进度（0-1 浮点）→ 阶段进度（0-100 整数）。'''
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0
    if num <= 1.0:
        num *= 100.0
    return max(0, min(100, int(round(num))))


def _emit_artifact(
    db: Session, task: Task, artifacts: list[dict], content: str, source: str
) -> str | None:
    '''写媒体产物消息（P29：project_id 传空、不参与批量合并；P24：靠 ref_id 去重）。

    会话已删除或已归档时 write_artifact_message 内部静默跳过，只保留 Task 状态。
    '''
    if not task.session_id or not artifacts:
        return None
    return write_artifact_message(
        db,
        session_id=task.session_id,
        project_id=None,
        content=content,
        artifacts=artifacts,
        job_id=None,
        source=source,
        task_id=task.id,
    )


def _stages_of(db: Session, ref_type: str, ref_id: str) -> list[TaskStage]:
    '''媒体任务挂载的阶段（通常 1 条；历史数据可能多条）。'''
    if not ref_id:
        return []
    return (
        db.query(TaskStage)
        .filter(TaskStage.ref_type == ref_type, TaskStage.ref_id == ref_id)
        .all()
    )


def attach_media_stage(
    db: Session,
    *,
    task: Task,
    ref_type: str,
    ref_id: str,
    stage_key: str,
    stage_name: str,
    agent_name: str | None = None,
) -> TaskStage | None:
    '''把媒体任务挂为统一 Task 的阶段（幂等：同一 ref 已挂过返回已有阶段）。'''
    if not ref_id:
        return None
    existing = (
        db.query(TaskStage)
        .filter(
            TaskStage.task_id == task.id,
            TaskStage.ref_type == ref_type,
            TaskStage.ref_id == ref_id,
        )
        .first()
    )
    if existing is not None:
        return existing
    stage = orch.add_stage(
        db, task, stage_key=stage_key, stage_name=stage_name, agent_name=agent_name
    )
    stage.ref_type = ref_type
    stage.ref_id = ref_id
    # 阶段保持 pending：媒体任务还在队列里时卡片应显示「排队中」（配 queue_position），
    # 真正开始执行后由 _sync_stage 的 running 分支启动阶段
    db.flush()
    return stage


def ensure_media_task(
    db: Session,
    *,
    session_id: str | None,
    task_type: str,
    title: str,
    ref_type: str,
    ref_id: str,
    stage_key: str,
    stage_name: str,
    project_id: str | None = None,
    message_id: str | None = None,
) -> Task | None:
    '''确保媒体任务有宿主统一 Task 与阶段（幂等）。

    媒体提交入口没有统一 Task 时先用本函数建 Task + 阶段，再交给执行器推进；
    已有 Task 时直接复用，不重复建。
    '''
    if not ref_id:
        return None
    stage = (
        db.query(TaskStage)
        .filter(TaskStage.ref_type == ref_type, TaskStage.ref_id == ref_id)
        .order_by(TaskStage.created_at.desc())
        .first()
    )
    if stage is not None:
        task = db.get(Task, stage.task_id)
        if task is not None:
            return task
    task = orch.create_task(
        db,
        session_id=session_id,
        task_type=task_type,
        title=title,
        project_id=project_id,
        message_id=message_id,
    )
    attach_media_stage(
        db,
        task=task,
        ref_type=ref_type,
        ref_id=ref_id,
        stage_key=stage_key,
        stage_name=stage_name,
    )
    return task


def _sync_stage(
    db: Session,
    task: Task,
    stage: TaskStage,
    *,
    stage_status: str,
    progress: int,
    step: str,
    message: str,
) -> None:
    '''把一次媒体状态映射写到阶段与任务上（幂等，终态阶段不再改写）。'''
    if stage.status in _TERMINAL_STAGE_STATUS:
        return
    if stage_status == 'running':
        if task.status in ('failed', 'cancelled'):
            # 媒体任务重试（音乐 retry / MV 重生成关键帧）：统一任务必须回到 running，
            # 否则编排层的 failed 是终态，卡片会永远停在失败
            task.status = 'running'
            task.error_code = None
            task.error_msg = None
            db.flush()
        if stage.status in ('pending', 'failed'):
            # failed → running 是编排层允许的重试路径（重新生成关键帧 / 重试失败分段）
            orch.start_stage(db, task, stage)
        # 进度只增不减（P16）：重生成把媒体侧进度归零时，卡片不跟着倒退
        progress = max(progress, stage.progress)
        if progress != stage.progress:
            orch.update_stage_progress(db, task, stage, progress)
        if message and task.current_message != message:
            orch.set_task_step(db, task, step=step or 'running', message=message)
        return
    if stage_status in ('succeeded', 'failed'):
        # 编排层只允许 failed → running → 终态；媒体重试后的阶段必须能重新收敛
        if stage.status in ('pending', 'failed'):
            orch.start_stage(db, task, stage)
        orch.finish_stage(
            db, task, stage, stage_status, result={'media': step, 'progress': progress}
        )


def _maybe_complete(db: Session, task: Task, summary: str) -> bool:
    '''全部阶段终态且无失败时闭环任务（复用编排层完成语义）。'''
    if task.status in ('completed', 'failed', 'cancelled'):
        return False
    stages = db.query(TaskStage).filter(TaskStage.task_id == task.id).all()
    if not stages:
        return False
    if any(s.status not in _TERMINAL_STAGE_STATUS for s in stages):
        return False
    if any(s.status in ('failed', 'cancelled') for s in stages):
        return False
    return orch.complete_task(db, task, summary=summary)


def _fail_unified_task(db: Session, task: Task, code: str, message: str) -> bool:
    '''媒体任务失败时把宿主统一 Task 收敛为 failed（终态任务跳过）。'''
    if task.status in ('completed', 'failed', 'cancelled'):
        return False
    return orch.fail_task(
        db, task, error_code=code or 'media_failed', error_msg=message or '媒体任务失败'
    )


def _maybe_offer_mv_chain(db: Session, music: MusicTask) -> bool:
    '''MC6 串联：歌曲成功且写歌时说过『再做 MV』时发 mv_chain_offer 卡。

    意向用后即清，重复调用不会重复发卡；异常只记日志，不影响音乐任务本身。
    '''
    if (getattr(music, 'status', '') or '') != 'succeeded':
        return False
    session_id = str(getattr(music, 'session_id', '') or '')
    if not session_id:
        return False
    try:
        from app.services.chat import music_handler

        return bool(music_handler.offer_mv_chain(db, session_id, music))
    except Exception:  # noqa: BLE001 串联发卡失败不得影响音乐任务状态同步
        logger.exception('MV 串联发卡失败：%s', getattr(music, 'id', ''))
        return False


def sync_music_task(db: Session, music: MusicTask) -> int:
    '''按音乐任务当前状态同步宿主阶段（幂等；返回同步的阶段数）。'''
    # MC6：串联发卡放在阶段查询之前——页面发起的任务没有统一阶段也能发卡
    _maybe_offer_mv_chain(db, music)
    stages = _stages_of(db, REF_MUSIC, getattr(music, 'id', ''))
    if not stages:
        return 0
    raw_status = music.status or ''
    stage_status = _MUSIC_STAGE_STATUS.get(raw_status)
    if stage_status is None:
        return 0
    progress = _progress_pct(music.progress)
    message = _MUSIC_MESSAGE.get(raw_status, '')
    synced = 0
    for stage in stages:
        task = db.get(Task, stage.task_id)
        if task is None:
            continue
        _sync_stage(
            db, task, stage,
            stage_status=stage_status, progress=progress, step=raw_status, message=message,
        )
        if stage_status == 'succeeded':
            summary = '音乐生成完成：%s' % (music.title or music.id)
            artifact = build_music_artifact(music)
            if artifact is not None:
                _emit_artifact(db, task, [artifact], summary, 'music')
            _maybe_complete(db, task, summary)
        elif stage_status == 'failed':
            _fail_unified_task(
                db, task, music.error_code or 'music_failed',
                music.error_message or '音乐生成失败',
            )
        synced += 1
    return synced


def _mv_segment_stats(db: Session, mv_id: str) -> tuple[int, int, int]:
    '''MV 分段统计：(总数, 成功数, 失败数)。'''
    rows = db.query(MvSegment.status).filter(MvSegment.task_id == mv_id).all()
    total = len(rows)
    done = sum(1 for (s,) in rows if s == 'succeeded')
    failed = sum(1 for (s,) in rows if s == 'failed')
    return total, done, failed


def sync_mv_task(db: Session, mv: MvTask) -> int:
    '''按 MV 任务当前状态同步宿主阶段（含分段聚合进度）。'''
    stages = _stages_of(db, REF_MV, getattr(mv, 'id', ''))
    if not stages:
        return 0
    raw_status = mv.status or ''
    stage_status = _MV_STAGE_STATUS.get(raw_status)
    if stage_status is None:
        return 0
    progress = _progress_pct(mv.progress)
    message = _MV_MESSAGE.get(raw_status, '')
    total, done, failed = _mv_segment_stats(db, mv.id)
    if raw_status == 'generating_segments' and total:
        message = '正在生成分段视频（%d/%d）' % (done, total)
        progress = max(progress, _progress_pct(done / total))
    if failed and raw_status != 'failed':
        message = '%s（%d 个分段失败）' % (message, failed)
    synced = 0
    for stage in stages:
        task = db.get(Task, stage.task_id)
        if task is None:
            continue
        _sync_stage(
            db, task, stage,
            stage_status=stage_status, progress=progress, step=raw_status, message=message,
        )
        if raw_status == 'generating_keyframes':
            # 形象资产已全部生成：以高清大图回显到对话（与关键帧同一产物机制）
            assets = build_mv_assets_artifact(db, mv)
            if assets is not None:
                _emit_artifact(
                    db, task, [assets], 'MV 形象资产已生成，角色/场景/道具将用于关键帧', 'mv',
                )
        if raw_status == 'awaiting_keyframe_confirmation':
            keyframes = build_mv_keyframes_artifact(db, mv)
            if keyframes is not None:
                _emit_artifact(
                    db, task, [keyframes],
                    'MV 关键帧已生成，确认后继续生成分段视频', 'mv',
                )
        if stage_status == 'succeeded':
            output = build_mv_output_artifact(mv)
            if output is not None:
                _emit_artifact(db, task, [output], 'MV 生成完成', 'mv')
            _maybe_complete(db, task, 'MV 生成完成')
        elif stage_status == 'failed':
            _fail_unified_task(
                db, task, mv.error_code or 'mv_failed',
                mv.error_message or 'MV 生成失败',
            )
        synced += 1
    return synced


def sync_mv_segment(db: Session, segment: MvSegment) -> int:
    '''分段状态推进：刷新所属 MV 任务挂载的阶段（分段不单独建阶段）。'''
    if segment is None or not segment.task_id:
        return 0
    mv = db.get(MvTask, segment.task_id)
    if mv is None:
        return 0
    return sync_mv_task(db, mv)


def _safe(db: Session, func, target, label: str) -> int:
    '''在 savepoint 内执行同步并提交：桥接失败只回滚桥接写入，不影响媒体任务本身。'''
    if target is None:
        return 0
    try:
        with db.begin_nested():
            synced = func(db, target)
        db.commit()
        return synced
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception('媒体任务桥同步失败：%s %s', label, getattr(target, 'id', ''))
        return 0


def safe_sync_music_task(db: Session, music: MusicTask) -> int:
    return _safe(db, sync_music_task, music, 'music')


def safe_sync_mv_task(db: Session, mv: MvTask) -> int:
    return _safe(db, sync_mv_task, mv, 'mv')


def safe_sync_mv_segment(db: Session, segment: MvSegment) -> int:
    return _safe(db, sync_mv_segment, segment, 'mv_segment')


def _run_hook(db: Session, worker, key: str, label: str) -> int:
    '''执行器钩子入口：独立 savepoint + 提交，任何异常都不向媒体任务外抛。'''
    if not key:
        return 0
    try:
        with db.begin_nested():
            synced = worker(db, key)
        db.commit()
        return synced
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception('媒体任务桥钩子失败：%s %s', label, key)
        return 0


def _hook_music(db: Session, task_id: str) -> int:
    task = db.get(MusicTask, task_id)
    if task is None:
        return 0
    return sync_music_task(db, task)


def _hook_mv(db: Session, task_id: str) -> int:
    task = db.get(MvTask, task_id)
    if task is None:
        return 0
    return sync_mv_task(db, task)


def _hook_mv_segment(db: Session, segment_id: str) -> int:
    seg = db.get(MvSegment, segment_id)
    if seg is None:
        return 0
    return sync_mv_segment(db, seg)


def on_music_status(db: Session, task_id: str) -> int:
    '''音乐执行器钩子（计划 §5.3）：状态变化后同步统一 Task 阶段。'''
    return _run_hook(db, _hook_music, task_id, 'music')


def on_mv_status(db: Session, task_id: str) -> int:
    '''MV 服务钩子（计划 §5.3）：主任务状态变化后同步统一 Task 阶段。'''
    return _run_hook(db, _hook_mv, task_id, 'mv')


def on_mv_segment_status(db: Session, segment_id: str) -> int:
    '''MV 服务钩子（计划 §5.3）：分段状态变化后刷新所属主任务的阶段进度。'''
    return _run_hook(db, _hook_mv_segment, segment_id, 'mv_segment')


# worker 主循环先跑短剧 Job，队列空才认领 MV / 音乐（P15）；无历史样本时按该值保守估算
_DEFAULT_PIPELINE_JOB_SECONDS = 60.0


def _pipeline_queue_drain_seconds(db: Session) -> float:
    '''短剧 Job 队列排空所需秒数（P15）。

    worker 的领取顺序是「主业务 queued > MV > 音乐」，短剧还有排队任务时
    媒体任务根本不会被认领，所以预计开始时间必须先加上这段等待。
    队列里包含 running：正在跑的那条同样占着 worker。
    '''
    from app.models.production import Job

    pending = (
        db.query(Job.id)
        .filter(Job.status.in_(('queued', 'running')))
        .count()
    )
    if not pending:
        return 0.0
    rows = (
        db.query(Job.started_at, Job.finished_at)
        .filter(
            Job.status == 'succeeded',
            Job.started_at.isnot(None),
            Job.finished_at.isnot(None),
        )
        .order_by(Job.finished_at.desc())
        .limit(20)
        .all()
    )
    spans = [
        (fin - sta).total_seconds()
        for sta, fin in rows
        if sta is not None and fin is not None and fin >= sta
    ]
    per_job = sum(spans) / len(spans) if spans else _DEFAULT_PIPELINE_JOB_SECONDS
    return per_job * pending


def queue_position(db: Session, ref_type: str, ref_id: str) -> int | None:
    '''媒体任务在同类队列中的位置（1 起；非排队状态返回 None）。'''
    if ref_type == REF_MUSIC:
        model = MusicTask
    elif ref_type == REF_MV:
        model = MvTask
    else:
        return None
    if not ref_id:
        return None
    row = db.get(model, ref_id)
    if row is None or row.status != 'queued' or row.created_at is None:
        return None
    # 位次在 Python 侧比较：SQLite 的 created_at 由 CURRENT_TIMESTAMP 写入（秒精度），
    # 与带微秒的绑定参数做 SQL 小于比较时会把任务自己算进队列，位次整体偏大 1
    rows = db.query(model.id, model.created_at).filter(model.status == 'queued').all()
    ordered = sorted(rows, key=lambda r: (r[1] or row.created_at, r[0]))
    for idx, (rid, _created) in enumerate(ordered, start=1):
        if rid == row.id:
            return idx
    return None


def _average_duration(db: Session, ref_type: str) -> float | None:
    '''同类任务最近 20 条成功样本的平均耗时（秒）；样本不足返回 None。'''
    if ref_type == REF_MUSIC:
        model = MusicTask
    elif ref_type == REF_MV:
        model = MvTask
    else:
        return None
    rows = (
        db.query(model.started_at, model.finished_at)
        .filter(
            model.status == 'succeeded',
            model.started_at.isnot(None),
            model.finished_at.isnot(None),
        )
        .order_by(model.finished_at.desc())
        .limit(20)
        .all()
    )
    spans = [
        (fin - sta).total_seconds()
        for sta, fin in rows
        if sta is not None and fin is not None and fin >= sta
    ]
    if not spans:
        return None
    return sum(spans) / len(spans)


def eta_seconds(db: Session, ref_type: str, ref_id: str) -> int | None:
    '''预计剩余秒数（P15 / P16）：排队按轮次估算，执行中按历史均值扣除已用时间。'''
    if ref_type == REF_MUSIC:
        model = MusicTask
    elif ref_type == REF_MV:
        model = MvTask
    else:
        return None
    if not ref_id:
        return None
    row = db.get(model, ref_id)
    if row is None:
        return None
    if row.status in ('succeeded', 'failed'):
        return 0
    avg = _average_duration(db, ref_type)
    if avg is None:
        return None
    if row.status == 'queued':
        pos = queue_position(db, ref_type, ref_id) or 1
        # P15：同类排队轮次 + 短剧队列排空时间
        return int(max(0.0, avg * pos + _pipeline_queue_drain_seconds(db)))
    started = row.started_at
    if started is None:
        return int(max(0.0, avg))
    elapsed = (_utcnow() - started).total_seconds()
    return int(max(0.0, avg - elapsed))
