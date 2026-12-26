"""数字人口播分镜/字幕落库（digital_shot / digital_caption）。

职责：
- `save_plan`：把（可能由 LLM 生成、用户编辑过的）分镜与字幕写入任务，写前做硬校验
  （时间不越界、不重叠、镜头类型合法）；替换式保存（旧行删除）。
- `get_plan`：按 seq / start_ms 返回镜头与字幕。
- `update_shot`：单镜头编辑后重算整表校验，任何非法改动整体拒绝（不留下半套脏数据）。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.models.digital import DigitalCaption, DigitalShot
from app.mv import caption_timeline
from app.mv import storyboard as sb
from app.services.errors import biz_error

EDITABLE_SHOT_FIELDS = ("shot_type", "start_ms", "end_ms", "script_text", "visual_brief", "caption_text")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def serialize_shot(row: DigitalShot) -> dict:
    try:
        asset_requests = json.loads(row.asset_requests_json or "[]")
    except ValueError:
        asset_requests = []
    return {
        "id": row.id,
        "task_id": row.task_id,
        "seq": row.seq,
        "shot_type": row.shot_type,
        "start_ms": row.start_ms,
        "end_ms": row.end_ms,
        "script_text": row.script_text,
        "visual_brief": row.visual_brief,
        "caption_text": row.caption_text,
        "asset_requests": asset_requests,
        "reason": row.reason,
        "status": row.status,
        "attempts": row.attempts,
        "provider": row.provider,
        "workflow_id": row.workflow_id,
        "image_path": row.image_path,
        "video_path": row.video_path,
        "image_url": f"/api/mv/tasks/{row.task_id}/shots/{row.id}/image" if row.image_path else None,
        "video_url": f"/api/mv/tasks/{row.task_id}/shots/{row.id}/video" if row.video_path else None,
        "error_code": row.error_code,
        "error_message": row.error_message,
    }


def serialize_caption(row: DigitalCaption) -> dict:
    try:
        style = json.loads(row.style_json or "{}")
    except ValueError:
        style = {}
    return {
        "id": row.id,
        "task_id": row.task_id,
        "shot_id": row.shot_id,
        "start_ms": row.start_ms,
        "end_ms": row.end_ms,
        "text": row.text,
        "style": style,
        "enabled": bool(row.enabled),
        "source": row.source,
        "confidence": row.confidence,
    }


def has_plan(db: Session, task_id: str) -> bool:
    """任务是否已有分镜（任意镜头行）。"""
    row = db.execute(
        select(DigitalShot.id).where(DigitalShot.task_id == task_id).limit(1)
    ).first()
    return row is not None


def get_plan(db: Session, task_id: str) -> dict:
    shots = db.execute(
        select(DigitalShot).where(DigitalShot.task_id == task_id).order_by(DigitalShot.seq)
    ).scalars().all()
    captions = db.execute(
        select(DigitalCaption)
        .where(DigitalCaption.task_id == task_id)
        .order_by(DigitalCaption.start_ms, DigitalCaption.end_ms)
    ).scalars().all()
    return {
        "task_id": task_id,
        "shots": [serialize_shot(row) for row in shots],
        "captions": [serialize_caption(row) for row in captions],
        "captions_srt": sb.to_srt([serialize_caption(row) for row in captions]),
    }


def _duration_ms_of(task) -> int:
    duration = int(getattr(task, "audio_duration_ms", 0) or 0)
    if duration <= 0:
        raise biz_error(
            code="digital_timeline_invalid", http=422, message="任务缺少音频时长，无法保存分镜"
        )
    return duration


def _resolve_audio_path(task) -> Path | None:
    stored = getattr(task, "audio_path", None)
    if not stored:
        return None
    path = stored_path(stored)
    if not path.is_absolute():
        path = path if path.is_file() else get_settings().media_dir / path
    return path if path.is_file() else None


def _default_captions(task, shots: list[dict], duration_ms: int) -> list[dict]:
    """自动字幕：有口播文案时只从原文按短句切分并对齐，保证字幕与口播逐字一致、一一对应。

    有文案时严禁退回镜头级 caption_text（可能被分镜模型改写或整段合并，导致字幕与语音对不上）；
    仅上传音频且没有文案的任务才退回按镜头生成。
    """
    script = str(getattr(task, "lyrics", "") or "").strip()
    if script:
        return caption_timeline.build_aligned_captions(
            script,
            duration_ms,
            _resolve_audio_path(task),
            max_chars=caption_timeline.max_chars_for_aspect(getattr(task, "aspect_ratio", None)),
        )
    return [
        {
            "text": shot["caption_text"],
            "start_ms": shot["start_ms"],
            "end_ms": shot["end_ms"],
            "source": "tts",
        }
        for shot in shots
        if shot.get("caption_text")
    ]


def save_plan(db: Session, task, shots: list[dict], captions: list[dict] | None = None) -> dict:
    """替换式保存分镜与字幕（先整体校验，再落库）。"""
    duration = _duration_ms_of(task)
    validated = sb.validate_shots(shots, duration)
    if captions is None:
        captions = _default_captions(task, validated, duration)
    validated_captions = sb.validate_captions(captions, duration)

    db.execute(delete(DigitalCaption).where(DigitalCaption.task_id == task.id))
    db.execute(delete(DigitalShot).where(DigitalShot.task_id == task.id))
    now = _now()
    shot_rows: list[DigitalShot] = []
    for shot in validated:
        row = DigitalShot(
            task_id=task.id,
            seq=shot["seq"],
            shot_type=shot["shot_type"],
            start_ms=shot["start_ms"],
            end_ms=shot["end_ms"],
            script_text=shot["script_text"],
            visual_brief=shot["visual_brief"],
            caption_text=shot["caption_text"],
            asset_requests_json=json.dumps(shot.get("asset_requests") or [], ensure_ascii=False),
            reason=shot.get("reason") or "",
            status="planned",
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        shot_rows.append(row)
    db.flush()
    # 字幕按时间最近匹配到镜头（可选关联）
    for caption in validated_captions:
        shot_id = None
        for shot in shot_rows:
            if shot.start_ms <= caption["start_ms"] < shot.end_ms:
                shot_id = shot.id
                break
        db.add(
            DigitalCaption(
                task_id=task.id,
                shot_id=shot_id,
                start_ms=caption["start_ms"],
                end_ms=caption["end_ms"],
                text=caption["text"],
                style_json=json.dumps(caption.get("style_json") or {}, ensure_ascii=False),
                enabled=1 if caption.get("enabled", True) else 0,
                source=caption.get("source") or "manual",
                created_at=now,
                updated_at=now,
            )
        )
    db.commit()
    return get_plan(db, task.id)


def update_shot(db: Session, task, shot_id: str, fields: dict) -> dict:
    """单镜头编辑：合并字段后重跑整表校验，通过才落库（避免留下半套非法时间线）。"""
    row = db.get(DigitalShot, shot_id)
    if row is None or row.task_id != task.id:
        raise biz_error(code="digital_shot_not_found", http=404, message="镜头不存在")
    unknown = [key for key in fields if key not in EDITABLE_SHOT_FIELDS]
    if unknown:
        raise biz_error(
            code="digital_shot_field_unsupported",
            http=422,
            message=f"镜头字段不支持编辑：{', '.join(unknown)}",
        )
    duration = _duration_ms_of(task)
    rows = db.execute(
        select(DigitalShot).where(DigitalShot.task_id == task.id).order_by(DigitalShot.start_ms, DigitalShot.end_ms)
    ).scalars().all()
    shots: list[dict] = []
    for item in rows:
        shot = serialize_shot(item)
        if item.id == shot_id:
            shot.update({key: value for key, value in fields.items() if value is not None})
        shots.append(shot)
    validated = sb.validate_shots(shots, duration)
    # 校验后按时间顺序与数据库行一一对应（validate_shots 已排序并重编 seq）
    ordered_rows = sorted(rows, key=lambda item: (item.start_ms, item.end_ms))
    for item, db_row in zip(validated, ordered_rows, strict=False):
        db_row.seq = item["seq"]
        db_row.shot_type = item["shot_type"]
        db_row.start_ms = item["start_ms"]
        db_row.end_ms = item["end_ms"]
        db_row.script_text = item["script_text"]
        db_row.visual_brief = item["visual_brief"]
        db_row.caption_text = item["caption_text"]
        db_row.updated_at = _now()
        if db_row.id == shot_id:
            target_id = db_row.id
    db.commit()
    result = db.get(DigitalShot, target_id or shot_id)
    return serialize_shot(result)


def get_shot(db: Session, task_id: str, shot_id: str) -> DigitalShot:
    row = db.get(DigitalShot, shot_id)
    if row is None or row.task_id != task_id:
        raise biz_error(code="digital_shot_not_found", http=404, message="镜头不存在")
    return row


def set_shot_material(
    db: Session,
    task_id: str,
    shot_id: str,
    *,
    image_path: str | None = None,
    video_path: str | None = None,
) -> DigitalShot:
    """绑定/清除镜头的图片或视频素材（供 B-roll 镜头合成使用）。"""
    row = get_shot(db, task_id, shot_id)
    if row.shot_type == "presenter" and image_path is not None:
        raise biz_error(
            code="digital_shot_material_invalid", http=422, message="主播镜头不支持绑定图片素材"
        )
    if image_path is not None:
        row.image_path = image_path
    if video_path is not None:
        row.video_path = video_path
    row.updated_at = _now()
    db.commit()
    return row


def _match_shot_id(shots: list[DigitalShot], start_ms: int) -> str | None:
    for shot in shots:
        if shot.start_ms <= start_ms < shot.end_ms:
            return shot.id
    return None


def _rewrite_captions(db: Session, task_id: str, caption_rows: list[dict], shots: list[DigitalShot]) -> None:
    db.execute(delete(DigitalCaption).where(DigitalCaption.task_id == task_id))
    now = _now()
    for caption in caption_rows:
        db.add(
            DigitalCaption(
                task_id=task_id,
                shot_id=_match_shot_id(shots, caption["start_ms"]),
                start_ms=caption["start_ms"],
                end_ms=caption["end_ms"],
                text=caption["text"],
                style_json=json.dumps(caption.get("style_json") or {}, ensure_ascii=False),
                enabled=1 if caption.get("enabled", True) else 0,
                source=caption.get("source") or "manual",
                created_at=now,
                updated_at=now,
            )
        )
    db.commit()


def _shots_of(db: Session, task_id: str) -> list[DigitalShot]:
    return list(
        db.execute(
            select(DigitalShot).where(DigitalShot.task_id == task_id).order_by(DigitalShot.seq)
        ).scalars()
    )


def save_captions(db: Session, task, captions: list[dict]) -> dict:
    """整轨替换字幕（整体校验不重叠/不越界后落库）。"""
    duration = _duration_ms_of(task)
    validated = sb.validate_captions(captions, duration)
    shots = _shots_of(db, task.id)
    _rewrite_captions(db, task.id, validated, shots)
    return get_plan(db, task.id)


CAPTION_EDITABLE_FIELDS = ("text", "start_ms", "end_ms", "enabled")


def update_caption(db: Session, task, caption_id: str, fields: dict) -> dict:
    """单条字幕局部修改：合并后整轨重校验，非法整体拒绝（不半写入）。"""
    row = db.get(DigitalCaption, caption_id)
    if row is None or row.task_id != task.id:
        raise biz_error(code="digital_caption_not_found", http=404, message="字幕不存在")
    unknown = [key for key in fields if key not in CAPTION_EDITABLE_FIELDS]
    if unknown:
        raise biz_error(
            code="digital_caption_field_unsupported",
            http=422,
            message=f"字幕字段不支持修改：{', '.join(sorted(unknown))}",
        )
    duration = _duration_ms_of(task)
    shots = _shots_of(db, task.id)
    merged = []
    for item in get_plan(db, task.id)["captions"]:
        data = {
            "start_ms": item["start_ms"],
            "end_ms": item["end_ms"],
            "text": item["text"],
            "enabled": item["enabled"],
            "source": item["source"],
            "style_json": item.get("style") or {},
        }
        if item["id"] == caption_id:
            data.update(fields)
        merged.append(data)
    validated = sb.validate_captions(merged, duration)
    _rewrite_captions(db, task.id, validated, shots)
    return get_plan(db, task.id)
