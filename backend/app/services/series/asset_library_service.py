"""系列公共资产库服务（V5）：身份、变体、跨 Project 复用与生命周期。

分层（禁止混淆）：
- `SeriesAsset`：系列稳定身份（规范名/别名/生命周期/默认视觉版本）。
- `SeriesAssetVariant`：同一身份下的视觉变体，指向真实 Project 资产版本。
- `EpisodeAssetRef`：某集实际使用的资产版本（钉版本），不是剧情状态。

跨 Project 复用（计划 §4，定稿方案）：
目标 Project 使用系列资产时，创建一条**本 Project 的本地 Asset 行**：
1. 版本钉死：记录源资产 ID / 版本 / 内容 hash，不跟随源后续覆盖。
2. 媒体快照复制：文件复制成带源版本与 hash 的快照名，不共享活文件路径
   （现有体系是单版本原地覆盖，共享活路径会让源集重生成静默改掉其他集的图）。
3. 媒体去重：快照文件名由「源资产 + 版本 + 内容 hash」确定，同一内容只落盘一份。
4. 生成链路零改造：本地行满足全部 `asset.project_id == 当前项目` 校验。

纪律：
1. 不按名称自动合并身份；同名只作为候选提示，必须用户显式确认。
2. 只增不删：归档保留历史引用；合并保留旧 ID 重定向。
3. 库版本 `Series.asset_library_version` 只由**确认性变更**推进，
   与 `state_version`（剧情）、Bible 版本（知识）互不干扰。
"""
from __future__ import annotations

import hashlib
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.models import (
    Asset,
    AssetRef,
    Character,
    EpisodeAssetRef,
    Project,
    Prop,
    Scene,
    Series,
    SeriesAsset,
    SeriesAssetVariant,
    SeriesEpisode,
    Shot,
)
from app.models import ids
from app.models.series_asset import (
    SERIES_ASSET_LIFECYCLE,
    SERIES_ASSET_TYPES,
    VARIANT_LIFECYCLE,
    VARIANT_TYPES,
)
from app.services import errors

_ENTITY_MODEL = {"character": Character, "scene": Scene, "prop": Prop}
_ENTITY_POINTER = {
    "character": "portrait_asset_id",
    "scene": "baseline_asset_id",
    "prop": "anchor_asset_id",
}
# 项目实体表的名称列（Scene 用 title，Character/Prop 用 name）
_ENTITY_NAME_COLUMN = {"character": "name", "scene": "title", "prop": "name"}


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def normalize_name(value: str | None) -> str:
    """名称归一化：大小写、全角半角、空白差异不构成不同身份。"""
    if not value:
        return ""
    text = str(value)
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        # 全角 ASCII → 半角
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        elif code == 0x3000:
            out.append(" ")
        else:
            out.append(ch)
    return "".join("".join(out).split()).lower()


# ---------------------------------------------------------------- 库版本


def library_version(series: Series) -> int:
    return int(series.asset_library_version or 1)


def bump_library_version(series: Series) -> int:
    series.asset_library_version = library_version(series) + 1
    series.updated_at = _now()
    return series.asset_library_version


# ---------------------------------------------------------------- 身份读取


def _resolve_merged(db: Session, row: SeriesAsset) -> SeriesAsset:
    """合并重定向：旧 ID 永久可解析到 canonical 身份（不物理删除历史引用）。"""
    seen: set[str] = set()
    current = row
    while current.lifecycle_status == "merged" and current.merged_into_id:
        if current.id in seen:
            break
        seen.add(current.id)
        nxt = db.get(SeriesAsset, current.merged_into_id)
        if nxt is None:
            break
        current = nxt
    return current


def get_identity(
    db: Session, series_id: str, series_asset_id: str, *, follow_merge: bool = True
) -> SeriesAsset:
    row = db.get(SeriesAsset, series_asset_id)
    if row is None or row.series_id != series_id:
        raise errors.series_asset_not_found()
    return _resolve_merged(db, row) if follow_merge else row


def list_identities(
    db: Session,
    series_id: str,
    *,
    asset_type: str | None = None,
    keyword: str | None = None,
    lifecycle: str | None = "active",
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[SeriesAsset], int]:
    q = db.query(SeriesAsset).filter(SeriesAsset.series_id == series_id)
    if lifecycle:
        q = q.filter(SeriesAsset.lifecycle_status == lifecycle)
    if asset_type:
        q = q.filter(SeriesAsset.asset_type == asset_type)
    rows = q.order_by(SeriesAsset.asset_type.asc(), SeriesAsset.canonical_name.asc()).all()
    if keyword:
        needle = normalize_name(keyword)
        rows = [
            r
            for r in rows
            if needle
            and (
                needle in normalize_name(r.canonical_name)
                or any(needle in normalize_name(a) for a in (r.aliases or []))
            )
        ]
    total = len(rows)
    start = max(0, (page - 1) * page_size)
    return rows[start : start + page_size], total


def batch_usage_stats(db: Session, series_id: str, series_asset_ids: list[str]) -> dict[str, dict]:
    """批量统计每个身份被多少集使用（避免逐条 N+1）。"""
    return _usage_stats(db, series_id, series_asset_ids)


def _usage_stats(db: Session, series_id: str, series_asset_ids: list[str]) -> dict[str, dict]:
    """批量统计每个身份被多少集使用（避免逐条 N+1）。"""
    if not series_asset_ids:
        return {}
    ids_set = set(series_asset_ids)
    rows = (
        db.query(EpisodeAssetRef, SeriesEpisode)
        .join(SeriesEpisode, EpisodeAssetRef.episode_id == SeriesEpisode.id)
        .filter(SeriesEpisode.series_id == series_id)
        .all()
    )
    # EpisodeAssetRef 指向具体 Asset，需要资产→身份映射
    asset_ids = {ref.asset_id for ref, _ep in rows}
    links = (
        db.query(SeriesAsset)
        .filter(SeriesAsset.series_id == series_id, SeriesAsset.asset_id.in_(asset_ids))
        .all()
        if asset_ids
        else []
    )
    asset_to_identity = {link.asset_id: link.id for link in links}
    stats: dict[str, dict] = {sid: {"episode_count": 0, "episodes": set()} for sid in ids_set}
    for ref, ep in rows:
        sid = asset_to_identity.get(ref.asset_id)
        if sid not in stats:
            continue
        stats[sid]["episodes"].add(ep.id)
    for sid in stats:
        stats[sid]["episode_count"] = len(stats[sid]["episodes"])
        stats[sid]["episodes"] = sorted(stats[sid]["episodes"])
    return stats


def identity_payload(
    db: Session, series: Series, row: SeriesAsset, *, stats: dict | None = None
) -> dict[str, Any]:
    # 展示与替换/重新生成都以「当前默认视觉资产」为准（切换默认变体后不能还显示旧图）
    # 文字实体阶段 asset_id/canonical_asset_id 均可为空：不要拿 None 去 db.get
    visual_asset_id = row.canonical_asset_id or row.asset_id
    asset = db.get(Asset, visual_asset_id) if visual_asset_id else None
    variants = list_variants(db, row.id)
    usage = stats if stats is not None else _usage_stats(db, series.id, [row.id]).get(row.id)
    default_variant = next((v for v in variants if v.is_default), None)
    return {
        "series_asset_id": row.id,
        "series_id": row.series_id,
        "asset_type": row.asset_type,
        "canonical_name": row.canonical_name or (asset.name if asset else ""),
        "aliases": list(row.aliases or []),
        "description": row.description,
        "appearance": row.appearance,
        "entity_status": row.entity_status,
        "source_chapters": list(row.source_chapters or []),
        "approved_asset_version": row.approved_asset_version,
        "lifecycle_status": row.lifecycle_status,
        "merged_into_id": row.merged_into_id,
        "first_episode_id": row.first_episode_id,
        "last_seen_episode_id": row.last_seen_episode_id,
        "canonical_asset_id": (asset.id if asset is not None else row.canonical_asset_id),
        "canonical_asset_version": (
            asset.version if asset is not None else row.canonical_asset_version
        ),
        "canonical_asset": (
            {
                "asset_id": asset.id,
                "name": asset.name,
                "version": asset.version,
                "file_url": f"/api/assets/{asset.id}/file"
                + (f"?v={int(asset.updated_at.timestamp())}" if asset.updated_at else ""),
                "has_file": bool(asset.file_path),
            }
            if asset is not None
            else None
        ),
        "variants": [variant_payload(v) for v in variants],
        "default_variant_id": default_variant.id if default_variant else None,
        "episode_count": int((usage or {}).get("episode_count") or 0),
        "variant_count": len([v for v in variants if v.lifecycle_status == "active"]),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def variant_payload(row: SeriesAssetVariant) -> dict[str, Any]:
    return {
        "variant_id": row.id,
        "series_asset_id": row.series_asset_id,
        "variant_type": row.variant_type,
        "name": row.name,
        "description": row.description,
        "source_episode_id": row.source_episode_id,
        "project_asset_id": row.project_asset_id,
        "asset_version": row.asset_version,
        "is_default": row.is_default,
        "lifecycle_status": row.lifecycle_status,
        "created_at": row.created_at,
    }


def list_variants(
    db: Session, series_asset_id: str, *, include_archived: bool = False
) -> list[SeriesAssetVariant]:
    q = db.query(SeriesAssetVariant).filter(
        SeriesAssetVariant.series_asset_id == series_asset_id
    )
    if not include_archived:
        q = q.filter(SeriesAssetVariant.lifecycle_status == "active")
    return q.order_by(
        SeriesAssetVariant.is_default.desc(), SeriesAssetVariant.created_at.asc()
    ).all()


def usages(db: Session, series: Series, series_asset_id: str) -> list[dict[str, Any]]:
    """某身份的跨集使用记录（来自 episode_asset_refs，含变体与版本漂移）。

    包含两类：① 身份直接关联的资产；② 各集通过跨 Project 复用生成的本地引用行
    （`input_snapshot.linked_from_series_asset` 指向该身份）。
    """
    identity = get_identity(db, series.id, series_asset_id)
    variant_by_asset = {
        v.project_asset_id: v
        for v in list_variants(db, identity.id, include_archived=True)
        if v.project_asset_id
    }
    rows = (
        db.query(EpisodeAssetRef, SeriesEpisode, Asset)
        .join(SeriesEpisode, EpisodeAssetRef.episode_id == SeriesEpisode.id)
        .join(Asset, EpisodeAssetRef.asset_id == Asset.id)
        .filter(SeriesEpisode.series_id == series.id)
        .order_by(SeriesEpisode.episode_number.asc(), EpisodeAssetRef.created_at.asc())
        .all()
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref, ep, asset in rows:
        snapshot = asset.input_snapshot or {}
        linked = (
            isinstance(snapshot, dict)
            and snapshot.get("linked_from_series_asset") == identity.id
        )
        direct = asset.id == identity.asset_id or asset.id == identity.canonical_asset_id
        if asset.id in variant_by_asset:
            direct = True
        if not (linked or direct):
            continue
        dedupe = f"{ref.id}"
        if dedupe in seen:
            continue
        seen.add(dedupe)
        variant = variant_by_asset.get(ref.asset_id)
        out.append(
            {
                "ref_id": ref.id,
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "episode_title": ep.title,
                "asset_id": ref.asset_id,
                "asset_name": asset.name,
                "asset_version": ref.asset_version,
                "current_version": asset.version,
                "version_drift": ref.asset_version != asset.version,
                "usage_type": ref.usage_type,
                "source": ref.source,
                "via": "local_reference" if linked else "direct",
                "variant_id": ref.variant_id or (variant.id if variant else None),
                "variant_name": variant.name if variant else None,
            }
        )
    return out


# ---------------------------------------------------------------- 公共资产图同步到单集


def _linked_reference_assets(
    db: Session, series_id: str, series_asset_id: str, source_asset_id: str
) -> list[Asset]:
    """找出各集 Project 中「由该系列身份这张视觉资产复用而来」的本地引用行。

    同一身份下可以有多个视觉效果（变体），各集引用的是变体资产时不能被基础资产
    的图覆盖，因此除身份 ID 外还必须同时匹配来源资产 ID。
    """
    rows = (
        db.query(EpisodeAssetRef, Asset)
        .join(SeriesEpisode, EpisodeAssetRef.episode_id == SeriesEpisode.id)
        .join(Asset, EpisodeAssetRef.asset_id == Asset.id)
        .filter(SeriesEpisode.series_id == series_id)
        .all()
    )
    out: list[Asset] = []
    seen: set[str] = set()
    for _ref, asset in rows:
        if asset.id in seen:
            continue
        snapshot = asset.input_snapshot or {}
        if not isinstance(snapshot, dict):
            continue
        if (
            snapshot.get("linked_from_series_asset") == series_asset_id
            and snapshot.get("linked_from_asset_id") == source_asset_id
        ):
            seen.add(asset.id)
            out.append(asset)
    return out


def _write_bytes_preserving_path(
    asset: Asset, data: bytes, *, series_asset_id: str
) -> Path:
    """把新图写入本地引用资产，路径保持稳定（与 replace 语义一致）。"""
    target = _abs_media_path(asset.file_path)
    suffix = Path(asset.file_path or "").suffix or ".png"
    if target is None:
        media_dir = Path(get_settings().media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
        target = media_dir / f"series_sync_{series_asset_id}_{asset.id}_v{asset.version}{suffix}"
        try:
            asset.file_path = str(target.relative_to(Path.cwd())).replace("\\", "/")
        except ValueError:
            asset.file_path = str(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def sync_canonical_image_to_episodes(
    db: Session, *, canonical_asset_id: str | None, commit: bool = False
) -> dict[str, Any]:
    """公共资产的默认图变化后，把同一张图同步到各集对应的本地引用资产。

    只覆盖「由该系列身份复用而来」的本地引用行（快照文件原地覆盖），
    不动本集自己生成的其他资产；覆盖后清空旧审核结论、标记引用镜头待重做。
    """
    if not canonical_asset_id:
        return {"source_asset_id": None, "synced": [], "skipped": []}
    source = db.get(Asset, canonical_asset_id)
    if source is None:
        return {"source_asset_id": canonical_asset_id, "synced": [], "skipped": []}
    identities = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.lifecycle_status == "active",
            or_(
                SeriesAsset.canonical_asset_id == canonical_asset_id,
                and_(
                    SeriesAsset.canonical_asset_id.is_(None),
                    SeriesAsset.asset_id == canonical_asset_id,
                ),
            ),
        )
        .all()
    )
    synced: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for identity in identities:
        if identity.canonical_asset_id is None:
            identity.canonical_asset_id = source.id
            identity.canonical_asset_version = source.version
        source_path = _abs_media_path(source.file_path)
        if source_path is None or not source_path.exists():
            skipped.append({"series_asset_id": identity.id, "reason": "source_file_missing"})
            continue
        data = source_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        for local in _linked_reference_assets(
            db, identity.series_id, identity.id, source.id
        ):
            if local.id == source.id:
                continue
            try:
                target_path = _abs_media_path(local.file_path)
                same_file = (
                    target_path is not None
                    and target_path.resolve() == source_path.resolve()
                )
                written = source_path if same_file else _write_bytes_preserving_path(
                    local, data, series_asset_id=identity.id
                )
                try:
                    from app.services.thumbnail import make_thumb

                    local.thumb_path = make_thumb(written, written.stem)
                except Exception:  # noqa: BLE001 - 缩略图失败不阻断同步
                    pass
                snapshot = dict(local.input_snapshot or {})
                snapshot.update(
                    {
                        "linked_from_series_asset": identity.id,
                        "linked_from_asset_id": source.id,
                        "linked_from_asset_version": source.version,
                        "source_content_hash": digest,
                        "synced_at": _now().isoformat(),
                    }
                )
                local.input_snapshot = snapshot
                local.updated_at = _now()
                try:
                    from app.services.asset_review import (
                        REVIEWABLE_TYPES,
                        clear_review_fields,
                    )

                    if local.asset_type in REVIEWABLE_TYPES:
                        clear_review_fields(local)
                except Exception:  # noqa: BLE001
                    pass
                for ref in db.query(AssetRef).filter(AssetRef.asset_id == local.id).all():
                    shot = db.get(Shot, ref.shot_id)
                    if shot is None:
                        continue
                    if hasattr(shot, "redo_required"):
                        shot.redo_required = True
                    if hasattr(shot, "keyframe_confirmed"):
                        shot.keyframe_confirmed = False
                _attach_asset_to_entity(
                    db,
                    project_id=local.project_id,
                    asset_type=identity.asset_type,
                    entity_name=identity.canonical_name,
                    entity_id=local.entity_id,
                    local_asset=local,
                )
                synced.append(
                    {
                        "series_asset_id": identity.id,
                        "episode_asset_id": local.id,
                        "project_id": local.project_id,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - 单集同步失败不影响其他集
                skipped.append(
                    {
                        "series_asset_id": identity.id,
                        "episode_asset_id": local.id,
                        "reason": str(exc)[:200],
                    }
                )
        identity.updated_at = _now()
        db.flush()
    if commit:
        db.commit()
    return {"source_asset_id": canonical_asset_id, "synced": synced, "skipped": skipped}


# ---------------------------------------------------------------- 身份写入


def _active_same_name(
    db: Session, series_id: str, asset_type: str, canonical_name: str
) -> SeriesAsset | None:
    normalized = normalize_name(canonical_name)
    if not normalized:
        return None
    rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series_id,
            SeriesAsset.asset_type == asset_type,
            SeriesAsset.lifecycle_status == "active",
        )
        .all()
    )
    for row in rows:
        if normalize_name(row.canonical_name) == normalized:
            return row
    return None


def create_identity(
    db: Session,
    *,
    series: Series,
    asset: Asset,
    canonical_name: str | None = None,
    asset_type: str | None = None,
    aliases: list[str] | None = None,
    description: str | None = None,
    first_episode_id: str | None = None,
    allow_duplicate_name: bool = False,
    commit: bool = False,
) -> SeriesAsset:
    """创建系列公共资产身份。自动路径（sync）允许同名并存，显式路径需先确认。"""
    get_series_guard(db, series.id)
    resolved_type = asset_type or asset.asset_type
    if resolved_type not in SERIES_ASSET_TYPES:
        raise errors.invalid_request(f"只有 {SERIES_ASSET_TYPES} 可作为系列公共资产")
    name = (canonical_name or asset.name or "").strip()[:200]
    if not name:
        raise errors.invalid_request("公共资产必须有规范名称")
    if not allow_duplicate_name:
        existing = _active_same_name(db, series.id, resolved_type, name)
        if existing is not None:
            raise errors.series_asset_name_conflict(
                f"系列内已存在同名{resolved_type}资产「{name}」；"
                "如确认是不同实体，请选择「标记为不同实体」后再创建"
            )
    row = SeriesAsset(
        id=ids.series_asset_id(),
        series_id=series.id,
        asset_id=asset.id,
        first_episode_id=first_episode_id,
        created_at=_now(),
        asset_type=resolved_type,
        canonical_name=name,
        aliases=list(aliases or []),
        description=description,
        lifecycle_status="active",
        canonical_asset_id=asset.id,
        canonical_asset_version=asset.version,
        last_seen_episode_id=first_episode_id,
        entity_status="confirmed",
        approved_asset_version=asset.version,
        source_chapters=[],
        updated_at=_now(),
    )
    db.add(row)
    db.flush()
    if commit:
        db.commit()
        db.refresh(row)
    return row


def get_series_guard(db: Session, series_id: str) -> Series:
    series = db.get(Series, series_id)
    if series is None:
        raise errors.series_not_found()
    return series


def ensure_identity_for_asset(
    db: Session,
    *,
    series: Series,
    asset: Asset,
    first_episode_id: str | None = None,
) -> tuple[SeriesAsset, bool]:
    """幂等登记（sync 用）：已有登记直接复用并刷新可见信息，不按名称合并。

    同步登记的是「本集自己产出的资产」，两个集各有同名资产是真实情况，
    因此允许同名身份并存；是否需要合并由用户在资产库显式合并。
    """
    existing = (
        db.query(SeriesAsset)
        .filter(SeriesAsset.series_id == series.id, SeriesAsset.asset_id == asset.id)
        .first()
    )
    if existing is not None:
        # 刷新只补空字段，不覆盖用户已确认的规范名
        if not existing.canonical_name:
            existing.canonical_name = asset.name or ""
        existing.asset_type = existing.asset_type or asset.asset_type
        if first_episode_id:
            existing.last_seen_episode_id = first_episode_id
            existing.first_episode_id = existing.first_episode_id or first_episode_id
        if existing.canonical_asset_id is None:
            existing.canonical_asset_id = asset.id
            existing.canonical_asset_version = asset.version
        existing.updated_at = _now()
        db.flush()
        return existing, False
    row = create_identity(
        db,
        series=series,
        asset=asset,
        canonical_name=asset.name,
        asset_type=asset.asset_type,
        first_episode_id=first_episode_id,
        allow_duplicate_name=True,
    )
    return row, True


def update_identity(
    db: Session,
    *,
    series: Series,
    series_asset_id: str,
    canonical_name: str | None = None,
    aliases: list[str] | None = None,
    description: str | None = None,
    expected_asset_library_version: int | None = None,
    commit: bool = True,
) -> SeriesAsset:
    row = get_identity(db, series.id, series_asset_id)
    if row.lifecycle_status != "active":
        raise errors.series_asset_status_conflict("已归档或已合并的资产不能编辑")
    if (
        expected_asset_library_version is not None
        and expected_asset_library_version != library_version(series)
    ):
        raise errors.series_asset_library_conflict(
            "系列资产库已更新，请刷新后重试"
        )
    if canonical_name is not None:
        new_name = canonical_name.strip()[:200]
        if new_name and new_name != row.canonical_name:
            other = _active_same_name(db, series.id, row.asset_type, new_name)
            if other is not None and other.id != row.id:
                raise errors.series_asset_name_conflict(
                    f"系列内已存在同名资产「{new_name}」"
                )
            row.canonical_name = new_name
    if aliases is not None:
        row.aliases = [str(a).strip()[:120] for a in aliases if str(a).strip()][:20]
    if description is not None:
        row.description = description
    row.updated_at = _now()
    bump_library_version(series)
    if commit:
        db.commit()
        db.refresh(row)
    return row


def archive_identity(
    db: Session,
    *,
    series: Series,
    series_asset_id: str,
    expected_asset_library_version: int | None = None,
    commit: bool = True,
) -> SeriesAsset:
    """归档：不再参与新集匹配，历史引用与媒体文件保留。"""
    row = get_identity(db, series.id, series_asset_id, follow_merge=False)
    if row.lifecycle_status == "archived":
        return row
    if row.lifecycle_status == "merged":
        raise errors.series_asset_status_conflict("该身份已合并，不能归档")
    if (
        expected_asset_library_version is not None
        and expected_asset_library_version != library_version(series)
    ):
        raise errors.series_asset_library_conflict("系列资产库已更新，请刷新后重试")
    row.lifecycle_status = "archived"
    row.updated_at = _now()
    bump_library_version(series)
    if commit:
        db.commit()
        db.refresh(row)
    return row


def merge_preview(
    db: Session, *, series: Series, source_id: str, target_id: str
) -> dict[str, Any]:
    if source_id == target_id:
        raise errors.invalid_request("不能把资产合并到自身")
    source = get_identity(db, series.id, source_id, follow_merge=False)
    target = get_identity(db, series.id, target_id)
    if source.lifecycle_status != "active":
        raise errors.series_asset_status_conflict("只能合并 active 身份")
    if source.asset_type != target.asset_type:
        raise errors.invalid_request("只能合并同类型资产")
    source_usages = usages(db, series, source.id)
    return {
        "source": {"series_asset_id": source.id, "canonical_name": source.canonical_name},
        "target": {"series_asset_id": target.id, "canonical_name": target.canonical_name},
        "affected_episode_count": len({u["episode_id"] for u in source_usages}),
        "affected_usage_count": len(source_usages),
        "affected_episodes": sorted(
            {u["episode_number"] for u in source_usages}
        ),
        "note": "合并后旧身份 ID 永久可解析到目标身份，历史引用与媒体文件不删除",
    }


def merge_identities(
    db: Session,
    *,
    series: Series,
    source_id: str,
    target_id: str,
    expected_asset_library_version: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """用户显式合并两个身份：保留旧 ID 重定向与审计，不物理删除。"""
    preview = merge_preview(db, series=series, source_id=source_id, target_id=target_id)
    if (
        expected_asset_library_version is not None
        and expected_asset_library_version != library_version(series)
    ):
        raise errors.series_asset_library_conflict("系列资产库已更新，请刷新后重试")
    source = get_identity(db, series.id, source_id, follow_merge=False)
    target = get_identity(db, series.id, target_id)
    source.lifecycle_status = "merged"
    source.merged_into_id = target.id
    source.updated_at = _now()
    # 变体迁移：源身份的变体挂到目标身份下（同一视觉资产，不复制媒体）
    for variant in list_variants(db, source.id, include_archived=True):
        variant.series_asset_id = target.id
        variant.updated_at = _now()
    # 引用重定向：本集使用记录改挂目标的资产版本语义
    first_ep = source.first_episode_id
    if first_ep and not target.first_episode_id:
        target.first_episode_id = first_ep
    target.last_seen_episode_id = (
        target.last_seen_episode_id or source.last_seen_episode_id
    )
    target.updated_at = _now()
    bump_library_version(series)
    db.flush()
    if commit:
        db.commit()
    return {
        **preview,
        "source_id": source.id,
        "target_id": target.id,
        "merged": True,
        "asset_library_version": library_version(series),
    }


# ---------------------------------------------------------------- 变体


def create_variant(
    db: Session,
    *,
    series: Series,
    series_asset: SeriesAsset,
    variant_type: str,
    name: str,
    description: str | None = None,
    source_episode_id: str | None = None,
    source_script_version_id: str | None = None,
    project_asset_id: str | None = None,
    asset_version: int | None = None,
    is_default: bool = False,
    bump: bool = True,
    commit: bool = False,
) -> SeriesAssetVariant:
    if variant_type not in VARIANT_TYPES:
        raise errors.invalid_request(f"variant_type 须为 {VARIANT_TYPES} 之一")
    clean_name = (name or "").strip()[:120]
    if not clean_name:
        raise errors.invalid_request("变体必须有名称")
    # 同身份 + 同类型 + 同名幂等
    existing = (
        db.query(SeriesAssetVariant)
        .filter(
            SeriesAssetVariant.series_asset_id == series_asset.id,
            SeriesAssetVariant.variant_type == variant_type,
            SeriesAssetVariant.name == clean_name,
            SeriesAssetVariant.lifecycle_status == "active",
        )
        .first()
    )
    if existing is not None:
        if project_asset_id and not existing.project_asset_id:
            existing.project_asset_id = project_asset_id
            existing.asset_version = asset_version
            existing.updated_at = _now()
        return existing
    if is_default:
        db.query(SeriesAssetVariant).filter(
            SeriesAssetVariant.series_asset_id == series_asset.id,
            SeriesAssetVariant.is_default.is_(True),
        ).update({SeriesAssetVariant.is_default: False}, synchronize_session=False)
    row = SeriesAssetVariant(
        id=ids.series_asset_variant_id(),
        series_asset_id=series_asset.id,
        variant_type=variant_type,
        name=clean_name,
        description=description,
        source_episode_id=source_episode_id,
        source_script_version_id=source_script_version_id,
        project_asset_id=project_asset_id,
        asset_version=asset_version,
        is_default=is_default,
        lifecycle_status="active",
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(row)
    db.flush()
    if bump:
        bump_library_version(series)
    if commit:
        db.commit()
        db.refresh(row)
    return row


def set_default_variant(
    db: Session,
    *,
    series: Series,
    series_asset_id: str,
    variant_id: str,
    expected_asset_library_version: int | None = None,
    commit: bool = True,
) -> SeriesAssetVariant:
    """设默认变体：只影响未来新集的默认选择，不追溯替换已完成集的引用。"""
    identity = get_identity(db, series.id, series_asset_id)
    variant = db.get(SeriesAssetVariant, variant_id)
    if variant is None or variant.series_asset_id != identity.id:
        raise errors.series_asset_variant_not_found()
    if variant.lifecycle_status != "active":
        raise errors.series_asset_status_conflict("已归档变体不能设为默认")
    if (
        expected_asset_library_version is not None
        and expected_asset_library_version != library_version(series)
    ):
        raise errors.series_asset_library_conflict("系列资产库已更新，请刷新后重试")
    db.query(SeriesAssetVariant).filter(
        SeriesAssetVariant.series_asset_id == identity.id,
        SeriesAssetVariant.is_default.is_(True),
    ).update({SeriesAssetVariant.is_default: False}, synchronize_session=False)
    variant.is_default = True
    variant.updated_at = _now()
    if variant.project_asset_id:
        identity.canonical_asset_id = variant.project_asset_id
        identity.canonical_asset_version = variant.asset_version
    identity.updated_at = _now()
    bump_library_version(series)
    if commit:
        db.commit()
        db.refresh(variant)
    return variant


def archive_variant(
    db: Session,
    *,
    series: Series,
    series_asset_id: str,
    variant_id: str,
    commit: bool = True,
) -> SeriesAssetVariant:
    identity = get_identity(db, series.id, series_asset_id)
    variant = db.get(SeriesAssetVariant, variant_id)
    if variant is None or variant.series_asset_id != identity.id:
        raise errors.series_asset_variant_not_found()
    if variant.lifecycle_status == "archived":
        return variant
    variant.lifecycle_status = "archived"
    variant.is_default = False
    variant.updated_at = _now()
    identity.updated_at = _now()
    bump_library_version(series)
    if commit:
        db.commit()
        db.refresh(variant)
    return variant


# ---------------------------------------------------------------- 媒体快照与本地引用行


def _abs_media_path(file_path: str | None) -> Path | None:
    if not file_path:
        return None
    path = stored_path(file_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _next_asset_version(db: Session, project_id: str, asset_type: str, name: str) -> int:
    latest = (
        db.query(func.max(Asset.version))
        .filter(
            Asset.project_id == project_id,
            Asset.asset_type == asset_type,
            Asset.name == name,
        )
        .scalar()
    )
    return int(latest or 0) + 1


def _snapshot_filename(series_asset_id: str, source: Asset, digest: str, suffix: str) -> str:
    """快照文件名确定性生成：同源 + 同版本 + 同内容 → 同名 → 天然去重。"""
    return f"series_snapshot_{series_asset_id}_{source.id}_v{source.version}_{digest[:8]}{suffix}"


def create_local_reference_asset(
    db: Session,
    *,
    series: Series,
    series_asset: SeriesAsset,
    source_asset: Asset,
    episode: SeriesEpisode,
    commit: bool = False,
) -> tuple[Asset, bool, dict[str, Any]]:
    """在目标 Project 创建（或复用）系列资产的本地引用行。

    返回 (本地资产, 是否新建, 说明)。同一 Project 与源资产同项目时直接复用源资产，
    不做任何复制（同项目无需引用代理）。
    """
    target_project_id = episode.project_id
    if not target_project_id:
        raise errors.series_asset_project_missing(
            "该集尚未建立生产项目，无法复用系列资产；请先提交剧本"
        )
    if db.get(Project, target_project_id) is None:
        raise errors.series_asset_project_missing("该集绑定的生产项目不存在")
    if source_asset.project_id == target_project_id:
        return source_asset, False, {"mode": "same_project", "copied": False}

    source_path = _abs_media_path(source_asset.file_path)
    if source_path is None or not source_path.exists():
        # 源资产尚无媒体文件：允许登记引用，但不伪造文件
        name = source_asset.name
        existing = (
            db.query(Asset)
            .filter(
                Asset.project_id == target_project_id,
                Asset.asset_type == source_asset.asset_type,
                Asset.name == name,
                Asset.validity == "current",
            )
            .first()
        )
        if existing is not None:
            return existing, False, {"mode": "existing_row_no_file", "copied": False}
        row = Asset(
            id=ids.asset_id(),
            project_id=target_project_id,
            asset_type=source_asset.asset_type,
            name=name,
            version=_next_asset_version(db, target_project_id, source_asset.asset_type, name),
            validity="current",
            review_status=None,
            input_snapshot={
                "linked_from_series_asset": series_asset.id,
                "linked_from_asset_id": source_asset.id,
                "linked_from_asset_version": source_asset.version,
                "source_content_hash": None,
                "snapshot_file": None,
                "linked_at": _now().isoformat(),
            },
            updated_at=_now(),
        )
        db.add(row)
        db.flush()
        return row, True, {"mode": "no_source_file", "copied": False}

    digest = _file_sha256(source_path)
    suffix = source_path.suffix or ".png"
    snapshot_name = _snapshot_filename(series_asset.id, source_asset, digest, suffix)
    media_dir = Path(get_settings().media_dir)
    stored_file = media_dir / snapshot_name
    stored_file.parent.mkdir(parents=True, exist_ok=True)

    existing = (
        db.query(Asset)
        .filter(
            Asset.project_id == target_project_id,
            Asset.file_path.like(f"%{snapshot_name}"),
        )
        .first()
    )
    if existing is not None and Path(
        str(existing.file_path or "").replace("\\", "/")
    ).name == snapshot_name:
        return existing, False, {"mode": "existing_snapshot", "copied": False, "snapshot": snapshot_name}

    copied = False
    if not stored_file.exists():
        shutil.copy2(source_path, stored_file)
        copied = True

    rel_path = str(stored_file.relative_to(Path.cwd())) if stored_file.is_relative_to(Path.cwd()) else str(stored_file)
    rel_path = rel_path.replace("\\", "/")
    name = source_asset.name
    row = Asset(
        id=ids.asset_id(),
        project_id=target_project_id,
        asset_type=source_asset.asset_type,
        name=name,
        version=_next_asset_version(db, target_project_id, source_asset.asset_type, name),
        file_path=rel_path,
        validity="current",
        review_status=None,
        input_snapshot={
            "linked_from_series_asset": series_asset.id,
            "linked_from_asset_id": source_asset.id,
            "linked_from_asset_version": source_asset.version,
            "source_content_hash": digest,
            "snapshot_file": snapshot_name,
            "linked_at": _now().isoformat(),
        },
        updated_at=_now(),
    )
    db.add(row)
    db.flush()
    return row, True, {
        "mode": "snapshot_copy",
        "copied": copied,
        "snapshot": snapshot_name,
        "content_hash": digest,
    }


def _attach_asset_to_entity(
    db: Session,
    *,
    project_id: str,
    asset_type: str,
    entity_name: str | None,
    entity_id: str | None,
    local_asset: Asset,
) -> dict[str, Any]:
    """把本地引用行挂到本集项目的角色/场景/道具指针上。

    只在指针为空时写入，绝不覆盖本集已生成的资产（复用优先、不追溯替换）。
    entity_id 优先（来自同一项目分析结果），否则在本项目内按名称定位 ——
    这是**同项目内**的定位，不是跨集身份合并。
    """
    model = _ENTITY_MODEL.get(asset_type)
    if model is None:
        return {"attached": False, "reason": "unsupported_type"}
    entity = db.get(model, entity_id) if entity_id else None
    if entity is not None and getattr(entity, "project_id", None) != project_id:
        entity = None
    if entity is None and entity_name:
        name_column = getattr(model, _ENTITY_NAME_COLUMN.get(asset_type, "name"))
        entity = (
            db.query(model)
            .filter(model.project_id == project_id, name_column == entity_name)
            .first()
        )
    if entity is None:
        return {"attached": False, "reason": "entity_not_found"}
    pointer = _ENTITY_POINTER[asset_type]
    current = getattr(entity, pointer)
    if current:
        return {
            "attached": False,
            "reason": "pointer_already_set",
            "entity_id": entity.id,
            "current_asset_id": current,
        }
    setattr(entity, pointer, local_asset.id)
    local_asset.entity_type = asset_type
    local_asset.entity_id = entity.id
    local_asset.updated_at = _now()
    db.flush()
    return {"attached": True, "entity_id": entity.id}


def bind_identity_to_episode(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    identity: SeriesAsset,
    variant: SeriesAssetVariant | None = None,
    entity_name: str | None = None,
    entity_id: str | None = None,
    usage_type: str | None = None,
    source: str = "asset_proposal",
    script_version_id: str | None = None,
    content_hash: str | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """确认复用：创建本地引用行 + 本集使用记录 + （可选）挂实体指针。"""
    base_asset = db.get(Asset, identity.asset_id) if identity.asset_id else None
    if base_asset is None:
        raise errors.biz_error(code="asset_not_found", http=404, message="系列资产的视觉资产不存在")
    source_asset = base_asset
    if variant is not None and variant.project_asset_id:
        variant_asset = db.get(Asset, variant.project_asset_id)
        if variant_asset is not None:
            source_asset = variant_asset
    local_asset, created, note = create_local_reference_asset(
        db,
        series=series,
        series_asset=identity,
        source_asset=source_asset,
        episode=episode,
    )
    resolved_usage = usage_type or identity.asset_type
    ref = (
        db.query(EpisodeAssetRef)
        .filter(
            EpisodeAssetRef.episode_id == episode.id,
            EpisodeAssetRef.asset_id == local_asset.id,
            EpisodeAssetRef.asset_version == local_asset.version,
            EpisodeAssetRef.usage_type == resolved_usage,
        )
        .first()
    )
    created_ref = False
    if ref is None:
        ref = EpisodeAssetRef(
            id=ids.episode_asset_ref_id(),
            episode_id=episode.id,
            asset_id=local_asset.id,
            asset_version=local_asset.version,
            usage_type=resolved_usage,
            is_required=False,
            source=source,
            created_at=_now(),
            variant_id=variant.id if variant is not None else None,
            script_version_id=script_version_id,
            content_hash=content_hash,
        )
        db.add(ref)
        db.flush()
        created_ref = True
    elif variant is not None and not ref.variant_id:
        ref.variant_id = variant.id
        db.flush()

    attach = _attach_asset_to_entity(
        db,
        project_id=local_asset.project_id,
        asset_type=identity.asset_type,
        entity_name=entity_name or identity.canonical_name,
        entity_id=entity_id,
        local_asset=local_asset,
    )
    identity.last_seen_episode_id = episode.id
    identity.updated_at = _now()
    db.flush()
    return {
        "local_asset_id": local_asset.id,
        "local_asset_version": local_asset.version,
        "local_asset_project_id": local_asset.project_id,
        "created_local_asset": created,
        "asset_ref_id": ref.id,
        "created_ref": created_ref,
        "variant_id": variant.id if variant is not None else None,
        "attached_entity": attach,
        "copy_note": note,
    }


def remove_episode_usage(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    ref_id: str,
    commit: bool = True,
) -> dict[str, Any]:
    """解除本集某条资产使用关系（把公共资产改回单集临时资源时使用）。

    只删使用记录，**不删 Project 资产**（媒体与资产行仍归本集所有）；
    不改系列身份本身，也不追溯其他集的引用。
    """
    ref = db.get(EpisodeAssetRef, ref_id)
    if ref is None or ref.episode_id != episode.id:
        raise errors.biz_error(
            code="episode_asset_usage_not_found", http=404, message="资产使用记录不存在"
        )
    asset = db.get(Asset, ref.asset_id)
    db.delete(ref)
    db.flush()
    if commit:
        db.commit()
    return {
        "episode_id": episode.id,
        "series_id": series.id,
        "removed_ref_id": ref_id,
        "kept_asset_id": ref.asset_id,
        "kept_asset_name": asset.name if asset else None,
        "note": "只解除本集使用关系；Project 资产与媒体文件保留，其他集的引用不受影响",
    }
