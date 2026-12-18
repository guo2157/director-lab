"""系列公共素材库：人工收录 + 同名自动引入。

职责边界：
- `promote_asset`：把某一集 Project 的角色/场景/道具资产复制成系列私有图片快照，
  一条记录 = 名称 + 类型 + 一张图；不建立跨集身份、不维护变体与使用关系。
- `import_matches_for_project`：以**本集项目实体**为单位，按“类型 + 规范化名称”
  精确同名复制公共库图片到本集 Project，并挂到实体指针（仅当指针为空）。
- 引入是快照复制：之后公共库或本集任意一方换图，都不会影响另一方。

纪律：
1. 不做名称模糊匹配，不按名称新建公共条目；收录必须人工触发。
2. 不覆盖本集已生成或已手动选择的资产（指针非空即跳过）。
3. 幂等：同一集重复解析/重复引入不会产生重复资产行。
4. 删除公共库条目只删记录与索引，已引入的集与本集媒体文件保留。
"""
from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.models import (
    Asset,
    Character,
    Project,
    Prop,
    Scene,
    Series,
    SeriesAsset,
    SeriesEntityBinding,
    SeriesEpisode,
    SeriesLibraryAsset,
    VoiceLibrary,
    VoiceProfile,
    ids,
)
from app.models.series_library import SERIES_LIBRARY_ASSET_TYPES
from app.services import errors
from app.services.character_alias import split_entity_alias
from app.services.series import asset_gate_service
from app.services.series.asset_library_service import (
    _attach_asset_to_entity,
    normalize_name,
)

_ENTITY_MODEL = {"character": Character, "scene": Scene, "prop": Prop}
_ENTITY_POINTER = {
    "character": "portrait_asset_id",
    "scene": "baseline_asset_id",
    "prop": "anchor_asset_id",
}
_ENTITY_NAME_COLUMN = {"character": "name", "scene": "title", "prop": "name"}
_TYPE_LABEL = {"character": "角色", "scene": "场景", "prop": "道具"}


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _abs_path(file_path: str | None) -> Path | None:
    if not file_path:
        return None
    path = stored_path(file_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _stored_rel(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd())).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")


def _absolute_thumb(thumb: str | None) -> str | None:
    """缩略图路径可能是相对路径；统一存成与 file_path 同口径的相对路径。"""
    if not thumb:
        return None
    path = stored_path(thumb)
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.exists():
        return None
    return _stored_rel(path)


def _file_stamp(item: SeriesLibraryAsset) -> int:
    """图片副本版本号：替换图片会刷新 mtime，前端据此拿到新 URL 并安全长缓存。"""
    stamps: list[int] = []
    for raw in (item.thumb_path, item.file_path):
        path = _abs_path(raw)
        if path is None:
            continue
        try:
            stamps.append(path.stat().st_mtime_ns)
        except OSError:
            continue
    return max(stamps) if stamps else 0


def _source_payload(source: Asset | None) -> dict[str, Any] | None:
    if source is None:
        return None
    stamp = int(source.updated_at.timestamp()) if source.updated_at else 0
    return {
        "id": source.id,
        "project_id": source.project_id,
        "asset_type": source.asset_type,
        "name": source.name,
        "version": source.version,
        "status": "current",
        "file_path": source.file_path,
        "thumb_path": source.thumb_path,
        "url": f"/api/assets/{source.id}/file?v={stamp}",
        "thumb_url": f"/api/assets/{source.id}/file?thumb=true&v={stamp}",
        "locked": False,
        "created_at": source.updated_at.isoformat() if source.updated_at else "",
        "updated_at": source.updated_at.isoformat() if source.updated_at else "",
    }


def _voice_payload(item: SeriesLibraryAsset) -> dict[str, str | None] | None:
    if item.asset_type != "character" or not item.voice_id:
        return None
    return {
        "voice_library_id": item.voice_library_id,
        "voice_id": item.voice_id,
        "voice_name": item.voice_name or item.voice_id,
    }


def _build_item_payload(item: SeriesLibraryAsset, source: Asset | None) -> dict[str, Any]:
    stamp = _file_stamp(item)
    return {
        "id": item.id,
        "series_id": item.series_id,
        "asset_type": item.asset_type,
        "name": item.name,
        "file_path": item.file_path,
        "thumb_path": item.thumb_path,
        "file_url": f"/api/series/{item.series_id}/library/{item.id}/file?v={stamp}",
        "thumb_url": f"/api/series/{item.series_id}/library/{item.id}/file?thumb=true&v={stamp}",
        "voice": _voice_payload(item),
        "source_episode_id": item.source_episode_id,
        "source_asset_id": item.source_asset_id,
        "source_asset": _source_payload(source),
        "created_at": item.created_at,
    }


def item_payload(db: Session, item: SeriesLibraryAsset) -> dict[str, Any]:
    """公共素材视图；附带源资产（存在时）供前端原位替换/重新生成。"""
    source = db.get(Asset, item.source_asset_id) if item.source_asset_id else None
    return _build_item_payload(item, source)


def items_payload(db: Session, items: list[SeriesLibraryAsset]) -> list[dict[str, Any]]:
    """批量组装列表，源资产一次查询取回，避免逐条 db.get 的 N+1。"""
    source_ids = {item.source_asset_id for item in items if item.source_asset_id}
    sources: dict[str, Asset] = {}
    if source_ids:
        rows = db.query(Asset).filter(Asset.id.in_(source_ids)).all()
        sources = {row.id: row for row in rows}
    return [_build_item_payload(item, sources.get(item.source_asset_id)) for item in items]


def _write_library_file(
    series_id: str, item_id: str, source: Path
) -> tuple[str, str | None]:
    """把图片复制成系列私有副本并生成缩略图，返回 (file_path, thumb_path)。"""
    target = (
        Path(get_settings().media_dir)
        / "series_library"
        / series_id
        / f"{item_id}{source.suffix or '.png'}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    thumb_path: str | None = None
    try:
        from app.services.thumbnail import make_thumb

        thumb_path = _absolute_thumb(make_thumb(str(target), target.stem))
    except Exception:  # noqa: BLE001 - 缩略图失败不影响素材落盘
        thumb_path = None
    return _stored_rel(target), thumb_path


def _write_library_bytes(
    series_id: str, item_id: str, data: bytes, suffix: str
) -> tuple[str, str | None]:
    """上传替换：直接覆盖公共素材的图片副本（不追溯已引入的集）。"""
    target = (
        Path(get_settings().media_dir)
        / "series_library"
        / series_id
        / f"{item_id}{suffix or '.png'}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    thumb_path: str | None = None
    try:
        from app.services.thumbnail import make_thumb

        thumb_path = _absolute_thumb(make_thumb(str(target), target.stem))
    except Exception:  # noqa: BLE001 - 缩略图失败不影响替换
        thumb_path = None
    return _stored_rel(target), thumb_path


def _episode_for_project(
    db: Session, project_id: str | None, series_id: str
) -> SeriesEpisode | None:
    if not project_id:
        return None
    return (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series_id,
            SeriesEpisode.project_id == project_id,
        )
        .first()
    )


def _approved_voice_snapshot(
    db: Session, *, project_id: str, character_id: str
) -> dict[str, str]:
    """取角色已确认的默认音色快照（仅当绑定系统音色库时才有可继承内容）。"""
    rows = (
        db.query(VoiceProfile)
        .filter(
            VoiceProfile.project_id == project_id,
            VoiceProfile.character_id == character_id,
        )
        .order_by(VoiceProfile.is_default.desc(), VoiceProfile.updated_at.desc())
        .all()
    )
    for vp in rows:
        if vp.approved and vp.enabled and vp.voice_id and vp.voice_library_id:
            return {
                "voice_library_id": vp.voice_library_id,
                "voice_id": vp.voice_id,
                "voice_name": vp.voice_name or vp.voice_id,
            }
    return {}


def _character_for_asset(db: Session, asset: Asset) -> Character | None:
    if asset.asset_type != "character":
        return None
    if asset.entity_type == "character" and asset.entity_id:
        ent = db.get(Character, asset.entity_id)
        if ent is not None and ent.project_id == asset.project_id:
            return ent
    row = (
        db.query(Character)
        .filter(
            Character.project_id == asset.project_id,
            Character.portrait_asset_id == asset.id,
        )
        .first()
    )
    if row is not None:
        return row
    return (
        db.query(Character)
        .filter(Character.project_id == asset.project_id, Character.name == asset.name)
        .first()
    )


def _inherit_library_voice(
    db: Session, *, project_id: str, entity: Any, item: SeriesLibraryAsset
) -> bool:
    """新集引入角色时继承公共库音色：仅当本集角色尚无任何 VoiceProfile 时创建。"""
    if item.asset_type != "character" or not item.voice_library_id or not item.voice_id:
        return False
    exists = (
        db.query(VoiceProfile.id)
        .filter(
            VoiceProfile.project_id == project_id,
            VoiceProfile.character_id == entity.id,
        )
        .first()
    )
    if exists is not None:
        return False
    db.add(
        VoiceProfile(
            project_id=project_id,
            character_id=entity.id,
            voice_id=item.voice_id,
            voice_name=item.voice_name or item.voice_id,
            voice_library_id=item.voice_library_id,
            approved=True,
            is_default=True,
            source="inherited",
            match_reason="继承自系列公共资产库",
        )
    )
    db.flush()
    return True


def set_item_voice(
    db: Session, *, series_id: str, item_id: str, voice_library_id: str | None
) -> SeriesLibraryAsset:
    """设置/清除系列公共角色的音色快照；只影响之后新引入的角色，不追溯已引入的集。"""
    item = get_item(db, series_id, item_id)
    if item.asset_type != "character":
        raise errors.invalid_request("只有角色公共素材可以设置音色")
    key = (voice_library_id or "").strip()
    if not key:
        item.voice_library_id = None
        item.voice_id = None
        item.voice_name = None
    else:
        voice = db.get(VoiceLibrary, key)
        if voice is None:
            voice = (
                db.query(VoiceLibrary).filter(VoiceLibrary.voice_code == key).first()
            )
        if voice is None:
            raise errors.biz_error(
                code="voice_library_not_found", http=404, message="系统音色不存在"
            )
        if not voice.enabled:
            raise errors.invalid_request("该音色已停用，不能选择")
        item.voice_library_id = voice.id
        item.voice_id = voice.speaker_id
        item.voice_name = voice.name
    db.commit()
    db.refresh(item)
    return item


def promote_asset(
    db: Session,
    *,
    series: Series,
    asset_id: str,
    name: str | None = None,
) -> SeriesLibraryAsset:
    """把本系列某集项目里的资产收录为公共素材（复制一份图片，不引用原行）。"""
    asset = db.get(Asset, asset_id)
    if asset is None:
        raise errors.biz_error(code="asset_not_found", http=404, message="资产不存在")
    if asset.asset_type not in SERIES_LIBRARY_ASSET_TYPES:
        raise errors.invalid_request(
            f"只有 {SERIES_LIBRARY_ASSET_TYPES} 可作为公共素材收录"
        )
    episode = _episode_for_project(db, asset.project_id, series.id)
    if episode is None:
        raise errors.invalid_request("该资产不属于本连续集的剧集项目，无法收录")

    source = _abs_path(asset.file_path)
    if source is None or not source.exists():
        raise errors.invalid_request("该资产还没有图片文件，无法收录")

    display_name = (name or asset.name or "").strip()[:200]
    normalized = normalize_name(display_name)
    if not normalized:
        raise errors.invalid_request("公共素材必须有名称")

    existing = (
        db.query(SeriesLibraryAsset)
        .filter(
            SeriesLibraryAsset.series_id == series.id,
            SeriesLibraryAsset.asset_type == asset.asset_type,
            SeriesLibraryAsset.normalized_name == normalized,
        )
        .first()
    )
    if existing is not None:
        raise errors.biz_error(
            code="series_library_name_conflict",
            http=409,
            message=(
                f"公共素材库已有同名{_TYPE_LABEL.get(asset.asset_type, '资产')}"
                f"「{existing.name}」，请改名后再收录"
            ),
        )

    item_id = ids.series_library_asset_id()
    file_path, thumb_path = _write_library_file(series.id, item_id, source)

    voice_fields: dict[str, str] = {}
    if asset.asset_type == "character":
        character = _character_for_asset(db, asset)
        if character is not None:
            voice_fields = _approved_voice_snapshot(
                db, project_id=asset.project_id, character_id=character.id
            )

    row = SeriesLibraryAsset(
        id=item_id,
        series_id=series.id,
        asset_type=asset.asset_type,
        name=display_name,
        normalized_name=normalized,
        file_path=file_path,
        thumb_path=thumb_path,
        source_episode_id=episode.id,
        source_asset_id=asset.id,
        created_at=_now(),
        **voice_fields,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def list_items(
    db: Session,
    series_id: str,
    *,
    asset_type: str | None = None,
    keyword: str | None = None,
) -> list[SeriesLibraryAsset]:
    query = db.query(SeriesLibraryAsset).filter(SeriesLibraryAsset.series_id == series_id)
    if asset_type:
        query = query.filter(SeriesLibraryAsset.asset_type == asset_type)
    if keyword:
        needle = normalize_name(keyword)
        if needle:
            query = query.filter(SeriesLibraryAsset.normalized_name.contains(needle))
    return query.order_by(
        SeriesLibraryAsset.asset_type.asc(), SeriesLibraryAsset.name.asc()
    ).all()


def get_item(db: Session, series_id: str, item_id: str) -> SeriesLibraryAsset:
    row = db.get(SeriesLibraryAsset, item_id)
    if row is None or row.series_id != series_id:
        raise errors.biz_error(
            code="series_library_item_not_found", http=404, message="公共素材不存在"
        )
    return row


def rename_item(
    db: Session, *, series_id: str, item_id: str, name: str
) -> SeriesLibraryAsset:
    row = get_item(db, series_id, item_id)
    display_name = (name or "").strip()[:200]
    normalized = normalize_name(display_name)
    if not normalized:
        raise errors.invalid_request("公共素材必须有名称")
    conflict = (
        db.query(SeriesLibraryAsset)
        .filter(
            SeriesLibraryAsset.series_id == series_id,
            SeriesLibraryAsset.asset_type == row.asset_type,
            SeriesLibraryAsset.normalized_name == normalized,
            SeriesLibraryAsset.id != row.id,
        )
        .first()
    )
    if conflict is not None:
        raise errors.biz_error(
            code="series_library_name_conflict",
            http=409,
            message=f"公共素材库已有同名条目「{conflict.name}」，请换一个名称",
        )
    row.name = display_name
    row.normalized_name = normalized
    db.commit()
    db.refresh(row)
    return row


def delete_item(db: Session, *, series_id: str, item_id: str) -> None:
    row = get_item(db, series_id, item_id)
    db.delete(row)
    db.commit()


def replace_item_image(
    db: Session,
    *,
    series_id: str,
    item_id: str,
    data: bytes,
    filename: str | None,
) -> SeriesLibraryAsset:
    """上传替换公共素材图片：只改公共副本与缩略图，不追溯已引入的集。"""
    item = get_item(db, series_id, item_id)
    suffix = Path(filename or "").suffix.lower() or ".png"
    if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        raise errors.invalid_request("仅支持 png / jpg / webp / bmp 图片")
    file_path, thumb_path = _write_library_bytes(series_id, item.id, data, suffix)
    item.file_path = file_path
    item.thumb_path = thumb_path
    db.commit()
    db.refresh(item)
    return item


def sync_project_assets(
    db: Session, project_id: str, *, commit: bool = True, approved_only: bool = True
) -> dict[str, Any]:
    """把本集项目已生成的角色/场景/道具同步进公共素材库。

    - approved_only=True（默认，新流程纪律）：公共库没有同名条目时才复制；
      已有同名条目**不覆盖**，只把本集产物登记为该系列实体的候选版本，等待审核；
    - approved_only=False（历史 legacy_script 兼容路径）：同名条目直接用新产物覆盖；
    - 跳过：由公共库引入的副本（避免自我覆盖）以及没有图片文件的实体。
    """
    episode = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.project_id == project_id)
        .first()
    )
    if episode is None:
        return {"created": 0, "updated": 0, "skipped": 0, "note": "非连续集项目"}
    series = db.get(Series, episode.series_id)
    if series is None:
        return {"created": 0, "updated": 0, "skipped": 0, "note": "连续集不存在"}

    created = 0
    updated = 0
    skipped = 0
    for asset_type, model in _ENTITY_MODEL.items():
        pointer = _ENTITY_POINTER[asset_type]
        name_attr = _ENTITY_NAME_COLUMN[asset_type]
        entities = db.query(model).filter(model.project_id == project_id).all()
        for entity in entities:
            asset = db.get(Asset, getattr(entity, pointer) or "")
            if asset is None or asset.asset_type != asset_type or asset.validity != "current":
                skipped += 1
                continue
            snapshot = dict(asset.input_snapshot or {})
            # 这张图本身就是从公共库引入的快照：不再反向覆盖公共库
            if snapshot.get("source_series_library_asset_id"):
                skipped += 1
                continue
            source = _abs_path(asset.file_path)
            if source is None or not source.exists():
                skipped += 1
                continue

            display_name = str(asset.name or getattr(entity, name_attr) or "").strip()[:200]
            normalized = normalize_name(display_name)
            if not normalized:
                skipped += 1
                continue

            item = (
                db.query(SeriesLibraryAsset)
                .filter(
                    SeriesLibraryAsset.series_id == series.id,
                    SeriesLibraryAsset.asset_type == asset_type,
                    SeriesLibraryAsset.normalized_name == normalized,
                )
                .first()
            )
            if item is None:
                item_id = ids.series_library_asset_id()
                file_path, thumb_path = _write_library_file(series.id, item_id, source)
                voice_fields: dict[str, str] = {}
                if asset_type == "character":
                    voice_fields = _approved_voice_snapshot(
                        db, project_id=project_id, character_id=entity.id
                    )
                db.add(
                    SeriesLibraryAsset(
                        id=item_id,
                        series_id=series.id,
                        asset_type=asset_type,
                        name=display_name,
                        normalized_name=normalized,
                        file_path=file_path,
                        thumb_path=thumb_path,
                        source_episode_id=episode.id,
                        source_asset_id=asset.id,
                        created_at=_now(),
                        **voice_fields,
                    )
                )
                created += 1
            elif approved_only:
                # 同名不覆盖公共副本：只登记为该系列实体的候选版本（等待审核）
                _register_candidate_version(
                    db, series=series, asset=asset, asset_type=asset_type, display_name=display_name
                )
                skipped += 1
            else:
                file_path, thumb_path = _write_library_file(series.id, item.id, source)
                item.file_path = file_path
                item.thumb_path = thumb_path
                item.source_episode_id = episode.id
                item.source_asset_id = asset.id
                updated += 1
    db.flush()
    if commit:
        db.commit()
    return {
        "series_id": series.id,
        "episode_id": episode.id,
        "project_id": project_id,
        "created": created,
        "updated": updated,
        "skipped": skipped,
    }


# ---------------------------------------------------------------- 同名自动引入


def _register_candidate_version(
    db: Session, *, series: Series, asset: Asset, asset_type: str, display_name: str
) -> SeriesAsset | None:
    """同名不覆盖：把本集新产物登记为系列实体候选视觉版本（不改 approved / 公共库）。"""
    normalized = normalize_name(display_name)
    rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series.id,
            SeriesAsset.asset_type == asset_type,
            SeriesAsset.lifecycle_status == "active",
        )
        .all()
    )
    for row in rows:
        keys = {normalize_name(row.canonical_name)}
        keys.update(normalize_name(a) for a in (row.aliases or []))
        if normalized in keys:
            row.canonical_asset_id = asset.id
            row.canonical_asset_version = asset.version
            row.updated_at = _now()
            db.flush()
            return row
    return None


def _entity_candidate_names(
    db: Session, series_id: str, asset_type: str, entity_name: str
) -> set[str]:
    """候选名集合 = {name} ∪ 括号别名 ∪ 匹配系列实体的标准名与别名。"""
    main, bracket_aliases = split_entity_alias(entity_name)
    candidates = {entity_name, main, *bracket_aliases}
    candidates = {c for c in candidates if c and c.strip()}
    norm_candidates = {normalize_name(c) for c in candidates}
    identities = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series_id,
            SeriesAsset.asset_type == asset_type,
            SeriesAsset.lifecycle_status == "active",
        )
        .all()
    )
    for row in identities:
        keys = {normalize_name(row.canonical_name)}
        keys.update(normalize_name(a) for a in (row.aliases or []))
        if keys & norm_candidates:
            candidates.add(row.canonical_name)
            candidates.update(row.aliases or [])
    return {c for c in candidates if c}


def _find_library_item_by_names(
    db: Session,
    *,
    series_id: str,
    asset_type: str,
    candidate_names: set[str],
) -> SeriesLibraryAsset | None:
    norm_names = {normalize_name(n) for n in candidate_names if normalize_name(n)}
    if not norm_names:
        return None
    rows = (
        db.query(SeriesLibraryAsset)
        .filter(
            SeriesLibraryAsset.series_id == series_id,
            SeriesLibraryAsset.asset_type == asset_type,
        )
        .order_by(SeriesLibraryAsset.created_at.asc())
        .all()
    )
    for row in rows:
        if row.normalized_name in norm_names:
            return row
    return None


def bind_series_entities(db: Session, project_id: str, *, commit: bool = True) -> dict[str, Any]:
    """解析确认后把本集项目实体按标准名+别名绑定到系列实体表。

    匹配不上则作为 draft 文字实体进入实体表待确认；已有审核通过图片的实体标记
    skip_generation（本集不再出图）。应在本集 `import_matches_for_project` 之前调用。
    """
    episode = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.project_id == project_id)
        .first()
    )
    if episode is None:
        return {"bound": [], "matched": 0, "created_entities": 0, "note": "非连续集项目"}
    series = db.get(Series, episode.series_id)
    if series is None:
        return {"bound": [], "matched": 0, "created_entities": 0, "note": "连续集不存在"}
    # 先判定基线门：若此刻基线恰好已全部入库，本批新增实体按增量处理
    asset_gate_service.ensure_assets_gate_passed(db, series)
    incremental = series.assets_gate_passed_at is not None
    now = _now()
    existing_entities = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series.id,
            SeriesAsset.lifecycle_status == "active",
            SeriesAsset.entity_status.notin_(("merged", "archived")),
        )
        .all()
    )
    matched = 0
    created_entities = 0
    bound: list[dict[str, Any]] = []
    for asset_type, model in _ENTITY_MODEL.items():
        name_attr = _ENTITY_NAME_COLUMN[asset_type]
        entities = db.query(model).filter(model.project_id == project_id).all()
        for entity in entities:
            entity_name = str(getattr(entity, name_attr) or "").strip()
            if not entity_name:
                continue
            cand_names = {entity_name, *split_entity_alias(entity_name)[1]}
            cand_norms = {normalize_name(c) for c in cand_names if c}
            series_asset = None
            for row in existing_entities:
                if row.asset_type != asset_type:
                    continue
                keys = {normalize_name(row.canonical_name)}
                keys.update(normalize_name(a) for a in (row.aliases or []))
                if keys & cand_norms:
                    series_asset = row
                    break
            if series_asset is None:
                main, bracket_aliases = split_entity_alias(entity_name)
                series_asset = SeriesAsset(
                    id=ids.series_asset_id(),
                    series_id=series.id,
                    asset_id=None,
                    first_episode_id=episode.id,
                    last_seen_episode_id=episode.id,
                    created_at=now,
                    asset_type=asset_type,
                    canonical_name=(main or entity_name)[:200],
                    aliases=bracket_aliases,
                    description=getattr(entity, "description", None),
                    appearance=getattr(entity, "appearance", None),
                    lifecycle_status="active",
                    entity_status="confirmed" if incremental else "draft",
                    is_incremental=incremental,
                    source_chapters=[episode.episode_number],
                    updated_at=now,
                )
                db.add(series_asset)
                db.flush()
                existing_entities.append(series_asset)
                created_entities += 1
            else:
                matched += 1
                series_asset.last_seen_episode_id = episode.id
                if not series_asset.first_episode_id:
                    series_asset.first_episode_id = episode.id
                _appearance = getattr(entity, "appearance", None)
                if _appearance and not series_asset.appearance:
                    series_asset.appearance = _appearance
                series_asset.updated_at = now
            skip_generation = bool(series_asset.approved_asset_version)
            binding = (
                db.query(SeriesEntityBinding)
                .filter(
                    SeriesEntityBinding.episode_id == episode.id,
                    SeriesEntityBinding.entity_type == asset_type,
                    SeriesEntityBinding.entity_id == entity.id,
                )
                .first()
            )
            if binding is None:
                binding = SeriesEntityBinding(
                    id=ids.new_id("seb"),
                    series_id=series.id,
                    episode_id=episode.id,
                    project_id=project_id,
                    entity_type=asset_type,
                    entity_id=entity.id,
                    entity_name=entity_name,
                    series_asset_id=series_asset.id,
                    skip_generation=skip_generation,
                    created_at=now,
                    updated_at=now,
                )
                db.add(binding)
            else:
                binding.entity_name = entity_name
                binding.series_asset_id = series_asset.id
                binding.skip_generation = skip_generation
                binding.updated_at = now
            bound.append(
                {
                    "entity_type": asset_type,
                    "entity_id": entity.id,
                    "entity_name": entity_name,
                    "series_asset_id": series_asset.id,
                    "canonical_name": series_asset.canonical_name,
                    "skip_generation": skip_generation,
                }
            )
    db.flush()
    if commit:
        db.commit()
    return {
        "episode_id": episode.id,
        "series_id": series.id,
        "project_id": project_id,
        "bound": bound,
        "matched": matched,
        "created_entities": created_entities,
    }


def entity_generation_skipped(
    db: Session, project_id: str, entity_type: str, entity_id: str
) -> bool:
    row = (
        db.query(SeriesEntityBinding)
        .filter(
            SeriesEntityBinding.project_id == project_id,
            SeriesEntityBinding.entity_type == entity_type,
            SeriesEntityBinding.entity_id == entity_id,
        )
        .first()
    )
    return bool(row and row.skip_generation)


def _existing_imported_asset(
    db: Session, project_id: str, library_item_id: str
) -> Asset | None:
    rows = (
        db.query(Asset)
        .filter(
            Asset.project_id == project_id,
            Asset.validity == "current",
            Asset.input_snapshot.isnot(None),
        )
        .all()
    )
    for row in rows:
        snapshot = row.input_snapshot or {}
        if snapshot.get("source_series_library_asset_id") == library_item_id:
            return row
    return None


def _next_asset_version(db: Session, project_id: str, asset_type: str, name: str) -> int:
    current = (
        db.query(func.max(Asset.version))
        .filter(
            Asset.project_id == project_id,
            Asset.asset_type == asset_type,
            Asset.name == name,
        )
        .scalar()
    )
    return int(current or 0) + 1


def _copy_library_into_project(
    db: Session,
    *,
    project: Project,
    item: SeriesLibraryAsset,
    asset_type: str,
    name: str,
) -> Asset:
    """把公共素材复制成该集 Project 的一张独立资产（快照，不共享活文件）。"""
    source = _abs_path(item.file_path)
    if source is None or not source.exists():
        raise errors.invalid_request(f"公共素材「{item.name}」的图片文件不存在")

    version = _next_asset_version(db, project.id, asset_type, name)
    asset_id = ids.asset_id()
    target = (
        Path(get_settings().media_dir)
        / "series_library_imports"
        / project.id
        / f"{item.id}_{asset_id}_v{version}{source.suffix or '.png'}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)

    thumb_path: str | None = None
    try:
        from app.services.thumbnail import make_thumb

        thumb_path = _absolute_thumb(make_thumb(str(target), target.stem))
    except Exception:  # noqa: BLE001 - 缩略图失败不影响引入
        thumb_path = None

    row = Asset(
        id=asset_id,
        project_id=project.id,
        asset_type=asset_type,
        name=name[:200],
        version=version,
        file_path=_stored_rel(target),
        thumb_path=thumb_path,
        validity="current",
        review_status=None,
        input_snapshot={
            "source_series_library_asset_id": item.id,
            "source_series_library_name": item.name,
            "source_file_path": item.file_path,
            "imported_at": _now().isoformat(),
        },
        updated_at=_now(),
    )
    db.add(row)
    db.flush()
    return row


def import_matches_for_project(db: Session, project_id: str) -> dict[str, Any]:
    """按同名把公共素材引入本集项目；只填空指针，重复执行幂等。"""
    episode = db.query(SeriesEpisode).filter(SeriesEpisode.project_id == project_id).first()
    if episode is None:
        return {"imported": 0, "skipped": 0, "note": "该项目不属于任何连续集"}
    project = db.get(Project, project_id)
    if project is None or project.deleted_at is not None:
        return {"imported": 0, "skipped": 0, "note": "项目不存在或已删除"}

    imported: list[dict[str, Any]] = []
    skipped = 0
    voice_inherited = 0
    for asset_type, model in _ENTITY_MODEL.items():
        pointer = _ENTITY_POINTER[asset_type]
        name_attr = _ENTITY_NAME_COLUMN[asset_type]
        entities = db.query(model).filter(model.project_id == project_id).all()
        for entity in entities:
            entity_name = str(getattr(entity, name_attr) or "").strip()
            if not entity_name:
                skipped += 1
                continue
            if getattr(entity, pointer):
                skipped += 1
                continue

            # 别名匹配：候选名 = 名称 ∪ 括号别名 ∪ 系列实体标准名与别名
            candidate_names = _entity_candidate_names(
                db, episode.series_id, asset_type, entity_name
            )
            item = _find_library_item_by_names(
                db,
                series_id=episode.series_id,
                asset_type=asset_type,
                candidate_names=candidate_names,
            )
            if item is None:
                continue

            existing = _existing_imported_asset(db, project_id, item.id)
            if existing is not None:
                _attach_asset_to_entity(
                    db,
                    project_id=project_id,
                    asset_type=asset_type,
                    entity_name=entity_name,
                    entity_id=entity.id,
                    local_asset=existing,
                )
                if _inherit_library_voice(
                    db, project_id=project_id, entity=entity, item=item
                ):
                    voice_inherited += 1
                skipped += 1
                continue

            try:
                local = _copy_library_into_project(
                    db, project=project, item=item, asset_type=asset_type, name=entity_name
                )
            except HTTPException:
                skipped += 1
                continue
            attach = _attach_asset_to_entity(
                db,
                project_id=project_id,
                asset_type=asset_type,
                entity_name=entity_name,
                entity_id=entity.id,
                local_asset=local,
            )
            inherited_voice = _inherit_library_voice(
                db, project_id=project_id, entity=entity, item=item
            )
            if inherited_voice:
                voice_inherited += 1
            imported.append(
                {
                    "asset_id": local.id,
                    "asset_type": asset_type,
                    "name": local.name,
                    "library_item_id": item.id,
                    "attached": bool(attach.get("attached")),
                    "voice_inherited": bool(inherited_voice),
                }
            )

    db.commit()
    return {
        "episode_id": episode.id,
        "series_id": episode.series_id,
        "project_id": project_id,
        "imported": len(imported),
        "voice_inherited": voice_inherited,
        "skipped": skipped,
        "items": imported,
    }
