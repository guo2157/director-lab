"""MV（音乐转视频）HTTP API（前缀 /api/mv，main.py 注册）。

V1 边界：独立于主业务队列与资产库；不写 Job / Workflow / Asset。
创建任务（音频上传）在音频阶段接入，其余状态机操作在此提供。
"""
from __future__ import annotations

import logging
import mimetypes
import shutil
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.core.database import get_db
from app.core.machine import get_machine_id
from app.integrations.comfyui import ComfyUIClient, ComfyUIError
from app.music import service as music_service
from app.mv import descriptions as mv_descriptions
from app.mv import media as mv_media
from app.mv import service
from app.models.mv import MvAsset
from app.services.errors import biz_error

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mv", tags=["mv"])


@router.get("/meta")
def get_meta() -> dict:
    settings = get_settings()
    return {
        "enabled": settings.mv_tool_enabled,
        "history_limit": int(settings.mv_history_limit),
        "max_segments": int(settings.mv_max_segments),
        "segment_seconds": service.SEGMENT_SECONDS,
        "segment_frames": service.SEGMENT_FRAMES,
        "min_segment_frames": service.MIN_SEGMENT_FRAMES,
        "max_segment_frames": service.MAX_SEGMENT_FRAMES,
        "max_audio_seconds": float(settings.mv_audio_max_seconds),
        "max_audio_bytes": int(settings.mv_audio_max_bytes),
        "max_references": 3,
    }


@router.get("/tasks")
def list_tasks(limit: int | None = None, db: Session = Depends(get_db)) -> dict:
    tasks = service.list_tasks(db, limit=limit)
    return {
        "items": [
            service.serialize_task(t, service.list_segments(db, t.id), db) for t in tasks
        ]
    }


@router.post("/tasks", status_code=202)
def create_task(
    theme: str | None = Form(default=None),
    lyrics: str | None = Form(default=None),
    audio: UploadFile | None = File(default=None),
    music_task_id: str | None = Form(default=None),
    reference_images: list[UploadFile] | None = File(default=None),
    overwrite_oldest: bool = Form(default=False),
    db: Session = Depends(get_db),
) -> dict:
    """上传音频（或选用音乐历史）+ 画面风格 + 歌词 + 可选参考图，创建 MV 任务。

    画面风格与歌词均必填；选用音乐历史且未显式传 lyrics 时自动使用该音乐歌词。
    音频校验、FFprobe 探测与 FFmpeg 切片均在短事务之外完成；切片在任务创建后
    移入任务目录（media_dir/mv/{task_id}/audio/）。同指纹且非进行中时复用原记录。
    """
    settings = get_settings()
    if not settings.mv_tool_enabled:
        raise biz_error(code="mv_tool_disabled", http=403, message="MV 工具未启用")

    refs = [item for item in (reference_images or []) if item is not None]
    if len(refs) > 3:
        raise biz_error(code="mv_reference_too_many", http=422, message="参考图最多 3 张")

    audio_tmp: Path | None = None
    ref_tmp: list[tuple[Path, str]] = []
    slice_dir: Path | None = None
    music_title: str | None = None
    try:
        if audio is not None and audio.filename:
            audio_tmp, audio_hash, audio_size = mv_media.save_audio_upload(audio)
            audio_source = "upload"
        elif music_task_id:
            music_task = music_service.get_task(db, music_task_id)
            if music_task.machine_id and music_task.machine_id != get_machine_id():
                raise biz_error(code="music_task_not_found", http=404, message="音乐任务不存在")
            if music_task.status != "succeeded" or not music_task.audio_path:
                raise biz_error(code="mv_audio_invalid", http=422, message="所选音乐尚未生成完成")
            source = stored_path(music_task.audio_path)
            audio_tmp, audio_hash, audio_size = mv_media.copy_music_audio(source)
            audio_source = "music"
            music_title = music_task.title
            if lyrics is None:
                lyrics = music_task.lyrics or ""
        else:
            raise biz_error(code="invalid_request", http=400, message="请上传音频或选择一条音乐历史")

        lyrics = service.validate_lyrics(lyrics)
        theme = service.validate_theme(theme or "")

        info = mv_media.probe_audio(audio_tmp)
        plan = mv_media.build_segment_plan(total_duration_ms=info.duration_ms)
        if len(plan) > int(settings.mv_max_segments):
            raise biz_error(
                code="mv_audio_too_long",
                http=422,
                message=f"音频过长，最多生成 {settings.mv_max_segments} 段，请裁短后重试",
            )

        # LLM 演化恰好 N 段描述：失败自动模板兜底，不阻塞任务创建。
        for item, description in zip(
            plan, mv_descriptions.generate_segment_descriptions(theme, plan, lyrics)
        ):
            item["description"] = description

        for item in refs:
            ref_tmp.append(mv_media.save_reference_upload(item))

        # 切片先写临时目录，避免长时间占用任务目录；创建成功后整体移入。
        slice_dir = mv_media.uploads_dir() / f"slices_{uuid.uuid4().hex}"
        mv_media.slice_audio(audio_tmp, slice_dir, plan)

        task = service.create_task(
            db,
            audio_tmp_path=audio_tmp,
            audio_hash=audio_hash,
            audio_source=audio_source,
            audio_duration_ms=info.duration_ms,
            audio_size_bytes=audio_size,
            theme=theme,
            lyrics=lyrics,
            reference_tmp_paths=ref_tmp,
            segment_seconds=service.SEGMENT_SECONDS,
            segment_frames=service.SEGMENT_FRAMES,
            segment_plan=plan,
            music_task_id=music_task_id,
            music_title=music_title,
            overwrite_oldest=overwrite_oldest,
        )

        dest = service.task_dir(task.id) / "audio"
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        shutil.move(str(slice_dir), str(dest))
        slice_dir = None
        return service.serialize_task(task, service.list_segments(db, task.id), db)
    finally:
        if slice_dir is not None and slice_dir.exists():
            shutil.rmtree(slice_dir, ignore_errors=True)
        for path in [audio_tmp, *(path for path, _ in ref_tmp)]:
            if path is not None:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError:
                    pass


@router.get("/tasks/{task_id}")
def get_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    task = service.get_task(db, task_id)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.delete("/tasks/{task_id}")
def delete_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    service.delete_task(db, task_id)
    return {"ok": True, "task_id": task_id}


@router.post("/tasks/{task_id}/keyframes/confirm")
def confirm_keyframes(task_id: str, db: Session = Depends(get_db)) -> dict:
    task = service.confirm_keyframes(db, task_id)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/keyframes/regenerate")
def regenerate_keyframes(
    task_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    force = bool((payload or {}).get("force"))
    task = service.regenerate_keyframes(db, task_id, force=force)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/segments/{segment_id}/retry")
def retry_segment(
    task_id: str,
    segment_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    force = bool((payload or {}).get("force"))
    task = service.retry_segment(db, task_id, segment_id, force=force)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/concat/retry")
def retry_concatenation(task_id: str, db: Session = Depends(get_db)) -> dict:
    """拼接阶段失败后重新拼接：复用已成功的分段视频，不再占用显卡。"""
    task = service.retry_concatenation(db, task_id)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    task, remote = service.cancel_task(db, task_id)
    for item in remote:
        try:
            ComfyUIClient(item["instance_url"]).cancel_prompt(item["prompt_id"])
        except ComfyUIError as exc:  # 远端已结束 / 不可达：本地取消仍然生效
            logger.warning("MV 取消远端任务失败 %s: %s", item["prompt_id"], exc.message)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


def _resolve_media(stored: str | None) -> Path | None:
    """把落库路径解析为绝对路径，并限制在 media_dir 内（防路径穿越）。"""
    if not stored:
        return None
    media_root = get_settings().media_dir.resolve()
    path = Path(stored_path(stored)).resolve()
    try:
        path.relative_to(media_root)
    except ValueError:
        return None
    return path if path.is_file() else None


def _media_response(
    path: Path, *, filename: str | None, fallback_type: str
) -> FileResponse:
    media_type = mimetypes.guess_type(path.name)[0] or fallback_type
    return FileResponse(path, media_type=media_type, filename=filename)


def _get_segment(db: Session, task_id: str, segment_id: str):
    task = service.get_task(db, task_id)
    for seg in service.list_segments(db, task.id):
        if seg.id == segment_id:
            return seg
    raise biz_error(code="mv_segment_not_found", http=404, message="MV 分段不存在")


@router.get("/tasks/{task_id}/audio")
def get_task_audio(task_id: str, download: int = 0, db: Session = Depends(get_db)):
    task = service.get_task(db, task_id)
    path = _resolve_media(task.audio_path)
    if path is None:
        raise biz_error(code="mv_audio_not_found", http=404, message="音频文件不存在")
    filename = f"mv_{task.id}{path.suffix or '.wav'}" if download else None
    return _media_response(path, filename=filename, fallback_type="audio/mpeg")


@router.get("/tasks/{task_id}/references/{index}")
def get_reference(task_id: str, index: int, db: Session = Depends(get_db)):
    task = service.get_task(db, task_id)
    paths = service.reference_paths(task)
    if index < 0 or index >= len(paths):
        raise biz_error(code="mv_reference_not_found", http=404, message="参考图不存在")
    path = _resolve_media(paths[index])
    if path is None:
        raise biz_error(code="mv_reference_not_found", http=404, message="参考图不存在")
    return _media_response(path, filename=None, fallback_type="image/png")


@router.get("/tasks/{task_id}/assets/{asset_id}/image")
def get_task_asset_image(task_id: str, asset_id: str, db: Session = Depends(get_db)):
    service.get_task(db, task_id)
    asset = db.get(MvAsset, asset_id)
    if asset is None or asset.task_id != task_id:
        raise biz_error(code="mv_asset_not_found", http=404, message="形象资产不存在")
    path = _resolve_media(asset.image_path)
    if path is None:
        raise biz_error(code="mv_asset_not_found", http=404, message="形象资产图不存在")
    return _media_response(path, filename=None, fallback_type="image/png")


@router.get("/tasks/{task_id}/segments/{segment_id}/keyframe")
def get_segment_keyframe(
    task_id: str, segment_id: str, db: Session = Depends(get_db)
):
    seg = _get_segment(db, task_id, segment_id)
    path = _resolve_media(seg.keyframe_path)
    if path is None:
        raise biz_error(code="mv_keyframe_not_found", http=404, message="关键帧不存在")
    return _media_response(path, filename=None, fallback_type="image/png")


@router.get("/tasks/{task_id}/segments/{segment_id}/video")
def get_segment_video(
    task_id: str, segment_id: str, download: int = 0, db: Session = Depends(get_db)
):
    seg = _get_segment(db, task_id, segment_id)
    path = _resolve_media(seg.video_path)
    if path is None:
        raise biz_error(code="mv_video_not_found", http=404, message="分段视频不存在")
    filename = f"mv_{seg.id}{path.suffix or '.mp4'}" if download else None
    return _media_response(path, filename=filename, fallback_type="video/mp4")


@router.get("/tasks/{task_id}/output")
def get_task_output(task_id: str, download: int = 0, db: Session = Depends(get_db)):
    task = service.get_task(db, task_id)
    path = _resolve_media(task.output_path)
    if path is None:
        raise biz_error(code="mv_output_not_found", http=404, message="成片不存在或尚未生成")
    filename = f"mv_{task.id}.mp4" if download else None
    return _media_response(path, filename=filename, fallback_type="video/mp4")
