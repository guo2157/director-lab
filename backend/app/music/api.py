"""音乐小工具 HTTP API（前缀 /api/music，main.py 注册）。

V1 边界：单曲生成 + 预览/下载 + 本地历史；不写资产库、不进 Job/Workflow 表。
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.core.database import get_db
from app.integrations.comfyui import ComfyUIClient, ComfyUIError
from app.music import catalog, executor, service
from app.services.errors import biz_error

router = APIRouter(prefix="/api/music", tags=["music"])


@router.get("/meta")
def get_meta() -> dict:
    settings = get_settings()
    return catalog.meta_payload(
        enabled=settings.music_tool_enabled,
        default_duration=int(settings.music_default_duration_seconds),
        max_duration=int(settings.music_max_duration_seconds),
        history_limit=int(settings.music_history_limit),
    )


@router.post("/expand-caption")
def expand_caption(payload: dict) -> dict:
    return {"caption": service.expand_caption(payload or {})}


@router.post("/lyrics/tags")
def insert_lyrics_tags(payload: dict) -> dict:
    return {"lyrics": service.insert_lyrics_tags(payload or {})}


@router.post("/tasks", status_code=202)
def create_task(payload: dict, db: Session = Depends(get_db)) -> dict:
    task = service.create_task(db, payload or {})
    return service.serialize_task(task)


@router.get("/tasks")
def list_tasks(
    limit: int | None = None,
    session_id: str | None = None,
    db: Session = Depends(get_db),
) -> dict:
    tasks = service.list_tasks(db, limit=limit, session_id=session_id)
    return {"items": [service.serialize_task(t) for t in tasks]}


@router.get("/tasks/{task_id}")
def get_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    return service.serialize_task(service.get_task(db, task_id))


@router.delete("/tasks/{task_id}")
def delete_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    service.delete_task(db, task_id)
    return {"ok": True, "task_id": task_id}


@router.post("/tasks/{task_id}/retry", status_code=202)
def retry_task(task_id: str, payload: dict | None = None, db: Session = Depends(get_db)) -> dict:
    task = service.retry_task(db, task_id, payload)
    return service.serialize_task(task)


@router.post("/tasks/{task_id}/resume", status_code=202)
def resume_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    """超时/中断后继续等待同一个远端任务，不重新提交。"""
    task = service.get_task(db, task_id)
    if task.status == "running":
        raise biz_error(code="music_task_inflight", http=409, message="任务正在等待中，请稍候")
    if not task.prompt_id or not task.instance_url:
        raise biz_error(code="remote_task_missing", http=409, message="该任务没有可继续等待的远端任务")

    client = ComfyUIClient(task.instance_url)
    try:
        history = client.get_history(task.prompt_id)
        if history is None:
            queue = client.get_queue() or {}
            entries = list(queue.get("queue_running") or []) + list(queue.get("queue_pending") or [])
            ids = {entry[1] for entry in entries if isinstance(entry, list) and len(entry) > 1}
            if task.prompt_id not in ids:
                raise biz_error(
                    code="remote_task_lost",
                    http=409,
                    message="远端任务已结束或丢失，请点「重试」重新生成",
                )
    except ComfyUIError as exc:
        raise biz_error(code=exc.code, http=502, message=exc.message)

    service.mark_resuming(db, task_id)
    executor.start_resume(task_id, task.instance_url, task.prompt_id)
    return service.serialize_task(service.get_task(db, task_id))


@router.post("/tasks/{task_id}/cancel")
def cancel_remote_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    """取消远端仍在执行的任务，并标记为已取消。"""
    task = service.get_task(db, task_id)
    if not task.prompt_id or not task.instance_url:
        raise biz_error(code="remote_task_missing", http=409, message="该任务没有可取消的远端任务")
    try:
        ComfyUIClient(task.instance_url).cancel_prompt(task.prompt_id)
    except ComfyUIError as exc:
        raise biz_error(code=exc.code, http=502, message=exc.message)
    return service.serialize_task(service.mark_cancelled(db, task_id))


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


@router.get("/tasks/{task_id}/audio")
def get_audio(task_id: str, download: int = 0, db: Session = Depends(get_db)):
    task = service.get_task(db, task_id)
    path = _resolve_media(task.audio_path)
    if path is None:
        raise biz_error(code="music_audio_not_found", http=404, message="音频文件不存在或尚未生成")
    filename = f"music_{task.id}{path.suffix or '.mp3'}" if download else None
    # 按实际后缀推断 MIME：mock 产物是 WAV，硬编码 audio/mpeg 会让浏览器
    # 按 MP3 解析而播不出声（真实产物也可能是 wav）。推断不出时回退 audio/mpeg，
    # 与 mv/api.py 的 _media_response 保持同一策略。
    media_type = mimetypes.guess_type(path.name)[0] or "audio/mpeg"
    return FileResponse(path, media_type=media_type, filename=filename)


@router.get("/tasks/{task_id}/waveform")
def get_waveform(task_id: str, db: Session = Depends(get_db)):
    task = service.get_task(db, task_id)
    path = _resolve_media(task.waveform_path)
    if path is None:
        raise biz_error(code="music_waveform_not_found", http=404, message="波形图不存在")
    return FileResponse(path, media_type="image/png")
