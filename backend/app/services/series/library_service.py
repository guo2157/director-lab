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
    SeriesEpisode,
    SeriesLibraryAsset,
    ids,
)
from app.models.series_library import SERIES_LIBRARY_ASSET_TYPES
from app.services import errors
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


def item_payload(db: Session, item: SeriesLibraryAsset) -> dict[str, Any]:
    """公共素材视图；附带源资产（存在时）供前端原位替换/重新生成。"""
    source = db.get(Asset, item.source_asset_id) if item.source_asset_id else None
    source_payload = None
    if source is not None:
        stamp = int(source.updated_at.timestamp()) if source.updated_at else 0
        source_payload = {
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
    return {
        "id": item.id,
        "series_id": item.series_id,
        "asset_type": item.asset_type,
        "name": item.name,
        "file_path": item.file_path,
        "thumb_path": item.thumb_path,
        "file_url": f"/api/series/{item.series_id}/library/{item.id}/file",
        "thumb_url": f"/api/series/{item.series_id}/library/{item.id}/file?thumb=true",
        "source_episode_id": item.source_episode_id,
        "source_asset_id": item.source_asset_id,
        "source_asset": source_payload,
        "created_at": item.created_at,
    }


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
        raise errors.invalid_request("该资产不属于本系列的剧集项目，无法收录")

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


def sync_project_assets(db: Session, project_id: str, *, commit: bool = True) -> dict[str, Any]:
    """把本集项目已生成的角色/场景/道具全部同步进公共素材库。

    - 新建：公共库没有同名条目时复制一份图片；
    - 更新：已有同名条目时用本集最新产物覆盖公共副本（重新生成后自动生效）；
    - 跳过：由公共库引入的副本（避免自我覆盖）以及没有图片文件的实体。

    由生成任务成功、解析确认等时机调用，保证“只要某集产出了资产，公共库就有”。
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
        return {"created": 0, "updated": 0, "skipped": 0, "note": "系列不存在"}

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
                    )
                )
                created += 1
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

            item = (
                db.query(SeriesLibraryAsset)
                .filter(
                    SeriesLibraryAsset.series_id == episode.series_id,
                    SeriesLibraryAsset.asset_type == asset_type,
                    SeriesLibraryAsset.normalized_name == normalize_name(entity_name),
                )
                .first()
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
            imported.append(
                {
                    "asset_id": local.id,
                    "asset_type": asset_type,
                    "name": local.name,
                    "library_item_id": item.id,
                    "attached": bool(attach.get("attached")),
                }
            )

    db.commit()
    return {
        "episode_id": episode.id,
        "series_id": episode.series_id,
        "project_id": project_id,
        "imported": len(imported),
        "skipped": skipped,
        "items": imported,
    }
