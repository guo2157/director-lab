"""数字人口播：按已保存分镜把现有素材装配成片（服务层，纯 ffmpeg，无模型调用）。

入口给 API / 重试逻辑调用：只依赖数据库里的分镜与已生成的段视频、素材图，
因此「合成失败」可以只重跑合成，不必重跑 H3。
"""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.mv import digital_render, service, storyboard_store
from app.mv import media as mv_media
from app.services.errors import biz_error

logger = logging.getLogger(__name__)


def _resolve_path(stored: str | None) -> Path | None:
    if not stored:
        return None
    path = stored_path(stored)
    if not path.is_absolute():
        path = get_settings().media_dir / path
    return path


def assembly_output_path(task_id: str) -> Path:
    return service.task_dir(task_id) / "digital_timeline.mp4"


def render_task_timeline(
    db: Session,
    task,
    *,
    burn_captions: bool = True,
) -> dict:
    """按任务分镜合成时间线成片，并把结果写回任务成片字段。"""
    if task.task_type != "digital":
        raise biz_error(code="digital_task_required", http=422, message="仅数字人口播任务支持时间线合成")
    plan = storyboard_store.get_plan(db, task.id)
    shots = plan["shots"]
    if not shots:
        raise biz_error(
            code="digital_storyboard_missing", http=409, message="任务还没有分镜计划，请先生成或保存分镜"
        )
    duration_ms = int(task.audio_duration_ms or 0)
    if duration_ms <= 0:
        raise biz_error(code="digital_timeline_invalid", http=422, message="任务缺少音频时长")
    audio = _resolve_path(task.audio_path)
    if audio is None or not audio.is_file():
        raise biz_error(code="digital_audio_missing", http=409, message="任务主音轨文件缺失")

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
    if has_presenter_shot and not segments:
        raise biz_error(
            code="digital_segments_missing", http=409, message="任务还没有生成主播视频片段"
        )

    render_shots = []
    for shot in shots:
        item = dict(shot)
        image = _resolve_path(shot.get("image_path")) if shot.get("image_path") else None
        item["image_path"] = str(image) if image is not None and image.is_file() else None
        video = _resolve_path(shot.get("video_path")) if shot.get("video_path") else None
        item["video_path"] = str(video) if video is not None and video.is_file() else None
        render_shots.append(item)

    width, height = service.video_size(task.aspect_ratio)
    work_dir = service.task_dir(task.id) / "timeline"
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
        )
    except ValueError as exc:
        raise biz_error(code="digital_render_invalid", http=422, message=str(exc)) from exc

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
    return {
        "task_id": task.id,
        "output_path": produced.as_posix(),
        "output_url": f"/api/mv/tasks/{task.id}/output",
        "duration_ms": actual_ms,
        "shot_count": len(shots),
        "caption_count": len(captions),
        "burn_captions": burn_captions,
    }
