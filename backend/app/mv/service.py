"""MV 业务服务：任务创建、历史规则、状态机、文件清理。

事务纪律（docs/music/MV模块开发确认文档.md §4.2）：
- 本文件只做短事务；ComfyUI / FFmpeg / 网络调用在 executor 中于事务外执行；
- 不写 Job / Workflow / Asset / 审核表，MV 使用独立表。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, object_session

from app.core.config import get_settings, stored_path
from app.core.machine import get_machine_id
from app.models import ids
from app.models.music import MusicTask
from app.models.mv import MvAsset, MvSegment, MvTask
from app.music.service import check_sensitive
from app.mv import media as mv_media
from app.mv import progress as mv_progress
from app.mv import references as mv_refs
from app.services.errors import biz_error

TASK_STATUS_LABELS = {
    "queued": "排队中",
    "generating_assets": "生成形象资产",
    "generating_keyframes": "生成关键帧",
    "awaiting_keyframe_confirmation": "待确认关键帧",
    "awaiting_master_confirmation": "待确认数字人母版",
    "generating_segments": "生成分段视频",
    "awaiting_storyboard_review": "待确认分镜",
    "concatenating": "拼接成片",
    "succeeded": "已完成",
    "failed": "失败",
}

SEGMENT_STATUS_LABELS = {
    "pending": "排队中",
    "generating_keyframe": "生成关键帧",
    "keyframe_ready": "关键帧就绪",
    "generating_video": "生成视频",
    "succeeded": "已完成",
    "failed": "失败",
}

# 进行中状态：不可删除、不可被同指纹覆盖、是否可取消的判断依据
ACTIVE_TASK_STATUSES = (
    "queued",
    "generating_assets",
    "generating_keyframes",
    "awaiting_keyframe_confirmation",
    "awaiting_master_confirmation",
    "generating_segments",
    "awaiting_storyboard_review",
    "concatenating",
)
NON_DELETABLE_TASK_STATUSES = (
    "queued",
    "generating_assets",
    "generating_keyframes",
    "generating_segments",
    "concatenating",
)
EVICTABLE_TASK_STATUSES = ("succeeded", "failed")
# 参与排队位次统计的状态；awaiting_keyframe_confirmation 在等用户操作，不计入排队
QUEUE_TASK_STATUSES = (
    "queued",
    "generating_assets",
    "generating_keyframes",
    "generating_segments",
    "concatenating",
)

# H3 合法帧数：fps=24、length 124–362、步长 17；15s 档位取 362 帧
# 统一以 media 模块为唯一来源，避免切片时长与帧数档位漂移
MIN_SEGMENT_FRAMES = mv_media.MIN_SEGMENT_FRAMES
MAX_SEGMENT_FRAMES = mv_media.MAX_SEGMENT_FRAMES
SEGMENT_SECONDS = mv_media.SEGMENT_SECONDS
SEGMENT_FRAMES = mv_media.SEGMENT_FRAMES

_TASK_TRANSITIONS = {
    "queued": {"generating_assets", "generating_keyframes", "generating_segments", "failed"},
    "generating_assets": {"generating_keyframes", "failed"},
    "generating_keyframes": {
        "awaiting_keyframe_confirmation",
        "awaiting_master_confirmation",
        "generating_segments",
        "failed",
    },
    "awaiting_keyframe_confirmation": {"generating_keyframes", "generating_segments", "failed"},
    # 数字人口播母版审核：确认 → 分段视频；重生成 → 回关键帧阶段
    "awaiting_master_confirmation": {"generating_keyframes", "generating_segments", "failed"},
    # 数字人口播有分镜时：分段视频全部成功 → 停在待确认分镜，用户确认后才合成成片
    "generating_segments": {"awaiting_storyboard_review", "concatenating", "failed"},
    # awaiting_storyboard_review / succeeded → generating_segments：单段重新生成
    "awaiting_storyboard_review": {"generating_segments", "concatenating", "failed"},
    "concatenating": {"succeeded", "failed"},
    # 覆盖重提 / 失败后重生成会回到 queued；单段重新生成回到 generating_segments
    "succeeded": {"queued", "generating_segments"},
    # failed -> concatenating：拼接阶段失败（含 worker 重启中断）后复用已有分段重新拼接
    "failed": {"queued", "generating_assets", "generating_keyframes", "generating_segments", "concatenating"},
}

_SEGMENT_TRANSITIONS = {
    # pending 直接进入视频生成只发生在重试路径（keyframe_path 已保留）
    "pending": {"generating_keyframe", "generating_video", "failed"},
    "generating_keyframe": {"keyframe_ready", "failed"},
    "keyframe_ready": {"generating_video", "pending", "failed"},
    "generating_video": {"succeeded", "failed"},
    "succeeded": {"pending"},
    "failed": {"pending"},
}

ASSET_STATUS_LABELS = {
    "pending": "排队中",
    "generating": "生成中",
    "succeeded": "已完成",
    "failed": "失败",
}

_ASSET_TRANSITIONS = {
    "pending": {"generating", "failed"},
    "generating": {"succeeded", "failed"},
    "succeeded": {"pending"},
    "failed": {"pending", "generating"},
}


def _now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat().replace("+00:00", "Z")


def _mv_root() -> Path:
    return Path(get_settings().media_dir) / "mv"


def task_dir(task_id: str) -> Path:
    return _mv_root() / task_id


def _safe_media_path(stored: str | None) -> Path | None:
    """把落库路径解析为可删除的绝对路径，并限制在 media_dir 内。"""
    if not stored:
        return None
    media_root = get_settings().media_dir.resolve()
    path = Path(stored_path(stored)).resolve()
    try:
        path.relative_to(media_root)
    except ValueError:
        return None
    return path


def reference_paths(task: MvTask) -> list[str]:
    try:
        raw = json.loads(task.reference_paths or "[]")
    except ValueError:
        return []
    return [str(p) for p in raw] if isinstance(raw, list) else []


def task_manifest(task: MvTask) -> list[dict]:
    """参考图角色清单：显式清单优先；旧任务（无清单）按张数推断历史语义。"""
    manifest = mv_refs.parse_manifest(task.reference_manifest)
    if manifest:
        return manifest
    try:
        return mv_refs.legacy_manifest(reference_paths(task))
    except Exception:  # noqa: BLE001 - 历史脏数据（>2 张且无清单）不阻断任务读取
        return []


def build_fingerprint(
    *, machine_id: str, audio_hash: str, reference_hash: str, theme: str, lyrics: str = "",
    expression_style: str = "natural", aspect_ratio: str | None = None,
    manifest_roles: list[str] | None = None, appearance: str = "",
) -> str:
    parts = [machine_id, audio_hash, reference_hash, theme.strip()]
    if expression_style != "natural":
        parts.append(f"expression:{expression_style}")
    # 无歌词时保持旧指纹算法，避免历史记录失去同内容复用；有歌词时歌词参与去重。
    lyrics_text = (lyrics or "").strip()
    if lyrics_text:
        parts.append(lyrics_text)
    # 画幅与参考图角色同样改变产物：非默认画幅 / 显式角色清单才追加，保证旧任务指纹不变
    if aspect_ratio and aspect_ratio != "16:9":
        parts.append(f"aspect:{aspect_ratio}")
    if manifest_roles:
        parts.append("roles:" + ",".join(manifest_roles))
    # 数字人档案外观描述改变生成约束：仅非空时追加，旧任务指纹保持不变
    appearance_text = (appearance or "").strip()
    if appearance_text:
        parts.append(f"appearance:{appearance_text}")
    raw = "\x00".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_reference_hash(hashes: list[str]) -> str:
    return hashlib.sha256("\x00".join(sorted(h.strip() for h in hashes if h)).encode("utf-8")).hexdigest()


def status_label(status: str) -> str:
    return TASK_STATUS_LABELS.get(status, status)


def segment_status_label(status: str) -> str:
    return SEGMENT_STATUS_LABELS.get(status, status)


def is_active(status: str) -> bool:
    return status in ACTIVE_TASK_STATUSES


def serialize_segment(seg: MvSegment, task_type: str = "mv") -> dict:
    video_version = None
    if seg.video_path:
        video_file = stored_path(seg.video_path)
        if video_file.is_file():
            video_version = datetime.fromtimestamp(video_file.stat().st_mtime, UTC).isoformat()
    return {
        "id": seg.id,
        "video_updated_at": video_version,
        "seq": seg.seq,
        "start_ms": seg.start_ms,
        "end_ms": seg.end_ms,
        "target_frames": seg.target_frames,
        "description": seg.description,
        "lyric_text": seg.lyric_text,
        "alignment_estimated": task_type == "sing",
        "status": seg.status,
        "status_label": segment_status_label(seg.status),
        "attempts": seg.attempts,
        "error_code": seg.error_code,
        "error_message": seg.error_message,
        # 段内采样进度（0-100），仅生成中且有 WebSocket 进度事件时非空
        "progress": mv_progress.percent(seg.prompt_id),
        "has_keyframe": bool(seg.keyframe_path),
        "has_video": bool(seg.video_path),
        "keyframe_url": (
            f"/api/mv/tasks/{seg.task_id}/segments/{seg.id}/keyframe"
            if seg.keyframe_path
            else None
        ),
        "video_url": (
            f"/api/mv/tasks/{seg.task_id}/segments/{seg.id}/video"
            if seg.video_path
            else None
        ),
    }


def list_assets(db: Session, task_id: str) -> list[MvAsset]:
    return list(
        db.execute(
            select(MvAsset).where(MvAsset.task_id == task_id).order_by(MvAsset.seq)
        ).scalars()
    )


def serialize_asset(asset: MvAsset) -> dict:
    return {
        "id": asset.id,
        "asset_type": asset.asset_type,
        "name": asset.name,
        "description": asset.description,
        "status": asset.status,
        "status_label": ASSET_STATUS_LABELS.get(asset.status, asset.status),
        "has_image": bool(asset.image_path),
        "image_url": (
            f"/api/mv/tasks/{asset.task_id}/assets/{asset.id}/image"
            if asset.image_path
            else None
        ),
        "error_code": asset.error_code,
        "error_message": asset.error_message,
    }


def queue_position(db: Session | None, task: MvTask) -> int | None:
    """排队位次：同机器下处于排队集合、创建时间更早的任务数 + 1。

    非排队状态返回 None，前端据此决定是否展示位次文案。
    """
    if db is None or task.status not in QUEUE_TASK_STATUSES:
        return None
    ahead = int(
        db.scalar(
            select(func.count())
            .select_from(MvTask)
            .where(
                MvTask.machine_id == task.machine_id,
                MvTask.status.in_(QUEUE_TASK_STATUSES),
                MvTask.created_at < task.created_at,
            )
        )
        or 0
    )
    return ahead + 1


def _display_progress(task: MvTask, segments: list[MvSegment]) -> float:
    """任务总进度：分段阶段按「已完成段数 + 当前段采样进度」细化到 0.3~0.9。

    落库的 ``task.progress`` 只在段与段之间更新（0.3 → 0.9），段内采样期间
    前端看到的是静止值；这里叠加当前段的实时采样百分比，让进度条连续。
    """
    if task.status != "generating_segments" or not segments:
        return task.progress
    total = len(segments)
    if not total:
        return task.progress
    done = sum(1 for seg in segments if seg.status == "succeeded")
    inflight = 0.0
    for seg in segments:
        if seg.status != "generating_video":
            continue
        pct = mv_progress.percent(seg.prompt_id)
        if pct:
            inflight = max(inflight, pct / 100.0)
    return min(0.9, 0.3 + 0.6 * ((done + inflight) / total))


def _master_url(task: MvTask, segments: list[MvSegment]) -> str | None:
    """数字人母版（首个分段的关键帧）访问地址；母版未生成时返回 None。"""
    master = next((seg for seg in segments if seg.keyframe_path), None)
    if master is None:
        return None
    return f"/api/mv/tasks/{task.id}/segments/{master.id}/keyframe"


def serialize_task(
    task: MvTask,
    segments: list[MvSegment] | None = None,
    db: Session | None = None,
) -> dict:
    items = segments if segments is not None else []
    session = db if db is not None else object_session(task)
    return {
        "id": task.id,
        "task_type": task.task_type,
        "aspect_ratio": task.aspect_ratio,
        "audio_ref_enabled": bool(task.audio_ref_enabled),
        "keep_bgm": bool(task.keep_bgm),
        "expression_style": task.expression_style,
        "audio_source": task.audio_source,
        # singer_image_path 目前无上传入口、也无对应的出图路由（无任何写入方），
        # 输出 URL 会是死链，先不导出该字段（原先引用的 _file_url 也从未定义）。
        "music_task_id": task.music_task_id,
        "music_title": task.music_title,
        "audio_duration_ms": task.audio_duration_ms,
        "theme": task.theme,
        "appearance_prompt": task.appearance_prompt or "",
        "lyrics": task.lyrics or "",
        "reference_count": len(reference_paths(task)),
        "reference_urls": [
            f"/api/mv/tasks/{task.id}/references/{index}"
            for index in range(len(reference_paths(task)))
        ],
        "reference_roles": mv_refs.manifest_role_list(task_manifest(task)),
        "input_schema_version": task.input_schema_version or mv_refs.SCHEMA_LEGACY,
        "review_mode": task.review_mode or "auto",
        "can_confirm_master": task.status == "awaiting_master_confirmation",
        "master_url": _master_url(task, items),
        "audio_url": f"/api/mv/tasks/{task.id}/audio" if task.audio_path else None,
        "output_url": f"/api/mv/tasks/{task.id}/output" if task.output_path else None,
        "status": task.status,
        "status_label": status_label(task.status),
        "progress": _display_progress(task, items),
        "segment_count": task.segment_count,
        "segment_seconds": task.segment_seconds,
        "segment_frames": task.segment_frames,
        "error_code": task.error_code,
        "error_message": task.error_message,
        "has_output": bool(task.output_path),
        "output_duration_ms": task.output_duration_ms,
        "can_confirm_keyframes": task.status == "awaiting_keyframe_confirmation",
        "can_confirm_storyboard": task.status == "awaiting_storyboard_review",
        "can_cancel": is_active(task.status),
        "keyframe_regenerate_count": int(task.keyframe_regenerate_count or 0),
        "keyframe_regenerate_limit": int(get_settings().mv_keyframe_max_attempts),
        "queue_position": queue_position(session, task),
        "output_updated_at": _iso(task.updated_at),
        "created_at": _iso(task.created_at),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
        "segments": [serialize_segment(s, task.task_type) for s in items],
        "assets": [serialize_asset(a) for a in list_assets(session, task.id)] if session is not None else [],
    }


def list_segments(db: Session, task_id: str) -> list[MvSegment]:
    return list(
        db.execute(
            select(MvSegment).where(MvSegment.task_id == task_id).order_by(MvSegment.seq)
        ).scalars()
    )


def get_task(db: Session, task_id: str) -> MvTask:
    task = db.get(MvTask, task_id)
    if task is None or task.machine_id != get_machine_id():
        raise biz_error(code="mv_task_not_found", http=404, message="MV 任务不存在")
    return task


def list_tasks(db: Session, *, limit: int | None = None, task_type: str | None = None) -> list[MvTask]:
    settings = get_settings()
    cap = max(1, int(settings.mv_history_limit))
    size = max(1, min(int(limit or cap), cap))
    filters = [MvTask.machine_id == get_machine_id()]
    if task_type is not None:
        if task_type not in {"mv", "digital", "sing"}:
            raise biz_error(code="mv_task_type_invalid", http=422, message="任务类型仅支持 mv / digital / sing")
        filters.append(MvTask.task_type == task_type)
    stmt = (
        select(MvTask)
        .where(*filters)
        .order_by(MvTask.created_at.desc())
        .limit(size)
    )
    return list(db.execute(stmt).scalars().all())


def _find_by_fingerprint(db: Session, machine_id: str, fingerprint: str) -> MvTask | None:
    return db.execute(
        select(MvTask)
        .where(MvTask.machine_id == machine_id, MvTask.fingerprint == fingerprint)
        .order_by(MvTask.created_at)
    ).scalars().first()


def _oldest_evictable(db: Session, machine_id: str) -> MvTask | None:
    """挑覆盖目标：优先淘汰失败记录，其次最旧的已完成记录。

    只按创建时间淘汰会先删掉最早的那条成片，而失败记录和长期卡在
    「待确认关键帧」的记录（不可淘汰）继续占位，用户会以为成片丢了。
    """
    return db.execute(
        select(MvTask)
        .where(
            MvTask.machine_id == machine_id,
            MvTask.status.in_(EVICTABLE_TASK_STATUSES),
        )
        .order_by(
            case((MvTask.status == "failed", 0), else_=1),
            MvTask.created_at,
        )
        .limit(1)
    ).scalars().first()


def remove_task_files(
    task: MvTask,
    segments: list[MvSegment],
    assets: list[MvAsset] | None = None,
) -> None:
    """删除任务名下已落库的音频 / 参考图 / 形象资产 / 关键帧 / 分段视频 / 成片。"""
    stored_paths: list[str | None] = [task.audio_path, task.output_path]
    stored_paths.extend(reference_paths(task))
    for asset in assets or []:
        stored_paths.append(asset.image_path)
    for seg in segments:
        stored_paths.extend([seg.keyframe_path, seg.video_path])
    for stored in stored_paths:
        path = _safe_media_path(stored)
        if path is None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    # 落库路径覆盖不到任务目录下的音频切片（audio/slice_*.wav），整目录删掉避免残留
    media_root = get_settings().media_dir.resolve()
    root = task_dir(task.id).resolve()
    try:
        root.relative_to(media_root)
    except ValueError:
        pass
    else:
        shutil.rmtree(root, ignore_errors=True)


def _delete_task_record(db: Session, task: MvTask) -> None:
    segments = list_segments(db, task.id)
    assets = list_assets(db, task.id)
    remove_task_files(task, segments, assets)
    for seg in segments:
        db.delete(seg)
    db.flush()
    db.delete(task)


def delete_task(db: Session, task_id: str) -> None:
    task = get_task(db, task_id)
    if task.status in NON_DELETABLE_TASK_STATUSES:
        raise biz_error(code="mv_task_busy", http=409, message="任务正在执行中，无法删除")
    _delete_task_record(db, task)
    db.commit()


def _bridge_task(db: Session, task_id: str) -> None:
    '''媒体任务桥（MC3 计划 §5.3）：主任务状态落库后同步统一 Task 阶段。

    页面发起的 MV 任务没有挂 TaskStage，桥接内部直接返回 0；
    桥接异常一律吞掉，不能反过来影响 MV 任务本身。
    '''
    from app.services import media_task_bridge

    try:
        media_task_bridge.on_mv_status(db, task_id)
    except Exception:  # noqa: BLE001 桥接失败不得中断 MV 生成
        pass


def _bridge_segment(db: Session, segment_id: str) -> None:
    '''媒体任务桥（MC3 计划 §5.3）：分段状态落库后刷新所属主任务阶段。'''
    from app.services import media_task_bridge

    try:
        media_task_bridge.on_mv_segment_status(db, segment_id)
    except Exception:  # noqa: BLE001
        pass


def _set_task_status(
    task: MvTask,
    status: str,
    *,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    allowed = _TASK_TRANSITIONS.get(task.status, set())
    if status not in allowed:
        raise biz_error(
            code="mv_invalid_status",
            http=409,
            message=f"任务状态不能从 {task.status} 变为 {status}",
        )
    task.status = status
    task.error_code = error_code
    task.error_message = error_message
    if status in ("generating_assets", "generating_keyframes", "generating_segments", "concatenating"):
        if task.started_at is None:
            task.started_at = _now_naive()
    if status in ("succeeded", "failed"):
        task.finished_at = _now_naive()
    elif status != "failed":
        task.finished_at = None


def _set_segment_status(
    seg: MvSegment,
    status: str,
    *,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    allowed = _SEGMENT_TRANSITIONS.get(seg.status, set())
    if status not in allowed:
        raise biz_error(
            code="mv_invalid_status",
            http=409,
            message=f"分段状态不能从 {seg.status} 变为 {status}",
        )
    seg.status = status
    seg.error_code = error_code
    seg.error_message = error_message
    if status in ("generating_keyframe", "generating_video"):
        seg.started_at = _now_naive()
    if status in ("succeeded", "failed"):
        seg.finished_at = _now_naive()


def _set_asset_status(
    asset: MvAsset,
    status: str,
    *,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    allowed = _ASSET_TRANSITIONS.get(asset.status, set())
    if status not in allowed:
        raise biz_error(
            code="mv_invalid_status",
            http=409,
            message=f"资产状态不能从 {asset.status} 变为 {status}",
        )
    asset.status = status
    asset.error_code = error_code
    asset.error_message = error_message
    if status == "generating":
        asset.started_at = _now_naive()
    if status in ("succeeded", "failed"):
        asset.finished_at = _now_naive()


def start_asset_generation(db: Session, asset: MvAsset) -> None:
    _set_asset_status(asset, "generating")
    db.commit()
    _bridge_task(db, asset.task_id)


def complete_asset(db: Session, asset: MvAsset, image_path: str) -> None:
    _set_asset_status(asset, "succeeded")
    asset.image_path = image_path
    asset.error_code = None
    asset.error_message = None
    db.commit()
    # 单个资产生成完成即桥接一次，统一任务卡片可实时刷新资产缩略图
    _bridge_task(db, asset.task_id)


def fail_asset(
    db: Session,
    asset: MvAsset,
    *,
    error_code: str,
    error_message: str,
) -> None:
    if asset.status == "generating":
        _set_asset_status(asset, "failed", error_code=error_code, error_message=error_message)
    db.commit()


def complete_assets(db: Session, task: MvTask) -> None:
    """全部形象资产生成完成（generating_assets → generating_keyframes）。

    允许无资产（提取被敏感词过滤等兜底场景）：直接进入关键帧，退化为无参考图。
    """
    assets = list_assets(db, task.id)
    if any(a.status != "succeeded" or not a.image_path for a in assets):
        raise biz_error(code="mv_assets_incomplete", http=409, message="形象资产尚未全部生成完成")
    task.progress = 0.05
    _set_task_status(task, "generating_keyframes")
    db.commit()
    _bridge_task(db, task.id)


def fail_assets(
    db: Session,
    task: MvTask,
    *,
    error_code: str,
    error_message: str,
) -> None:
    """形象资产生成失败（generating_assets → failed）。"""
    if task.status == "generating_assets":
        _set_task_status(task, "failed", error_code=error_code, error_message=error_message)
    db.commit()
    _bridge_task(db, task.id)


# ---------------------------------------------------------------------------
# 状态机操作（供 HTTP API 与 worker 复用）
# ---------------------------------------------------------------------------


def claim_next_task(db: Session) -> MvTask | None:
    """worker 在主业务队列为空时调用；全局同时只允许 1 个 MV 工作单元。

    认领 queued（首次）、generating_keyframes（用户「重新生成全部关键帧」后）
    与 concatenating（全部分段成功后的拼接与成片导出）。
    awaiting_keyframe_confirmation / generating_segments 不可在此认领。
    """
    task = (
        db.execute(
            select(MvTask)
            .where(
                MvTask.status.in_(
                    ("queued", "generating_assets", "generating_keyframes", "concatenating")
                )
            )
            .order_by(MvTask.created_at)
            .limit(1)
        )
        .scalars()
        .first()
    )
    if task is None:
        return None
    if task.status == "queued":
        _set_task_status(task, "generating_keyframes" if task.task_type in {"digital", "sing"} else "generating_assets")
        task.progress = 0.05 if task.task_type in {"digital", "sing"} else 0.02
    elif task.status == "generating_assets":
        task.progress = 0.02
    elif task.status == "generating_keyframes":
        task.progress = 0.05
    # concatenating：保留 0.9 进度，不重置
    task.error_code = None
    task.error_message = None
    db.commit()
    _bridge_task(db, task.id)
    return task


def claim_next_subtask(db: Session) -> tuple[MvTask, MvSegment] | None:
    """worker 认领一个待生成视频的分段；全局同时只允许 1 段视频在跑。

    仅处理主任务 `generating_segments`、且分段已有 keyframe_path 的 pending 段；
    同一 MV 任务内按 seq 串行，避免单任务瞬间占满实例池（文档 §5）。
    """
    running = db.execute(
        select(MvSegment.id).where(MvSegment.status == "generating_video").limit(1)
    ).first()
    if running is not None:
        return None
    task = (
        db.execute(
            select(MvTask)
            .where(
                MvTask.status == "generating_segments",
                MvTask.id.in_(
                    select(MvSegment.task_id).where(
                        MvSegment.status.in_(("pending", "keyframe_ready")),
                        MvSegment.keyframe_path.isnot(None),
                    )
                ),
            )
            .order_by(MvTask.created_at)
            .limit(1)
        )
        .scalars()
        .first()
    )
    if task is None:
        return None
    seg = (
        db.execute(
            select(MvSegment)
            .where(
                MvSegment.task_id == task.id,
                MvSegment.status.in_(("pending", "keyframe_ready")),
                MvSegment.keyframe_path.isnot(None),
            )
            .order_by(MvSegment.seq)
            .limit(1)
        )
        .scalars()
        .first()
    )
    if seg is None:
        return None
    _set_segment_status(seg, "generating_video")
    seg.error_code = None
    seg.error_message = None
    db.commit()
    _bridge_segment(db, seg.id)
    return task, seg


def start_segment_keyframe(db: Session, seg: MvSegment) -> None:
    """分段进入关键帧生成（pending → generating_keyframe）。"""
    _set_segment_status(seg, "generating_keyframe")
    db.commit()
    _bridge_segment(db, seg.id)


def complete_segment_keyframe(db: Session, seg: MvSegment, keyframe_path: str) -> None:
    """关键帧落盘成功（generating_keyframe → keyframe_ready）。"""
    _set_segment_status(seg, "keyframe_ready")
    seg.keyframe_path = keyframe_path
    seg.error_code = None
    seg.error_message = None
    db.commit()
    _bridge_segment(db, seg.id)


def fail_keyframe(
    db: Session,
    task: MvTask,
    seg: MvSegment | None,
    *,
    error_code: str,
    error_message: str,
) -> None:
    """关键帧失败：分段与主任务一起置 failed（文档 §2.5：不静默跳过）。"""
    if seg is not None and seg.status == "generating_keyframe":
        _set_segment_status(seg, "failed", error_code=error_code, error_message=error_message)
    if task.status == "generating_keyframes":
        _set_task_status(task, "failed", error_code=error_code, error_message=error_message)
    db.commit()
    _bridge_task(db, task.id)


def complete_keyframes(db: Session, task: MvTask) -> None:
    """全部关键帧就绪后的关口流转。

    - 数字人口播 manual：停在 awaiting_master_confirmation（母版确认）；
    - 数字人口播 auto：显式 opt-in 的批量模式，直接进入分段生成；
    - 普通 MV 与唱歌（sing）：一律停在 awaiting_keyframe_confirmation，
      必须由用户确认关键帧后才允许生成视频分段。
    """
    segments = list_segments(db, task.id)
    if not segments or any(seg.status != "keyframe_ready" or not seg.keyframe_path for seg in segments):
        raise biz_error(code="mv_keyframes_incomplete", http=409, message="关键帧尚未全部生成完成")
    task.progress = 0.3
    if task.task_type == "digital" and (task.review_mode or "auto") == "manual":
        _set_task_status(task, "awaiting_master_confirmation")
    elif task.task_type == "digital":
        _set_task_status(task, "generating_segments")
    else:
        _set_task_status(task, "awaiting_keyframe_confirmation")
    db.commit()
    _bridge_task(db, task.id)


def confirm_master(db: Session, task_id: str) -> MvTask:
    """用户确认数字人母版：awaiting_master_confirmation → generating_segments。"""
    task = get_task(db, task_id)
    if task.status != "awaiting_master_confirmation":
        raise biz_error(code="mv_invalid_status", http=409, message="当前任务不在待确认母版状态")
    segments = list_segments(db, task.id)
    if not segments or any(seg.status != "keyframe_ready" or not seg.keyframe_path for seg in segments):
        raise biz_error(code="mv_keyframes_incomplete", http=409, message="母版尚未生成完成")
    _set_task_status(task, "generating_segments")
    task.progress = 0.3
    db.commit()
    _bridge_task(db, task.id)
    return task


def regenerate_master(db: Session, task_id: str, *, force: bool = False) -> MvTask:
    """重新生成数字人母版：回到关键帧阶段，清空分段母版与视频。"""
    task = get_task(db, task_id)
    if task.status == "failed" and task.error_code == "cancelled":
        raise biz_error(code="mv_task_cancelled", http=409, message="任务已取消，请重新提交")
    if task.status not in ("awaiting_master_confirmation",):
        raise biz_error(code="mv_invalid_status", http=409, message="当前任务不能重新生成母版")
    segments = list_segments(db, task.id)
    if any(seg.video_path for seg in segments):
        raise biz_error(
            code="mv_videos_already_succeeded",
            http=409,
            message="已有分段生成视频，请改用仅重试失败段",
        )
    settings = get_settings()
    used = int(task.keyframe_regenerate_count or 0)
    if not force and used >= int(settings.mv_keyframe_max_attempts):
        raise biz_error(
            code="mv_keyframe_attempts_exceeded",
            http=409,
            message=f"母版已重新生成 {used} 次，继续重生成需确认",
            attempts=used,
        )
    for seg in segments:
        seg.keyframe_path = None
        seg.video_path = None
        seg.status = "pending"
        seg.attempts = 0
        seg.error_code = None
        seg.error_message = None
        seg.started_at = None
        seg.finished_at = None
    task.error_code = None
    task.error_message = None
    task.progress = 0.0
    task.keyframe_regenerate_count = used + 1
    _set_task_status(task, "generating_keyframes")
    db.commit()
    _bridge_task(db, task.id)
    return task


def _storyboard_gate_applies(db: Session, task: MvTask) -> bool:
    """仅包含非主播镜头（旧版插图/标题卡分镜）的手动数字人任务才在成片前等分镜确认。

    口播只需要字幕：自动生成的镜头或没有分镜时直接进入成片合成，不再停在待确认分镜。
    """
    if task.task_type != "digital" or (task.review_mode or "auto") != "manual":
        return False
    from app.mv import storyboard_store

    plan = storyboard_store.get_plan(db, task.id)
    return any(shot["shot_type"] != "presenter" for shot in plan["shots"])


def complete_segment_video(db: Session, task: MvTask, seg: MvSegment, video_path: str) -> None:
    """分段视频落盘成功；全部完成后进入待确认分镜（有分镜）或直接 concatenating。"""
    _set_segment_status(seg, "succeeded")
    seg.video_path = video_path
    seg.error_code = None
    seg.error_message = None
    segments = list_segments(db, task.id)
    total = len(segments)
    done = sum(1 for item in segments if item.status == "succeeded")
    task.progress = 0.3 + 0.6 * (done / total if total else 1.0)
    if total and done == total and task.status == "generating_segments":
        _set_task_status(
            task,
            "awaiting_storyboard_review" if _storyboard_gate_applies(db, task) else "concatenating",
        )
        task.progress = 0.9
    db.commit()
    _bridge_task(db, task.id)


def confirm_storyboard(db: Session, task_id: str) -> MvTask:
    """用户确认分镜：awaiting_storyboard_review → concatenating（开始合成成片）。"""
    task = get_task(db, task_id)
    if task.status != "awaiting_storyboard_review":
        raise biz_error(code="mv_invalid_status", http=409, message="当前任务不在待确认分镜状态")
    _set_task_status(task, "concatenating")
    task.progress = 0.9
    db.commit()
    _bridge_task(db, task.id)
    return task


def fail_segment(
    db: Session,
    task: MvTask,
    seg: MvSegment,
    *,
    error_code: str,
    error_message: str,
) -> None:
    """单个视频段失败：保留其他成功段，全部失败时主任务置 failed。"""
    if seg.status == "generating_video":
        _set_segment_status(seg, "failed", error_code=error_code, error_message=error_message)
    if not mark_all_segments_failed(db, task):
        db.commit()
        _bridge_segment(db, seg.id)


def complete_concatenation(
    db: Session,
    task: MvTask,
    *,
    output_path: str,
    output_duration_ms: int,
) -> None:
    """拼接与成片导出成功：主任务置 succeeded，写入成片路径与实际时长。"""
    if task.status != "concatenating":
        return
    _set_task_status(task, "succeeded")
    task.output_path = output_path
    task.output_duration_ms = int(output_duration_ms)
    task.progress = 1.0
    db.commit()
    _bridge_task(db, task.id)


def burn_singing_lrc(db: Session, task_id: str, lyrics: str) -> MvTask:
    """给已完成唱歌成片烧录 LRC 字幕；音轨流复制，不重新生成画面或音频。"""
    task = get_task(db, task_id)
    if task.task_type != "sing":
        raise biz_error(code="singing_task_required", http=422, message="仅唱歌任务支持 LRC 字幕")
    if task.status != "succeeded" or not task.output_path:
        raise biz_error(code="singing_output_required", http=409, message="成片尚未生成完成")
    source = stored_path(task.output_path)
    if not source.is_file():
        raise biz_error(code="mv_output_not_found", http=404, message="成片文件不存在")
    from app.mv import singing

    duration_ms = int(task.audio_duration_ms or 0)
    captions = singing.parse_lrc_captions(lyrics, duration_ms)
    if not captions:
        raise biz_error(
            code="singing_lrc_invalid", http=422,
            message="请粘贴带 [mm:ss.xx] 时间戳的 LRC 歌词，不能使用估算时间代替",
        )
    from app.mv import caption_render

    target = source.with_name("mv_lrc_tmp.mp4")
    width, height = video_size(task.aspect_ratio)
    try:
        caption_render.burn_captions(
            source, target, captions, width=width, height=height,
            work_dir=source.parent / "concat",
        )
        target.replace(source)
    finally:
        target.unlink(missing_ok=True)
    task.lyrics = lyrics.strip()
    db.commit()
    _bridge_task(db, task.id)
    return task


def fail_concatenation(
    db: Session,
    task: MvTask,
    *,
    error_code: str,
    error_message: str,
) -> None:
    """拼接阶段失败：主任务置 failed，已成功分段产物保留供排查。"""
    if task.status != "concatenating":
        return
    _set_task_status(task, "failed", error_code=error_code, error_message=error_message)
    db.commit()
    _bridge_task(db, task.id)


def retry_concatenation(db: Session, task_id: str) -> MvTask:
    """拼接阶段失败后的恢复：复用已成功的分段视频，只重跑拼接与成片导出。

    覆盖两类现场：
    1. 拼接本身失败（FFmpeg 异常 / 成片时长校验超差 / 磁盘不足）；
    2. worker 重启把 concatenating 置为 failed(interrupted)。
    两种情况下分段视频都还在，重跑拼接不需要再占用显卡。
    """
    task = get_task(db, task_id)
    if task.status == "failed" and task.error_code == "cancelled":
        raise biz_error(code="mv_task_cancelled", http=409, message="任务已取消，请重新提交")
    if task.status != "failed":
        raise biz_error(code="mv_invalid_status", http=409, message="只有失败的任务才能重新拼接成片")
    segments = list_segments(db, task.id)
    if not segments:
        raise biz_error(code="mv_no_segments", http=409, message="任务没有分段，无法重新拼接")
    missing = [
        seg.seq for seg in segments if seg.status != "succeeded" or not seg.video_path
    ]
    if missing:
        raise biz_error(
            code="mv_segments_incomplete",
            http=409,
            message=f"分段 {missing} 尚未成功生成视频，请先重试这些分段",
        )
    task.error_code = None
    task.error_message = None
    task.progress = 0.9
    _set_task_status(task, "concatenating")
    db.commit()
    _bridge_task(db, task.id)
    return task


def confirm_keyframes(db: Session, task_id: str) -> MvTask:
    task = get_task(db, task_id)
    if task.status != "awaiting_keyframe_confirmation":
        raise biz_error(code="mv_invalid_status", http=409, message="当前任务不在待确认关键帧状态")
    segments = list_segments(db, task.id)
    if not segments or any(seg.status != "keyframe_ready" or not seg.keyframe_path for seg in segments):
        raise biz_error(code="mv_keyframes_incomplete", http=409, message="关键帧尚未全部生成完成")
    _set_task_status(task, "generating_segments")
    task.progress = 0.3
    db.commit()
    _bridge_task(db, task.id)
    return task


def regenerate_keyframes(db: Session, task_id: str, *, force: bool = False) -> MvTask:
    """整体重生成全部关键帧。

    两道防线（与 retry_segment 对称）：
    1. 已有分段成功产出视频时直接拒绝：整体重置会连带清空这些成果，
       此时正确路径是仅重试失败分段，避免误点丢弃已完成的工作量；
    2. 累计重生成次数达到 mv_keyframe_max_attempts 后要求 force 二次确认。
    """
    task = get_task(db, task_id)
    # 与 retry_segment 对齐：用户明确取消的任务不允许通过重生成关键帧悄悄复活
    if task.status == "failed" and task.error_code == "cancelled":
        raise biz_error(code="mv_task_cancelled", http=409, message="任务已取消，请重新提交")
    if task.status not in ("failed", "awaiting_keyframe_confirmation"):
        raise biz_error(code="mv_invalid_status", http=409, message="当前任务不能重新生成关键帧")
    segments = list_segments(db, task.id)
    if any(seg.video_path for seg in segments):
        # 区分两种失败现场，给出可执行的下一步
        if segments and all(seg.status == "succeeded" for seg in segments):
            message = "全部分段视频已生成成功，失败发生在拼接阶段，请使用「重新拼接成片」"
        else:
            message = "已有分段成功生成视频，整体重生成会清空这些成果，请改用仅重试本段"
        raise biz_error(
            code="mv_videos_already_succeeded",
            http=409,
            message=message,
        )
    settings = get_settings()
    used = int(task.keyframe_regenerate_count or 0)
    if not force and used >= int(settings.mv_keyframe_max_attempts):
        raise biz_error(
            code="mv_keyframe_attempts_exceeded",
            http=409,
            message=f"关键帧已重新生成 {used} 次，继续重生成需确认",
            attempts=used,
        )
    for seg in segments:
        seg.keyframe_path = None
        seg.video_path = None
        seg.status = "pending"
        seg.attempts = 0
        seg.error_code = None
        seg.error_message = None
        seg.started_at = None
        seg.finished_at = None
    task.error_code = None
    task.error_message = None
    task.progress = 0.0
    task.keyframe_regenerate_count = used + 1
    _set_task_status(task, "generating_keyframes")
    db.commit()
    _bridge_task(db, task.id)
    return task


def retry_segment(db: Session, task_id: str, segment_id: str, *, force: bool = False) -> MvTask:
    task = get_task(db, task_id)
    if task.status == "failed" and task.error_code == "cancelled":
        raise biz_error(code="mv_task_cancelled", http=409, message="任务已取消，请重新提交")
    if task.status not in ("generating_segments", "failed"):
        raise biz_error(code="mv_invalid_status", http=409, message="当前任务不能重试分段")
    if task.status == "failed":
        # 关键帧阶段失败时会有分段仍是 pending / 无 keyframe_path，
        # 此时不能把主任务直接推到 generating_segments（否则视频段无首帧可用）。
        if any(
            seg.status != "succeeded" and not seg.keyframe_path
            for seg in list_segments(db, task.id)
        ):
            raise biz_error(
                code="mv_keyframes_incomplete",
                http=409,
                message="关键帧阶段未完成，请先重新生成全部关键帧",
            )
    seg = db.get(MvSegment, segment_id)
    if seg is None or seg.task_id != task.id:
        raise biz_error(code="mv_segment_not_found", http=404, message="分段不存在")
    if seg.status != "failed":
        raise biz_error(code="mv_invalid_status", http=409, message="只能重试已失败的分段")
    settings = get_settings()
    if not force and seg.attempts >= int(settings.mv_segment_max_attempts):
        raise biz_error(
            code="mv_attempts_exceeded",
            http=409,
            message=f"该分段已重试 {seg.attempts} 次，继续重试需确认",
            attempts=seg.attempts,
        )
    seg.status = "pending"
    seg.attempts += 1
    seg.error_code = None
    seg.error_message = None
    seg.started_at = None
    seg.finished_at = None
    if task.status == "failed":
        _set_task_status(task, "generating_segments")
        task.finished_at = None
    db.commit()
    _bridge_task(db, task.id)
    return task


# 允许单段重新生成的任务状态：已完成 / 待确认分镜 / 分段阶段 / 失败（含拼接失败）
SEGMENT_REGENERATE_TASK_STATUSES = (
    "generating_segments",
    "awaiting_storyboard_review",
    "succeeded",
    "failed",
)


def regenerate_segment(db: Session, task_id: str, segment_id: str, *, force: bool = False) -> MvTask:
    """重新生成单个已完成分段的视频：保留首帧与其他分段，任务回到分段生成阶段。

    任务此前若已有成片（succeeded），成片记录先清空，待该段新视频完成后由
    complete_segment_video 按既有规则重新进入待确认分镜或拼接成片。
    """
    task = get_task(db, task_id)
    if task.status == "failed" and task.error_code == "cancelled":
        raise biz_error(code="mv_task_cancelled", http=409, message="任务已取消，请重新提交")
    if task.status not in SEGMENT_REGENERATE_TASK_STATUSES:
        raise biz_error(code="mv_invalid_status", http=409, message="当前任务不能重新生成分段")
    segments = list_segments(db, task.id)
    if task.status == "failed" and any(
        seg.status != "succeeded" and not seg.keyframe_path for seg in segments
    ):
        raise biz_error(
            code="mv_keyframes_incomplete",
            http=409,
            message="关键帧阶段未完成，请先重新生成全部关键帧",
        )
    seg = db.get(MvSegment, segment_id)
    if seg is None or seg.task_id != task.id:
        raise biz_error(code="mv_segment_not_found", http=404, message="分段不存在")
    if seg.status != "succeeded":
        raise biz_error(code="mv_invalid_status", http=409, message="只能重新生成已完成的分段")
    if not seg.keyframe_path:
        raise biz_error(
            code="mv_keyframes_incomplete", http=409, message="该分段缺少关键帧，请先重新生成全部关键帧"
        )
    settings = get_settings()
    if not force and seg.attempts >= int(settings.mv_segment_max_attempts):
        raise biz_error(
            code="mv_attempts_exceeded",
            http=409,
            message=f"该分段已重试 {seg.attempts} 次，继续重生成需确认",
            attempts=seg.attempts,
        )
    _set_segment_status(seg, "pending")
    seg.attempts = int(seg.attempts or 0) + 1
    seg.error_code = None
    seg.error_message = None
    seg.started_at = None
    seg.finished_at = None
    if task.status != "generating_segments":
        _set_task_status(task, "generating_segments")
    task.error_code = None
    task.error_message = None
    task.output_path = None
    task.output_duration_ms = None
    total = len(segments)
    done = sum(1 for item in segments if item.status == "succeeded")
    task.progress = 0.3 + 0.6 * (done / total if total else 0.0)
    db.commit()
    _bridge_task(db, task.id)
    return task


def retry_failed_segments(db: Session, task_id: str, *, force: bool = False) -> MvTask:
    """一键重排全部失败分段（含已取消任务）：复用已成功分段与已有首帧继续生成视频。"""
    task = get_task(db, task_id)
    if task.status not in ("generating_segments", "failed"):
        raise biz_error(code="mv_invalid_status", http=409, message="当前任务不能继续生成视频")
    segments = list_segments(db, task.id)
    if not segments:
        raise biz_error(code="mv_invalid_status", http=409, message="任务没有可生成的分段")
    if any(seg.status != "succeeded" and not seg.keyframe_path for seg in segments):
        raise biz_error(
            code="mv_keyframes_incomplete",
            http=409,
            message="关键帧阶段未完成，请先重新生成全部关键帧",
        )
    failed = [seg for seg in segments if seg.status == "failed"]
    if not failed:
        raise biz_error(code="mv_invalid_status", http=409, message="没有需要重新生成的分段")
    settings = get_settings()
    limited = [seg for seg in failed if seg.attempts >= int(settings.mv_segment_max_attempts)]
    if limited and not force:
        attempts = max(seg.attempts for seg in limited)
        raise biz_error(
            code="mv_attempts_exceeded",
            http=409,
            message=f"有 {len(limited)} 个分段已重试 {attempts} 次，继续生成需确认",
            attempts=attempts,
        )
    for seg in failed:
        seg.status = "pending"
        seg.attempts = int(seg.attempts or 0) + 1
        seg.error_code = None
        seg.error_message = None
        seg.started_at = None
        seg.finished_at = None
    if task.status == "failed":
        _set_task_status(task, "generating_segments")
        task.finished_at = None
        task.progress = max(task.progress, 0.3)
    else:
        task.error_code = None
        task.error_message = None
    db.commit()
    _bridge_task(db, task.id)
    return task


def cancel_task(db: Session, task_id: str) -> tuple[MvTask, list[dict]]:
    """取消任务：置 failed(error_code=cancelled)，返回需要 /interrupt 的远端任务。"""
    task = get_task(db, task_id)
    if not is_active(task.status):
        raise biz_error(code="mv_invalid_status", http=409, message="任务已结束，无法取消")
    segments = list_segments(db, task.id)
    assets = list_assets(db, task.id)
    remote: list[dict] = []
    for seg in segments:
        if seg.status in ("generating_keyframe", "generating_video") and seg.prompt_id and seg.instance_url:
            remote.append({"prompt_id": seg.prompt_id, "instance_url": seg.instance_url})
        if seg.status != "succeeded":
            seg.status = "failed"
            seg.error_code = "cancelled"
            seg.error_message = "用户已取消"
            seg.finished_at = _now_naive()
    for asset in assets:
        if asset.status == "generating" and asset.prompt_id and asset.instance_url:
            remote.append({"prompt_id": asset.prompt_id, "instance_url": asset.instance_url})
        if asset.status in ("pending", "generating"):
            asset.status = "failed"
            asset.error_code = "cancelled"
            asset.error_message = "用户已取消"
            asset.finished_at = _now_naive()
    task.status = "failed"
    task.error_code = "cancelled"
    task.error_message = "用户已取消"
    task.finished_at = _now_naive()
    db.commit()
    _bridge_task(db, task.id)
    return task, remote


def mark_all_segments_failed(db: Session, task: MvTask) -> bool:
    """无剩余可执行分段且未全部成功时，主任务置 failed，避免停在 generating_segments。"""
    if task.status != "generating_segments":
        return False
    segments = list_segments(db, task.id)
    if not segments or any(
        seg.status in ("pending", "generating_keyframe", "keyframe_ready", "generating_video")
        for seg in segments
    ):
        return False
    if all(seg.status == "succeeded" for seg in segments):
        return False
    failed = sum(1 for seg in segments if seg.status == "failed")
    task.status = "failed"
    task.error_code = "mv_all_segments_failed"
    if failed == len(segments):
        task.error_message = "所有分段均生成失败"
    else:
        task.error_message = f"{failed} 个分段生成失败，可重试失败段（已成功分段会复用）"
    task.finished_at = _now_naive()
    db.commit()
    _bridge_task(db, task.id)
    return True


def recover_interrupted(db: Session) -> int:
    """worker 重启恢复：进行中的工作单元置 failed，awaiting_keyframe_confirmation 保持原状。"""
    changed = 0
    segs = list(
        db.execute(
            select(MvSegment).where(MvSegment.status.in_(("generating_keyframe", "generating_video")))
        ).scalars()
    )
    for seg in segs:
        seg.status = "failed"
        seg.error_code = "interrupted"
        seg.error_message = "worker 重启，任务中断"
        seg.finished_at = _now_naive()
        changed += 1
    assets = list(
        db.execute(
            select(MvAsset).where(MvAsset.status == "generating")
        ).scalars()
    )
    for asset in assets:
        asset.status = "failed"
        asset.error_code = "interrupted"
        asset.error_message = "worker 重启，任务中断"
        asset.finished_at = _now_naive()
        changed += 1
    tasks = list(
        db.execute(
            select(MvTask).where(
                MvTask.status.in_(
                    ("generating_assets", "generating_keyframes", "generating_segments", "concatenating")
                )
            )
        ).scalars()
    )
    for task in tasks:
        task.status = "failed"
        task.error_code = "interrupted"
        task.error_message = "worker 重启，任务中断"
        task.finished_at = _now_naive()
        changed += 1
    if changed:
        db.commit()
    return changed


# ---------------------------------------------------------------------------
# 创建任务
# ---------------------------------------------------------------------------


def validate_task_options(task_type: str, aspect_ratio: str) -> tuple[str, str]:
    if task_type not in {"mv", "digital", "sing"}:
        raise biz_error(code="mv_task_type_invalid", http=422, message="任务类型仅支持 mv / digital / sing")
    if aspect_ratio not in {"16:9", "9:16", "1:1"}:
        raise biz_error(code="mv_aspect_ratio_invalid", http=422, message="画幅仅支持 16:9 / 9:16 / 1:1")
    return task_type, aspect_ratio


def video_size(aspect_ratio: str) -> tuple[int, int]:
    return {"16:9": (1920, 1088), "9:16": (1088, 1920), "1:1": (1344, 1344)}[aspect_ratio]


def validate_script(script: str | None) -> str:
    """数字人口播文案校验：长度上限 5000（与 TTS 接口一致）与敏感词。

    上传音频模式下文案可为空（尚未做 ASR）；非空时与 TTS 接口同等校验，避免绕过 5000 字限制。
    """
    value = (script or "").strip()
    if len(value) > 5000:
        raise biz_error(code="digital_script_too_long", http=422, message="口播文案不能超过 5000 字")
    if value:
        hit = check_sensitive(value)
        if hit:
            raise biz_error(
                code="mv_sensitive_content", http=422, message=f"口播文案包含敏感词（{hit}），请修改后重试"
            )
    return value


def validate_theme(theme: str) -> str:
    """校验画面风格：必填、长度上限、敏感词；返回 strip 后的值。"""
    value = (theme or "").strip()
    if not value:
        raise biz_error(code="mv_theme_required", http=422, message="请选择画面风格")
    if len(value) > 2000:
        raise biz_error(code="mv_theme_too_long", http=422, message="画面风格描述过长（上限 2000 字符）")
    hit = check_sensitive(value)
    if hit:
        raise biz_error(code="mv_sensitive_content", http=422, message=f"画面风格包含敏感词（{hit}），请修改后重试")
    return value


def validate_lyrics(lyrics: str | None) -> str:
    """校验歌词：必填、长度上限、敏感词；返回 strip 后的值。"""
    value = (lyrics or "").strip()
    if not value:
        raise biz_error(code="mv_lyrics_required", http=422, message="请填写歌词，MV 需要根据歌词生成画面")
    if len(value) > 8000:
        raise biz_error(code="mv_lyrics_too_long", http=422, message="歌词过长（上限 8000 字符）")
    hit = check_sensitive(value)
    if hit:
        raise biz_error(code="mv_sensitive_content", http=422, message=f"歌词包含敏感词（{hit}），请修改后重试")
    return value


def ensure_free_disk() -> None:
    """创建任务前的磁盘余量门禁（低于 mv_min_free_bytes 返回 507）。"""
    settings = get_settings()
    try:
        free = shutil.disk_usage(Path(settings.media_dir)).free
    except OSError:
        return
    minimum = int(settings.mv_min_free_bytes)
    if free < minimum:
        raise biz_error(
            code="insufficient_storage",
            http=507,
            message=f"磁盘剩余空间不足（需至少 {minimum // (1024 ** 3)}GB），请清理后重试",
            free_bytes=free,
            required_bytes=minimum,
        )


def _prepare_files(
    task: MvTask,
    *,
    audio_tmp_path: Path,
    reference_tmp_paths: list[tuple[Path, str]],
) -> tuple[str, list[str]]:
    """把上传的临时文件移入任务目录，返回（音频落库路径, 参考图落库路径列表）。"""
    root = task_dir(task.id)
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)

    audio_ext = audio_tmp_path.suffix.lower() or ".mp3"
    audio_path = root / f"audio{audio_ext}"
    shutil.move(str(audio_tmp_path), str(audio_path))

    ref_dir = root / "refs"
    ref_dir.mkdir(parents=True, exist_ok=True)
    stored_refs: list[str] = []
    for index, (tmp_path, ref_hash) in enumerate(reference_tmp_paths):
        ext = tmp_path.suffix.lower() or ".png"
        dest = ref_dir / f"ref_{index}_{ref_hash[:8]}{ext}"
        shutil.move(str(tmp_path), str(dest))
        stored_refs.append(dest.as_posix())
    return audio_path.as_posix(), stored_refs


def create_task(
    db: Session,
    *,
    audio_tmp_path: Path,
    audio_hash: str,
    audio_source: str,
    audio_duration_ms: int,
    audio_size_bytes: int,
    theme: str,
    lyrics: str | None = None,
    reference_tmp_paths: list[tuple[Path, str]],
    segment_seconds: float,
    segment_frames: int,
    segment_plan: list[dict],
    music_task_id: str | None = None,
    music_title: str | None = None,
    overwrite_oldest: bool = False,
    task_type: str = "mv",
    aspect_ratio: str = "16:9",
    audio_ref_enabled: bool = False,
    keep_bgm: bool = False,
    expression_style: str = "natural",
    reference_roles: list[str] | None = None,
    input_schema_version: str | None = None,
    review_mode: str | None = None,
    appearance_prompt: str = "",
    commit: bool = True,
) -> MvTask:
    """创建 MV 主任务与分段。

    `segment_plan` 每项：{start_ms, end_ms, target_frames}；数量必须 ≤ mv_max_segments。
    同指纹（machine_id + 音频哈希 + 参考图哈希 + 画面风格 + 歌词）且非进行中时复用原记录，
    先删除旧产物再重新生成；数量超过历史上限时必须确认覆盖最旧的 succeeded/failed。
    """
    settings = get_settings()
    if not settings.mv_tool_enabled:
        raise biz_error(code="mv_tool_disabled", http=403, message="MV 工具未启用")
    ensure_free_disk()
    lyrics = validate_lyrics(lyrics) if task_type == "mv" else (lyrics or "").strip()
    theme = validate_theme(theme)

    if not segment_plan:
        raise biz_error(code="mv_invalid_segment_plan", http=422, message="分段计划不能为空")
    max_segments = settings.mv_digital_max_segments if task_type == "digital" else settings.mv_max_segments
    if len(segment_plan) > int(max_segments):
        raise biz_error(
            code="mv_audio_too_long",
            http=422,
            message=f"音频过长，最多生成 {max_segments} 段，请裁短后重试",
        )
    if len(reference_tmp_paths) > 3:
        raise biz_error(code="mv_reference_too_many", http=422, message="参考图最多 3 张")

    for item in segment_plan:
        start_ms = int(item.get("start_ms") or 0)
        end_ms = int(item.get("end_ms") or 0)
        frames = int(item.get("target_frames") or 0)
        if end_ms <= start_ms or not (MIN_SEGMENT_FRAMES <= frames <= MAX_SEGMENT_FRAMES):
            raise biz_error(code="mv_invalid_segment_plan", http=422, message="分段计划参数非法")

    appearance_prompt = (appearance_prompt or "").strip()[:2000]
    machine_id = get_machine_id()
    reference_hash = build_reference_hash([h for _, h in reference_tmp_paths])
    fingerprint = build_fingerprint(
        machine_id=machine_id,
        audio_hash=audio_hash,
        reference_hash=reference_hash,
        theme=theme,
        lyrics=lyrics,
        expression_style=expression_style,
        aspect_ratio=aspect_ratio,
        manifest_roles=reference_roles,
        appearance=appearance_prompt,
    )

    task = _find_by_fingerprint(db, machine_id, fingerprint)
    if task is not None and is_active(task.status):
        raise biz_error(code="mv_task_running", http=409, message="相同内容的 MV 正在生成中，请稍候")

    if task is None:
        limit = max(1, int(settings.mv_history_limit))
        count = int(
            db.scalar(
                select(func.count()).select_from(MvTask).where(MvTask.machine_id == machine_id)
            )
            or 0
        )
        if count >= limit:
            oldest = _oldest_evictable(db, machine_id)
            if not overwrite_oldest:
                raise biz_error(
                    code="history_limit_reached",
                    http=409,
                    message=f"历史记录已达上限（{limit} 条），需确认覆盖最旧记录后才能继续",
                    history_limit=limit,
                    oldest_task_id=oldest.id if oldest else None,
                    oldest_theme=(oldest.theme[:80] if oldest and oldest.theme else None),
                )
            if oldest is None:
                raise biz_error(
                    code="history_limit_reached",
                    http=409,
                    message="历史记录均为进行中任务，请等待完成或手动删除",
                )
            _delete_task_record(db, oldest)
            db.flush()
        task = MvTask(id=ids.mv_task_id(), machine_id=machine_id)
        db.add(task)
    else:
        # 同一条创作的重试：复用记录，先清掉旧产物与形象资产，文件重新生成
        old_segments = list_segments(db, task.id)
        old_assets = list_assets(db, task.id)
        remove_task_files(task, old_segments, old_assets)
        for seg in old_segments:
            db.delete(seg)
        for asset in old_assets:
            db.delete(asset)
        db.flush()

    audio_stored, reference_stored = _prepare_files(
        task, audio_tmp_path=audio_tmp_path, reference_tmp_paths=reference_tmp_paths
    )

    task.machine_id = machine_id
    task.audio_source = audio_source
    task.music_task_id = music_task_id
    task.music_title = music_title
    task.audio_path = audio_stored
    task.audio_hash = audio_hash
    task.audio_duration_ms = int(audio_duration_ms)
    task.audio_size_bytes = int(audio_size_bytes)
    task.theme = theme
    task.appearance_prompt = appearance_prompt
    task.lyrics = lyrics
    task.reference_paths = json.dumps(reference_stored, ensure_ascii=False)
    task.reference_hash = reference_hash
    # 角色清单与存储路径按同一顺序配对；未显式给角色时按历史规则推断（legacy）
    if reference_roles is not None:
        manifest = mv_refs.build_manifest(reference_roles, reference_stored)
        schema_version = input_schema_version or mv_refs.SCHEMA_ROLES
    else:
        manifest = mv_refs.legacy_manifest(reference_stored)
        schema_version = input_schema_version or mv_refs.SCHEMA_LEGACY
    task.reference_manifest = mv_refs.dump_manifest(manifest)
    task.input_schema_version = schema_version
    task.review_mode = (review_mode or "auto") if task_type == "digital" else "auto"
    task.fingerprint = fingerprint
    task.status = "queued"
    task.progress = 0.0
    task.segment_count = len(segment_plan)
    task.segment_seconds = float(segment_seconds)
    task.segment_frames = int(segment_frames)
    task.output_path = None
    task.output_duration_ms = None
    task.error_code = None
    task.error_message = None
    task.started_at = None
    task.finished_at = None
    task.keyframe_regenerate_count = 0
    task.task_type = task_type
    task.aspect_ratio = aspect_ratio
    task.audio_ref_enabled = int(bool(audio_ref_enabled) or task_type in {"digital", "sing"})
    task.keep_bgm = int(keep_bgm)
    task.expression_style = expression_style

    # 先落主任务，确保分段外键可满足（模型未定义 relationship，需显式 flush）
    db.flush()
    for index, item in enumerate(segment_plan):
        db.add(
            MvSegment(
                id=ids.mv_segment_id(),
                task_id=task.id,
                seq=index + 1,
                start_ms=int(item.get("start_ms") or 0),
                end_ms=int(item.get("end_ms") or 0),
                target_frames=int(item.get("target_frames") or 0),
                description=str(item.get("description") or ""),
                lyric_text=str(item.get("lyric_text") or "") or None,
                keyframe_path=None,
                status="pending",
            )
        )
    if commit:
        db.commit()
        db.refresh(task)
    else:
        # 对话路径：事务由 chat() 统一提交（P26），这里只保证主键与分段可取
        db.flush()
    return task


def create_task_from_paths(
    db: Session,
    *,
    audio_tmp_path: Path,
    audio_source: str,
    theme: str,
    lyrics: str | None = None,
    reference_tmp_paths: list[tuple[Path, str]] | None = None,
    music_task_id: str | None = None,
    music_title: str | None = None,
    overwrite_oldest: bool = False,
    task_type: str = "mv",
    aspect_ratio: str = "16:9",
    review_mode: str | None = None,
    expression_style: str = "natural",
    reference_roles: list[str] | None = None,
    appearance_prompt: str = "",
    singing_style: str = "pop",
    singing_mood: str = "gentle",
    motion_level: str = "subtle",
    commit: bool = True,
) -> MvTask:
    """从已落盘的音频与参考图创建 MV 任务（HTTP 与对话共用同一条路径）。

    音频探测、分段计划、段落描述、切片都在这里完成；任务落库后把切片目录
    移入任务目录。commit=False 供对话路径使用：事务由调用方统一提交（P26）。
    音乐历史来源且未显式传歌词时，自动读取对应 MusicTask.lyrics 作为歌词快照。

    task_type 允许 digital / sing（数字人口播 / 唱歌），参数透传给 create_task；
    默认 "mv" 时行为与历史完全一致。
    """
    settings = get_settings()
    if not settings.mv_tool_enabled:
        raise biz_error(code="mv_tool_disabled", http=403, message="MV 工具未启用")
    if lyrics is None and music_task_id:
        music_task = db.get(MusicTask, music_task_id)
        if music_task is not None:
            lyrics = music_task.lyrics or ""
    # 口播(digital)/唱歌(sing) 的文案/歌词校验不同：mv 走 validate_lyrics，digital 走 validate_script
    if task_type == "digital":
        lyrics = validate_script(lyrics)
    elif task_type == "sing":
        # 唱歌的音频通常来自「上传原声 / 音乐历史」，本就没有歌词文本；
        # 歌词只是可选上下文（build_singing_plan 按它对齐乐句，缺省也能按音频切段），
        # 因此这里只做长度上限与敏感词校验，不强制必填（否则「让数字人唱这首歌」直接失败）。
        lyrics = (lyrics or "").strip()
        if len(lyrics) > 8000:
            raise biz_error(code="mv_lyrics_too_long", http=422, message="歌词过长（上限 8000 字符）")
        if lyrics:
            hit = check_sensitive(lyrics)
            if hit:
                raise biz_error(code="mv_sensitive_content", http=422, message=f"歌词包含敏感词（{hit}），请修改后重试")
    else:
        lyrics = validate_lyrics(lyrics)
    theme = validate_theme(theme)
    refs = list(reference_tmp_paths or [])
    if len(refs) > 3:
        raise biz_error(code="mv_reference_too_many", http=422, message="参考图最多 3 张")
    source = Path(audio_tmp_path) if audio_tmp_path else None
    if source is None or not source.is_file():
        raise biz_error(code="mv_audio_invalid", http=422, message="音频文件不存在，请重新上传")
    info = mv_media.probe_audio(source)
    max_segments = settings.mv_digital_max_segments if task_type == "digital" else settings.mv_max_segments
    max_audio_seconds = settings.mv_digital_max_seconds if task_type == "digital" else settings.mv_audio_max_seconds
    plan = mv_media.build_segment_plan(
        total_duration_ms=info.duration_ms,
        max_segments=max_segments,
        max_audio_seconds=max_audio_seconds,
    )
    if len(plan) > int(max_segments):
        raise biz_error(
            code="mv_audio_too_long", http=422,
            message=f"音频过长，最多生成 {max_segments} 段，请裁短后重试",
        )
    from app.mv import descriptions as mv_descriptions

    if task_type == "digital":
        for item in plan:
            item["description"] = "数字人口播：固定人物构图，嘴部开合与音频严格同步"
    elif task_type == "sing":
        from app.mv import singing as _singing

        if singing_style not in _singing._STYLE_PROMPTS or singing_mood not in _singing._MOOD_PROMPTS \
                or motion_level not in _singing._MOTION_PROMPTS:
            raise biz_error(code="singing_control_invalid", http=422, message="演唱风格、情绪或动作幅度选项无效")
        if len(refs) not in {1, 2}:
            raise biz_error(
                code="singing_reference_required", http=422,
                message="请上传 1 张场景人物融合图，或依次上传场景图、角色图",
            )
        adaptive = bool(getattr(settings, "mv_sing_adaptive_segments", False))
        plan, analysis = _singing.build_singing_plan(source, plan, lyrics, adaptive=adaptive)
        theme = _singing.singing_theme(singing_style, singing_mood, motion_level)
        expression_style = singing_mood
        for item in plan:
            item["description"] = _singing.performance_prompt(
                style=singing_style, mood=singing_mood, motion=motion_level,
                item=item, bpm=analysis["bpm"],
            )
    else:
        for item, description in zip(
            plan, mv_descriptions.generate_segment_descriptions(theme, plan, lyrics)
        ):
            item["description"] = description
    audio_size = source.stat().st_size
    digest = hashlib.sha256()
    with source.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    slice_dir = mv_media.uploads_dir() / f"slices_{uuid.uuid4().hex}"
    try:
        mv_media.slice_audio(source, slice_dir, plan)
        task = create_task(
            db,
            audio_tmp_path=source,
            audio_hash=digest.hexdigest(),
            audio_source=audio_source,
            audio_duration_ms=info.duration_ms,
            audio_size_bytes=audio_size,
            theme=theme,
            lyrics=lyrics,
            reference_tmp_paths=refs,
            segment_seconds=SEGMENT_SECONDS,
            segment_frames=SEGMENT_FRAMES,
            segment_plan=plan,
            music_task_id=music_task_id,
            music_title=music_title,
            overwrite_oldest=overwrite_oldest,
            task_type=task_type,
            aspect_ratio=aspect_ratio,
            review_mode=review_mode,
            expression_style=expression_style if task_type in {"digital", "sing"} else "natural",
            reference_roles=reference_roles if task_type in {"digital", "sing"} else None,
            appearance_prompt=appearance_prompt,
            commit=commit,
        )
        dest = task_dir(task.id) / "audio"
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        shutil.move(str(slice_dir), str(dest))
        return task
    except Exception:
        if slice_dir.exists():
            shutil.rmtree(slice_dir, ignore_errors=True)
        raise


def set_segment_descriptions(db: Session, task: MvTask, descriptions: list[str]) -> None:
    """写入 LLM 生成的分段描述；数量必须与分段数一致（由调用方先做敏感词过滤）。"""
    segments = list_segments(db, task.id)
    if len(descriptions) != len(segments):
        raise biz_error(code="mv_segment_count_mismatch", http=422, message="分段描述数量与分段数不一致")
    for seg, description in zip(segments, descriptions):
        seg.description = description.strip()
    db.commit()
