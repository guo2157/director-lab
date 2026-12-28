"""数字人口播：按已保存分镜把现有素材装配成片（服务层，纯 ffmpeg，无模型调用）。

入口给 API / 重试逻辑调用：只依赖数据库里的分镜与已生成的段视频、素材图，
因此「合成失败」可以只重跑合成，不必重跑 H3。
"""
from __future__ import annotations

import logging
import shutil
import threading
import uuid
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.mv import caption_timeline, digital_render, service, storyboard_store
from app.mv import media as mv_media
from app.services.errors import biz_error

logger = logging.getLogger(__name__)


def _resolve_path(stored: str | None) -> Path | None:
    """兼容两种存储口径：已含 media_dir 前缀的相对路径（executor 落库口径）或裸文件名。"""
    if not stored:
        return None
    path = stored_path(stored)
    if path.is_absolute():
        return path
    if path.is_file():
        return path
    return get_settings().media_dir / path


def assembly_output_path(task_id: str) -> Path:
    return service.task_dir(task_id) / "digital_timeline.mp4"


_MISSING_LABELS = {
    "presenter_segments_missing": "缺少主播视频片段",
    "image_missing": "缺少图片素材",
    "video_missing": "缺少视频素材",
    "unsupported_shot_type": "不支持的镜头类型",
}


def _resolved_segments(db: Session, task) -> list[dict]:
    """分段视频落盘情况（含失败分段状态），供体检与渲染共用口径。"""
    entries: list[dict] = []
    for seg in service.list_segments(db, task.id):
        video = _resolve_path(seg.video_path) if seg.video_path else None
        entries.append(
            {
                "id": seg.id,
                "seq": seg.seq,
                "path": str(video) if video is not None and video.is_file() else None,
                "start_ms": int(seg.start_ms or 0),
                "end_ms": int(seg.end_ms or 0),
                "status": seg.status,
            }
        )
    entries.sort(key=lambda item: item["seq"])
    return entries


def shot_readiness(db: Session, task, plan: dict | None = None) -> dict:
    """渲染前逐镜头体检：缺什么素材、能否单镜重试。

    返回 {task_id, ready, shots:[{shot_id, seq, shot_type, ready, missing, missing_labels,
    retry_action, failed_segment_ids}], missing_shots:[...]}。
    retry_action: "generate_image"（插图缺图，可单镜重绘）/ "retry_segment"（主播镜头有失败分段）。
    """
    if task.task_type != "digital":
        raise biz_error(code="digital_task_required", http=422, message="仅数字人口播任务支持分镜体检")
    plan = plan or storyboard_store.get_plan(db, task.id)
    plan = _effective_plan(plan, int(getattr(task, "audio_duration_ms", 0) or 0))
    shots = plan["shots"]
    segments = _resolved_segments(db, task)
    available = [item for item in segments if item["path"]]
    failed = [item for item in segments if item["status"] == "failed"]
    items: list[dict] = []
    for shot in shots:
        shot_type = str(shot.get("shot_type") or "presenter")
        start_ms = int(shot.get("start_ms") or 0)
        end_ms = int(shot.get("end_ms") or 0)
        missing: list[str] = []
        failed_ids: list[str] = []
        if shot_type == "presenter":
            covered = any(
                min(end_ms, seg["end_ms"]) - max(start_ms, seg["start_ms"]) >= 50 for seg in available
            )
            if not covered:
                missing.append("presenter_segments_missing")
                failed_ids = [
                    seg["id"] for seg in failed
                    if min(end_ms, seg["end_ms"]) - max(start_ms, seg["start_ms"]) >= 50
                ]
        elif shot_type == "broll_image":
            image = _resolve_path(shot.get("image_path")) if shot.get("image_path") else None
            if image is None or not image.is_file():
                missing.append("image_missing")
        elif shot_type == "broll_video":
            video = _resolve_path(shot.get("video_path")) if shot.get("video_path") else None
            if video is None or not video.is_file():
                missing.append("video_missing")
        elif shot_type == "title_card":
            pass  # 程序化文字卡不需要素材
        else:
            missing.append("unsupported_shot_type")
        retry_action = None
        if missing and shot_type == "broll_image":
            retry_action = "generate_image"
        elif missing and shot_type == "presenter" and failed_ids:
            retry_action = "retry_segment"
        items.append(
            {
                "shot_id": shot.get("id"),
                "seq": shot.get("seq"),
                "shot_type": shot_type,
                "ready": not missing,
                "missing": missing,
                "missing_labels": [_MISSING_LABELS.get(code, code) for code in missing],
                "retry_action": retry_action,
                "failed_segment_ids": failed_ids,
            }
        )
    missing_shots = [item for item in items if not item["ready"]]
    return {
        "task_id": task.id,
        "ready": not missing_shots,
        "shots": items,
        "missing_shots": missing_shots,
    }


def retry_shot_material(db: Session, task, shot_id: str, *, force: bool = False) -> dict:
    """单镜头重试：插图缺图 → 重新生成配图；主播镜头 → 重试失败的 H3 分段。"""
    shot = storyboard_store.get_shot(db, task.id, shot_id)
    readiness = shot_readiness(db, task)
    item = next((entry for entry in readiness["shots"] if entry["shot_id"] == shot_id), None)
    shot_type = str(shot.shot_type or "presenter")
    if shot_type == "broll_image":
        from app.mv import broll

        try:
            broll.generate_shot_broll_image(db, task, shot)
        except HTTPException:
            raise
        except Exception as exc:
            raise biz_error(
                code="comfy_unreachable", http=502, message=f"镜头 {shot.seq} 配图生成失败：{exc}"
            ) from exc
        return {"shot_id": shot_id, "action": "generate_image", "retried_segment_ids": []}
    if shot_type == "presenter":
        failed_ids = list(item["failed_segment_ids"]) if item else []
        if not failed_ids:
            raise biz_error(
                code="digital_shot_no_failed_segment", http=409,
                message="该主播镜头没有失败的视频分段可重试",
            )
        for seg_id in failed_ids:
            service.retry_segment(db, task.id, seg_id, force=force)
        return {"shot_id": shot_id, "action": "retry_segment", "retried_segment_ids": failed_ids}
    raise biz_error(
        code="digital_shot_retry_unsupported", http=422,
        message="该镜头类型不支持自动重试，请手动替换素材",
    )


def _effective_plan(plan: dict, duration_ms: int) -> dict:
    """口播不需要分镜镜头：没有任何 shot 时按「整段主播出镜」补一个隐式镜头。"""
    if plan.get("shots") or duration_ms <= 0:
        return plan
    return {
        **plan,
        "shots": [
            {
                "id": None,
                "seq": 1,
                "shot_type": "presenter",
                "start_ms": 0,
                "end_ms": int(duration_ms),
                "script_text": "",
                "visual_brief": "",
                "caption_text": "",
                "asset_requests": [],
                "image_path": None,
                "video_path": None,
            }
        ],
    }


def ensure_task_captions(db: Session, task, plan: dict | None = None) -> dict:
    """确保口播任务有与口播原文严格对应的字幕轨。

    字幕空或仍是旧版整镜字幕时，按口播文案短句切分 + 音频停顿对齐重建；已对齐/手工字幕保持不动。
    """
    if task.task_type != "digital":
        return plan or {}
    plan = plan or storyboard_store.get_plan(db, task.id)
    duration_ms = int(getattr(task, "audio_duration_ms", 0) or 0)
    script = str(getattr(task, "lyrics", "") or "").strip()
    if not script or duration_ms <= 0:
        return plan
    captions = plan.get("captions") or []
    if captions and not _looks_like_legacy_shot_captions(captions, plan.get("shots") or []):
        return plan
    audio = _resolve_path(getattr(task, "audio_path", None))
    rebuilt = caption_timeline.build_aligned_captions(
        script,
        duration_ms,
        audio,
        max_chars=caption_timeline.max_chars_for_aspect(getattr(task, "aspect_ratio", None)),
    )
    if not rebuilt:
        return plan
    return storyboard_store.save_captions(db, task, rebuilt)


def _looks_like_legacy_shot_captions(captions: list[dict], shots: list[dict]) -> bool:
    """旧版默认字幕：每条字幕与某个镜头的起止时间和整段文案完全一致。"""
    if not captions or not shots:
        return False
    if any(not caption.get("enabled", True) for caption in captions):
        return False
    shot_keys = {
        (int(shot["start_ms"]), int(shot["end_ms"]), str(shot.get("caption_text") or "").strip())
        for shot in shots
    }
    return all(
        (int(caption["start_ms"]), int(caption["end_ms"]), str(caption.get("text") or "").strip())
        in shot_keys
        for caption in captions
    )


def _refresh_legacy_captions(db: Session, task, plan: dict, audio: Path, duration_ms: int) -> dict:
    """旧版按镜头整段铺的字幕在合成前自动重建为短句对齐字幕；手动改过的字幕保持不动。"""
    script = str(getattr(task, "lyrics", "") or "").strip()
    if not script or not _looks_like_legacy_shot_captions(plan["captions"], plan["shots"]):
        return plan
    rebuilt = caption_timeline.build_aligned_captions(
        script,
        duration_ms,
        audio,
        max_chars=caption_timeline.max_chars_for_aspect(getattr(task, "aspect_ratio", None)),
    )
    if not rebuilt:
        return plan
    return storyboard_store.save_captions(db, task, rebuilt)


_render_locks: dict[str, threading.Lock] = {}
_render_locks_guard = threading.Lock()


def _render_lock(task_id: str) -> threading.Lock:
    with _render_locks_guard:
        return _render_locks.setdefault(task_id, threading.Lock())


def render_task_timeline(
    db: Session,
    task,
    *,
    burn_captions: bool = True,
    allow_missing_materials: bool = False,
    progress: Callable[[int, str], None] | None = None,
) -> dict:
    """单任务串行合成入口：同一任务只跑一个合成，避免并发/重试互相覆盖临时文件。"""
    lock = _render_lock(task.id)
    if not lock.acquire(blocking=False):
        raise biz_error(
            code="digital_render_in_progress", http=409, message="成片正在合成中，请稍候"
        )
    try:
        return _render_task_timeline(
            db,
            task,
            burn_captions=burn_captions,
            allow_missing_materials=allow_missing_materials,
            progress=progress,
        )
    finally:
        lock.release()


def _render_task_timeline(
    db: Session,
    task,
    *,
    burn_captions: bool = True,
    allow_missing_materials: bool = False,
    progress: Callable[[int, str], None] | None = None,
) -> dict:
    """按任务分镜合成时间线成片，并把结果写回任务成片字段。

    allow_missing_materials=True 时不再因缺素材硬阻断：缺素材镜头以字幕占位卡合成，
    其余已就绪镜头正常拼接，返回体中附 placeholder_shots 供前端提示。
    progress(percent, stage) 用于向合成任务上报阶段进度（0-100）。
    """
    if task.task_type != "digital":
        raise biz_error(code="digital_task_required", http=422, message="仅数字人口播任务支持时间线合成")
    duration_ms = int(task.audio_duration_ms or 0)
    if duration_ms <= 0:
        raise biz_error(code="digital_timeline_invalid", http=422, message="任务缺少音频时长")
    audio = _resolve_path(task.audio_path)
    if audio is None or not audio.is_file():
        raise biz_error(code="digital_audio_missing", http=409, message="任务主音轨文件缺失")

    def report(percent: int, stage: str) -> None:
        if progress is not None:
            progress(max(0, min(100, int(percent))), stage)

    report(1, "检查分镜与素材")
    plan = ensure_task_captions(db, task, storyboard_store.get_plan(db, task.id))
    plan = _effective_plan(plan, duration_ms)
    shots = plan["shots"]

    segments = []
    for seg in service.list_segments(db, task.id):
        video = _resolve_path(seg.video_path) if seg.video_path else None
        if video is not None and video.is_file():
            segments.append(
                {"seq": seg.seq, "path": str(video), "start_ms": seg.start_ms, "end_ms": seg.end_ms}
            )
    if segments:
        segments.sort(key=lambda item: item["seq"])
    has_presenter_shot = any(shot["shot_type"] == "presenter" for shot in shots)
    if has_presenter_shot and not segments and not allow_missing_materials:
        raise biz_error(
            code="digital_segments_missing", http=409, message="任务还没有生成主播视频片段"
        )

    readiness = shot_readiness(db, task, plan=plan)
    placeholder_shots: list[dict] = []
    if not readiness["ready"]:
        if not allow_missing_materials:
            details = [
                f"第 {entry['seq']} 镜（{entry['shot_type']}）{'/'.join(entry['missing_labels'])}"
                for entry in readiness["missing_shots"]
            ]
            raise biz_error(
                code="digital_shot_material_missing",
                http=422,
                message="部分镜头缺少素材，无法合成：" + "；".join(details),
                missing_shots=[
                    {
                        "shot_id": entry["shot_id"],
                        "seq": entry["seq"],
                        "shot_type": entry["shot_type"],
                        "missing": entry["missing"],
                        "retry_action": entry["retry_action"],
                    }
                    for entry in readiness["missing_shots"]
                ],
            )
        placeholder_shots = [
            {
                "shot_id": entry["shot_id"],
                "seq": entry["seq"],
                "shot_type": entry["shot_type"],
                "missing": entry["missing"],
                "missing_labels": entry["missing_labels"],
            }
            for entry in readiness["missing_shots"]
        ]

    render_shots = []
    for shot in shots:
        item = dict(shot)
        image = _resolve_path(shot.get("image_path")) if shot.get("image_path") else None
        item["image_path"] = str(image) if image is not None and image.is_file() else None
        video = _resolve_path(shot.get("video_path")) if shot.get("video_path") else None
        item["video_path"] = str(video) if video is not None and video.is_file() else None
        render_shots.append(item)

    width, height = service.video_size(task.aspect_ratio)
    # 每次合成使用独立临时目录，避免并发/重试时覆盖同一批 clip 文件导致空产物
    work_dir = service.task_dir(task.id) / "timeline" / f"run_{uuid.uuid4().hex[:10]}"
    out = assembly_output_path(task.id)
    captions = [
        {
            "text": caption["text"],
            "start_ms": caption["start_ms"],
            "end_ms": caption["end_ms"],
            "enabled": caption["enabled"],
        }
        for caption in plan["captions"]
    ]
    produced: Path | None = None
    try:
        produced = digital_render.assemble_digital_timeline(
            render_shots,
            presenter_segments=segments,
            audio=audio,
            audio_duration_ms=duration_ms,
            out=out,
            work_dir=work_dir,
            width=width,
            height=height,
            captions=captions,
            burn_captions=burn_captions,
            allow_placeholder=allow_missing_materials,
            progress=progress,
        )
    except ValueError as exc:
        raise biz_error(code="digital_render_invalid", http=422, message=str(exc)) from exc
    finally:
        # 若成片仍落在临时目录内（无字幕/未烧录场景），需保留该目录；已写到固定输出时才清理
        keep_work_dir = (
            produced is not None and work_dir.resolve() in produced.resolve().parents
        )
        if not keep_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)

    report(99, "校验成片时长")
    actual_ms = mv_media.probe_duration_ms(produced)
    if abs(actual_ms - duration_ms) > digital_render.DURATION_TOLERANCE_MS:
        raise biz_error(
            code="digital_render_duration_mismatch",
            http=422,
            message=f"成片时长 {actual_ms}ms 与音频 {duration_ms}ms 误差超出容差",
        )
    task.output_path = produced.as_posix()
    task.output_duration_ms = actual_ms
    db.commit()
    report(100, "合成完成")
    return {
        "task_id": task.id,
        "output_path": produced.as_posix(),
        "output_url": f"/api/mv/tasks/{task.id}/output",
        "duration_ms": actual_ms,
        "shot_count": len(shots),
        "caption_count": len(captions),
        "burn_captions": burn_captions,
        "placeholder_shots": placeholder_shots,
        "used_placeholder": bool(placeholder_shots),
    }
