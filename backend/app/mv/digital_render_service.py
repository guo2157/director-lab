"""数字人口播：按已保存分镜把现有素材装配成片（服务层，纯 ffmpeg，无模型调用）。

入口给 API / 重试逻辑调用：只依赖数据库里的分镜与已生成的段视频、素材图，
因此「合成失败」可以只重跑合成，不必重跑 H3。
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import HTTPException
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


def shot_readiness(db: Session, task) -> dict:
    """渲染前逐镜头体检：缺什么素材、能否单镜重试。

    返回 {task_id, ready, shots:[{shot_id, seq, shot_type, ready, missing, missing_labels,
    retry_action, failed_segment_ids}], missing_shots:[...]}。
    retry_action: "generate_image"（插图缺图，可单镜重绘）/ "retry_segment"（主播镜头有失败分段）。
    """
    if task.task_type != "digital":
        raise biz_error(code="digital_task_required", http=422, message="仅数字人口播任务支持分镜体检")
    plan = storyboard_store.get_plan(db, task.id)
    shots = plan["shots"]
    if not shots:
        raise biz_error(
            code="digital_storyboard_missing", http=409, message="任务还没有分镜计划，请先生成或保存分镜"
        )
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

    readiness = shot_readiness(db, task)
    if not readiness["ready"]:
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
