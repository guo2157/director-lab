"""数字人档案库 API（/api/mv/digital/avatars）。

方案 §8：一份档案 = 人物完整画面（composite）+ 人物身份图（portrait）+ 可选场景基准 +
默认音色 + 视觉约束。创建后可以反复用于口播任务，不必每次重传参考图。
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.core.database import get_db
from app.core.machine import get_machine_id
from app.models.audio import VoiceLibrary
from app.models.digital import DigitalAvatarProfile, avatar_profile_id
from app.mv import media as mv_media
from app.services.errors import biz_error

router = APIRouter(prefix="/api/mv/digital/avatars", tags=["mv-digital-avatars"])

SLOTS = ("composite", "portrait", "default_scene")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def avatars_root() -> Path:
    return get_settings().media_dir / "mv" / "avatars"


def _slot_path(row: DigitalAvatarProfile, slot: str) -> str | None:
    return {
        "composite": row.composite_path,
        "portrait": row.portrait_path,
        "default_scene": row.default_scene_path,
    }.get(slot)


def _set_slot(row: DigitalAvatarProfile, slot: str, value: str | None) -> None:
    if slot == "composite":
        row.composite_path = value
    elif slot == "portrait":
        row.portrait_path = value
    elif slot == "default_scene":
        row.default_scene_path = value


def serialize_profile(row: DigitalAvatarProfile) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "status": row.status,
        "visual_prompt": row.visual_prompt or "",
        "voice_library_id": row.voice_library_id,
        "engine": row.engine,
        "engine_metadata": _json_or_empty(row.engine_metadata_json),
        "has_composite": bool(row.composite_path),
        "has_portrait": bool(row.portrait_path),
        "has_default_scene": bool(row.default_scene_path),
        "image_urls": {
            slot: f"/api/mv/digital/avatars/{row.id}/image/{slot}"
            for slot in SLOTS
            if _slot_path(row, slot)
        },
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _json_or_empty(raw: str | None) -> dict:
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _save_image(upload: UploadFile, profile_id: str, slot: str) -> str:
    """校验并保存一张档案素材图，返回相对 media_dir 的存储路径。"""
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
        suffix = ".png"
    directory = avatars_root() / profile_id
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{slot}{suffix}"
    try:
        content = upload.file.read()
    except Exception as exc:
        raise biz_error(code="avatar_image_invalid", http=422, message="档案图片读取失败") from exc
    if not content:
        raise biz_error(code="avatar_image_invalid", http=422, message="档案图片为空")
    target.write_bytes(content)
    try:
        mv_media._validate_reference_image(target)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    # 相对 media_dir 存路径，迁移机器时可整体搬运
    try:
        return target.relative_to(get_settings().media_dir).as_posix()
    except ValueError:
        return target.as_posix()


def _delete_slot_files(row: DigitalAvatarProfile, slot: str) -> None:
    path = _slot_path(row, slot)
    if not path:
        return
    resolved = stored_path(path)
    if not resolved.is_absolute():
        resolved = get_settings().media_dir / resolved
    try:
        resolved.unlink(missing_ok=True)
    except OSError:
        pass


def _get_active(db: Session, profile_id: str) -> DigitalAvatarProfile:
    row = db.get(DigitalAvatarProfile, profile_id)
    if row is None or row.archived:
        raise biz_error(code="avatar_not_found", http=404, message="数字人档案不存在")
    return row


def _validate_name(db: Session, name: str, *, exclude_id: str | None = None) -> str:
    value = (name or "").strip()
    if not value:
        raise biz_error(code="avatar_name_required", http=422, message="请填写档案名称")
    if len(value) > 50:
        raise biz_error(code="avatar_name_too_long", http=422, message="档案名称不能超过 50 字")
    duplicate = db.execute(
        select(DigitalAvatarProfile).where(
            DigitalAvatarProfile.machine_id == get_machine_id(),
            DigitalAvatarProfile.name == value,
            DigitalAvatarProfile.archived == 0,
        )
    ).scalars().first()
    if duplicate is not None and duplicate.id != exclude_id:
        raise biz_error(code="avatar_name_exists", http=409, message=f"已存在同名数字人档案「{value}」")
    return value


def _validate_voice(db: Session, voice_library_id: str | None) -> str | None:
    value = (voice_library_id or "").strip()
    if not value:
        return None
    if db.get(VoiceLibrary, value) is None:
        raise biz_error(code="voice_library_not_found", http=404, message="全局音色不存在")
    return value


@router.get("")
def list_avatars(db: Annotated[Session, Depends(get_db)]) -> dict:
    rows = db.execute(
        select(DigitalAvatarProfile)
        .where(
            DigitalAvatarProfile.machine_id == get_machine_id(),
            DigitalAvatarProfile.archived == 0,
        )
        .order_by(DigitalAvatarProfile.created_at.desc())
    ).scalars().all()
    return {"items": [serialize_profile(row) for row in rows]}


@router.post("", status_code=201)
def create_avatar(
    db: Annotated[Session, Depends(get_db)],
    name: str = Form(...),
    visual_prompt: str | None = Form(default=None),
    voice_library_id: str | None = Form(default=None),
    composite: Annotated[UploadFile | None, File()] = None,
    portrait: Annotated[UploadFile | None, File()] = None,
    default_scene: Annotated[UploadFile | None, File()] = None,
) -> dict:
    value = _validate_name(db, name)
    if composite is None and portrait is None:
        raise biz_error(
            code="avatar_portrait_required",
            http=422,
            message="请至少上传人物完整画面（composite）或人物身份图（portrait）",
        )
    voice_id = _validate_voice(db, voice_library_id)
    profile_id = avatar_profile_id()
    row = DigitalAvatarProfile(
        id=profile_id,
        machine_id=get_machine_id(),
        name=value,
        visual_prompt=(visual_prompt or "").strip()[:2000],
        voice_library_id=voice_id,
        status="ready",
    )
    db.add(row)
    db.flush()
    try:
        for slot, upload in (
            ("composite", composite),
            ("portrait", portrait),
            ("default_scene", default_scene),
        ):
            if upload is None:
                continue
            path = _save_image(upload, profile_id, slot)
            _set_slot(row, slot, path)
        row.status = "ready" if (row.composite_path or row.portrait_path) else "draft"
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(row)
    return serialize_profile(row)


@router.get("/{profile_id}")
def get_avatar(profile_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    return serialize_profile(_get_active(db, profile_id))


@router.patch("/{profile_id}")
def update_avatar(
    profile_id: str,
    db: Annotated[Session, Depends(get_db)],
    name: str | None = Form(default=None),
    visual_prompt: str | None = Form(default=None),
    voice_library_id: str | None = Form(default=None),
    composite: Annotated[UploadFile | None, File()] = None,
    portrait: Annotated[UploadFile | None, File()] = None,
    default_scene: Annotated[UploadFile | None, File()] = None,
    clear_voice: bool = Form(default=False),
    clear_composite: bool = Form(default=False),
    clear_portrait: bool = Form(default=False),
    clear_default_scene: bool = Form(default=False),
) -> dict:
    row = _get_active(db, profile_id)
    if name is not None:
        row.name = _validate_name(db, name, exclude_id=row.id)
    if visual_prompt is not None:
        row.visual_prompt = visual_prompt.strip()[:2000]
    if voice_library_id is not None:
        row.voice_library_id = _validate_voice(db, voice_library_id)
    elif clear_voice:
        row.voice_library_id = None
    for slot, upload, clear in (
        ("composite", composite, clear_composite),
        ("portrait", portrait, clear_portrait),
        ("default_scene", default_scene, clear_default_scene),
    ):
        if upload is not None:
            _delete_slot_files(row, slot)
            _set_slot(row, slot, _save_image(upload, row.id, slot))
        elif clear:
            _delete_slot_files(row, slot)
            _set_slot(row, slot, None)
    row.status = "ready" if (row.composite_path or row.portrait_path) else "draft"
    db.commit()
    db.refresh(row)
    return serialize_profile(row)


@router.delete("/{profile_id}")
def archive_avatar(profile_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    """档案归档（软删除）：列表不再返回，历史任务引用的路径保持可读。"""
    row = _get_active(db, profile_id)
    row.archived = 1
    row.archived_at = _now()
    db.commit()
    return {"id": row.id, "archived": True, "archived_at": row.archived_at.isoformat()}


@router.get("/{profile_id}/image/{slot}")
def get_avatar_image(profile_id: str, slot: str, db: Annotated[Session, Depends(get_db)]):
    if slot not in SLOTS:
        raise biz_error(code="avatar_image_invalid", http=404, message="档案素材类型不支持")
    row = _get_active(db, profile_id)
    path = _slot_path(row, slot)
    if not path:
        raise biz_error(code="avatar_image_not_found", http=404, message="该档案没有这张素材")
    resolved = stored_path(path)
    if not resolved.is_absolute():
        resolved = get_settings().media_dir / resolved
    if not resolved.is_file():
        raise biz_error(code="avatar_image_not_found", http=404, message="档案素材文件缺失")
    return FileResponse(resolved)


def _absolute(path_value: str) -> Path:
    resolved = stored_path(path_value)
    if not resolved.is_absolute():
        resolved = get_settings().media_dir / resolved
    return resolved


def resolve_reference_specs(row: DigitalAvatarProfile) -> list[tuple[str, Path]]:
    """档案 → 任务参考图规格 [(role, path)]：有 composite 就用完整画面；否则 portrait (+ 场景)。"""
    specs: list[tuple[str, Path]] = []
    if row.composite_path:
        specs.append(("composite", _absolute(row.composite_path)))
    else:
        if row.portrait_path:
            specs.append(("portrait", _absolute(row.portrait_path)))
        if row.default_scene_path:
            specs.append(("scene", _absolute(row.default_scene_path)))
    return [(role, path) for role, path in specs if path.is_file()]
