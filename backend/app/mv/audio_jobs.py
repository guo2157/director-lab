"""数字人口播 TTS 音频任务/草稿（持久化）。

背景（方案 §2.5）：原先 job 状态只存在进程内 `mv_progress._DIGITAL_AUDIO`，
重启后查询 404；生成好的 WAV 放在 `media/mv/_uploads`，24h 后会被孤儿清理无条件删除，
用户「已生成未提交」的草稿会静默消失。
本模块把 job 落库，并提供草稿的过期/消费/保护语义：
- running 且进程内已无记录的 job → 判定为重启中断（failed / interrupted），可重试；
- 未消费且未过期的草稿音频由 `protected_upload_names()` 交给孤儿清理豁免；
- 草稿被任务消费时写 `consumed_at` / `consumed_by_task_id`。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.machine import get_machine_id
from app.models.mv import DigitalAudioJob

# 未提交草稿默认保留 72 小时（可通过 settings.mv_digital_audio_draft_ttl_seconds 调整）
DEFAULT_TTL_SECONDS = 72 * 3600


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat().replace("+00:00", "Z")


def draft_ttl_seconds() -> int:
    settings = get_settings()
    value = getattr(settings, "mv_digital_audio_draft_ttl_seconds", DEFAULT_TTL_SECONDS)
    try:
        return max(60, int(value))
    except (TypeError, ValueError):
        return DEFAULT_TTL_SECONDS


def create_job(
    db: Session,
    *,
    job_id: str,
    request: dict,
    ttl_seconds: int | None = None,
) -> DigitalAudioJob:
    now = _now()
    row = DigitalAudioJob(
        id=job_id,
        machine_id=get_machine_id(),
        status="running",
        stage="等待 ComfyUI 执行",
        request_json=json.dumps(request or {}, ensure_ascii=False),
        result_json="{}",
        expires_at=now + timedelta(seconds=ttl_seconds or draft_ttl_seconds()),
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def get_job(db: Session, job_id: str) -> DigitalAudioJob | None:
    return db.get(DigitalAudioJob, job_id)


def finish_success(
    db: Session,
    job_id: str,
    *,
    result: dict,
    audio_path: str,
    audio_hash: str,
    duration_ms: int,
) -> DigitalAudioJob | None:
    row = db.get(DigitalAudioJob, job_id)
    if row is None:
        return None
    row.status = "succeeded"
    row.stage = "音频已生成"
    row.error_code = None
    row.error_message = None
    row.result_json = json.dumps(result or {}, ensure_ascii=False)
    row.audio_path = audio_path
    row.audio_hash = audio_hash
    row.duration_ms = int(duration_ms)
    row.finished_at = _now()
    row.expires_at = row.finished_at + timedelta(seconds=draft_ttl_seconds())
    db.commit()
    return row


def finish_error(
    db: Session,
    job_id: str,
    *,
    error_message: str,
    error_code: str | None = None,
) -> DigitalAudioJob | None:
    row = db.get(DigitalAudioJob, job_id)
    if row is None:
        return None
    row.status = "failed"
    row.stage = "生成失败"
    row.error_code = error_code
    row.error_message = error_message
    row.finished_at = _now()
    db.commit()
    return row


def cancel_job(db: Session, job_id: str) -> DigitalAudioJob | None:
    row = db.get(DigitalAudioJob, job_id)
    if row is None:
        return None
    if row.status == "running":
        row.status = "failed"
        row.stage = "用户已取消"
        row.error_code = "cancelled"
        row.error_message = "用户已取消"
        row.finished_at = _now()
        db.commit()
    return row


def _job_alive_in_memory(job_id: str) -> bool:
    """进程内是否仍有该 job 的运行记录（有则说明不是重启中断）。"""
    from app.mv import progress as mv_progress

    return mv_progress.digital_audio_status(job_id) is not None


def recover_stale(db: Session, row: DigitalAudioJob) -> DigitalAudioJob:
    """running 但进程内已无记录 → 判定为后端重启中断，落成可重试失败。"""
    if row.status != "running":
        return row
    if _job_alive_in_memory(row.id):
        return row
    row.status = "failed"
    row.stage = "后端重启，任务中断"
    row.error_code = "interrupted"
    row.error_message = "后端重启导致音频生成中断，请重新生成"
    row.finished_at = _now()
    db.commit()
    return row


def mark_consumed(db: Session, job_id: str, task_id: str | None = None) -> DigitalAudioJob | None:
    row = db.get(DigitalAudioJob, job_id)
    if row is None:
        return None
    if row.consumed_at is None:
        row.consumed_at = _now()
    if task_id:
        row.consumed_by_task_id = task_id
    db.commit()
    return row


def mark_consumed_by_audio_id(
    db: Session, audio_id: str, task_id: str | None = None
) -> DigitalAudioJob | None:
    """按音频产物 id（digital_tts_xxx）找到对应草稿并标记已消费。"""
    name = f"{audio_id}.wav"
    row = db.execute(
        select(DigitalAudioJob).where(DigitalAudioJob.audio_path == name)
    ).scalars().first()
    if row is None:
        return None
    return mark_consumed(db, row.id, task_id)


def protected_upload_names(db: Session) -> set[str]:
    """仍需保留的草稿音频文件名（未消费、未过期），供孤儿清理豁免。"""
    now = _now()
    rows = db.execute(
        select(DigitalAudioJob).where(
            DigitalAudioJob.audio_path.isnot(None),
            DigitalAudioJob.consumed_at.is_(None),
            DigitalAudioJob.expires_at > now,
        )
    ).scalars().all()
    names: set[str] = set()
    for row in rows:
        path = str(row.audio_path or "").replace("\\", "/")
        if path:
            names.add(path.rsplit("/", 1)[-1])
    return names


def serialize_job(row: DigitalAudioJob) -> dict:
    try:
        result = json.loads(row.result_json or "{}")
    except ValueError:
        result = {}
    try:
        request = json.loads(row.request_json or "{}")
    except ValueError:
        request = {}
    finished = row.finished_at or _now()
    return {
        "job_id": row.id,
        "status": row.status,
        "stage": row.stage or "",
        "error": row.error_message,
        "error_code": row.error_code,
        "result": result or None,
        "request": request,
        "expires_at": _iso(row.expires_at),
        "consumed_at": _iso(row.consumed_at),
        "consumed_by_task_id": row.consumed_by_task_id,
        "created_at": _iso(row.created_at),
        "finished_at": _iso(row.finished_at),
        "started_at": (row.created_at.timestamp() if row.created_at else None),
        "elapsed_ms": max(
            0,
            int((finished - row.created_at).total_seconds() * 1000)
            if row.created_at
            else 0,
        ),
    }
