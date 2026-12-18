"""Phase 6：资产映射与生产链路衔接。

对应计划 §13 Phase 6 与 §9「系列资产和角色连续性」。

纪律：
1. **不自动合并**：同名资产只作为候选提示，正式绑定必须由用户显式确认
   `asset_id`。`sync_episode_assets` 只登记**本集 Project 自己拥有的**资产，
   绝不按名称把两个 Project 的资产并成一个。
2. **不复制资产记录**：系列共享通过 `series_assets` 关联实现。
3. **记录版本**：每集实际使用的资产版本写入 `episode_asset_refs.asset_version`，
   资产升级后历史集数不会被污染（`version_drift` 只报告不自动迁移）。
4. **生产维度独立**：本模块只读写生产相关表，绝不改
   `narrative_status` / `knowledge_status` / `script_status` / `state_version`。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.models import Asset, EpisodeAssetRef, SeriesEpisode
from app.services import errors

from . import asset_registry_service, episode_service
from .series_service import get_series

# 可跨集共享的资产类型（keyframe / clip 等镜头级产物不跨集）
SHAREABLE_ASSET_TYPES = ("character", "scene", "prop")

# 资产类型（单数）→ 分析结果里的实体数组键（复数）
_ENTITY_KEYS = {
    "character": "characters",
    "scene": "scenes",
    "prop": "props",
}

# 资产类型 → 本集使用用途
_USAGE_BY_TYPE = {
    "character": "character",
    "scene": "scene",
    "prop": "prop",
}


def _episode_project_id(episode: SeriesEpisode) -> str | None:
    return episode.project_id


def list_project_assets(db: Session, project_id: str) -> list[Asset]:
    """该 Project 下所有可用资产（只取 current 版本）。"""
    return (
        db.query(Asset)
        .filter(
            Asset.project_id == project_id,
            Asset.validity == "current",
        )
        .order_by(Asset.asset_type.asc(), Asset.name.asc())
        .all()
    )


def sync_episode_assets(db: Session, episode_id: str) -> dict[str, Any]:
    """把本集 Project 已产出的资产登记为系列资产 + 本集使用记录。

    幂等：重复调用不会产生重复关联或重复引用。
    只登记本 Project 自己拥有的资产，不按名称与其他集合并。
    V5：登记时补齐身份字段；有新增身份时推进 `asset_library_version`。
    """
    from . import asset_library_service

    episode = db.get(SeriesEpisode, episode_id)
    if episode is None:
        raise errors.biz_error(code="episode_not_found", http=404, message="剧集不存在")
    series = get_series(db, episode.series_id)
    project_id = _episode_project_id(episode)
    if not project_id:
        return {
            "episode_id": episode.id,
            "project_id": None,
            "registered_series_assets": 0,
            "registered_episode_refs": 0,
            "skipped": 0,
            "note": "本集尚未建立 Project，无可登记资产",
        }

    assets = list_project_assets(db, project_id)
    registered_series = 0
    registered_refs = 0
    skipped = 0
    for asset in assets:
        if asset.asset_type not in SHAREABLE_ASSET_TYPES:
            skipped += 1
            continue
        _, created = asset_library_service.ensure_identity_for_asset(
            db, series=series, asset=asset, first_episode_id=episode.id
        )
        if created:
            registered_series += 1

        existing_ref = (
            db.query(EpisodeAssetRef)
            .filter(
                EpisodeAssetRef.episode_id == episode.id,
                EpisodeAssetRef.asset_id == asset.id,
                EpisodeAssetRef.asset_version == asset.version,
                EpisodeAssetRef.usage_type == _USAGE_BY_TYPE[asset.asset_type],
            )
            .first()
        )
        if existing_ref is None:
            asset_registry_service.register_episode_asset_ref(
                db,
                episode=episode,
                asset_id=asset.id,
                asset_version=asset.version,
                usage_type=_USAGE_BY_TYPE[asset.asset_type],
                source="project_sync",
            )
            registered_refs += 1

    if registered_series:
        asset_library_service.bump_library_version(series)
    db.commit()
    return {
        "episode_id": episode.id,
        "project_id": project_id,
        "registered_series_assets": registered_series,
        "registered_episode_refs": registered_refs,
        "skipped": skipped,
        "total_project_assets": len(assets),
        "asset_library_version": asset_library_service.library_version(series),
        "note": "只登记本集 Project 自有资产；同名资产不自动合并，跨集绑定需人工确认",
    }


def resolve_candidates(db: Session, episode_id: str) -> dict[str, Any]:
    """本集需要的实体名 → 系列已有资产候选（只作提示，不绑定）。

    名称来源为当前剧本版本的分析结果，兼容 V3 `narrative.*[].name`
    与旧版顶层字符串数组。
    """
    episode = db.get(SeriesEpisode, episode_id)
    if episode is None:
        raise errors.biz_error(code="episode_not_found", http=404, message="剧集不存在")

    from app.models import SeriesScriptVersion

    script_version = (
        db.get(SeriesScriptVersion, episode.confirmed_script_version_id)
        if episode.confirmed_script_version_id
        else None
    )
    if script_version is None:
        script_version = (
            db.query(SeriesScriptVersion)
            .filter(SeriesScriptVersion.episode_id == episode.id)
            .order_by(SeriesScriptVersion.version.desc())
            .first()
        )

    names: list[str] = []
    if script_version is not None:
        validation = script_version.validation_result or {}
        narrative = validation.get("narrative") or {}
        # 分析结果用复数键（characters/scenes/props），资产类型是单数
        for key in _ENTITY_KEYS.values():
            for item in narrative.get(key) or []:
                name = item.get("name") if isinstance(item, dict) else item
                if name and name not in names:
                    names.append(str(name))
        for key in _ENTITY_KEYS.values():
            for name in validation.get(key) or []:
                if isinstance(name, str) and name not in names:
                    names.append(name)

    candidates = {
        name: asset_registry_service.find_name_candidates(
            db, series_id=episode.series_id, name=name
        )
        for name in names[:60]
    }
    # 本集已绑定情况：让前端能区分「已确认」与「待确认」
    bound = {row["asset_name"] for row in asset_registry_service.list_episode_assets(db, episode.id)}
    return {
        "episode_id": episode.id,
        "script_version_id": script_version.id if script_version else None,
        "candidates": candidates,
        "bound_names": sorted(bound),
        "unresolved": [n for n in names[:60] if n not in bound],
        "note": "名称匹配仅为提示，同一角色必须由人工确认 Asset ID，禁止仅凭名称合并",
    }


def bind_asset(
    db: Session,
    *,
    episode_id: str,
    asset_id: str,
    usage_type: str | None = None,
    is_required: bool = False,
) -> dict[str, Any]:
    """人工确认把某个系列资产绑定到本集（并登记使用版本）。

    这是「候选 → 正式」的唯一入口：不做名称推断，只接受显式 `asset_id`。
    """
    episode = db.get(SeriesEpisode, episode_id)
    if episode is None:
        raise errors.biz_error(code="episode_not_found", http=404, message="剧集不存在")
    asset = db.get(Asset, asset_id)
    if asset is None:
        raise errors.biz_error(code="asset_not_found", http=404, message="资产不存在")
    if asset.asset_type not in SHAREABLE_ASSET_TYPES:
        raise errors.invalid_request(
            f"只有 {SHAREABLE_ASSET_TYPES} 类型资产可跨集绑定"
        )

    series_asset = (
        db.query(asset_registry_service.SeriesAsset)
        .filter(
            asset_registry_service.SeriesAsset.series_id == episode.series_id,
            asset_registry_service.SeriesAsset.asset_id == asset_id,
        )
        .first()
    )
    created_identity = False
    if series_asset is None:
        # 绑定即代表纳入系列共享（用户显式确认，不是名称推断）
        asset_registry_service.register_series_asset(
            db,
            series_id=episode.series_id,
            asset_id=asset_id,
            first_episode_id=episode.id,
            commit=False,
        )
        created_identity = True

    resolved_usage = usage_type or _USAGE_BY_TYPE[asset.asset_type]
    ref = asset_registry_service.register_episode_asset_ref(
        db,
        episode=episode,
        asset_id=asset_id,
        asset_version=asset.version,
        usage_type=resolved_usage,
        is_required=is_required,
        source="manual_confirm",
    )
    if created_identity:
        from . import asset_library_service

        series = get_series(db, episode.series_id)
        asset_library_service.bump_library_version(series)
    db.commit()
    return {
        "episode_id": episode.id,
        "asset_id": asset_id,
        "asset_name": asset.name,
        "asset_type": asset.asset_type,
        "asset_version": asset.version,
        "usage_type": resolved_usage,
        "ref_id": ref.id,
        "note": "已由人工确认绑定；未按名称自动合并",
    }


def unbind_asset(db: Session, *, episode_id: str, asset_id: str) -> dict[str, Any]:
    """撤销本集的人工绑定（只删 `manual_confirm` 来源的引用）。

    `project_sync` 来源的引用代表真实产出，不允许通过此接口删除。
    """
    episode = db.get(SeriesEpisode, episode_id)
    if episode is None:
        raise errors.biz_error(code="episode_not_found", http=404, message="剧集不存在")
    rows = (
        db.query(EpisodeAssetRef)
        .filter(
            EpisodeAssetRef.episode_id == episode_id,
            EpisodeAssetRef.asset_id == asset_id,
        )
        .all()
    )
    manual = [r for r in rows if r.source == "manual_confirm"]
    if not manual:
        raise errors.invalid_request("该资产在本集没有可撤销的人工绑定")
    for row in manual:
        db.delete(row)
    db.commit()
    return {
        "episode_id": episode_id,
        "asset_id": asset_id,
        "removed": len(manual),
        "kept": len(rows) - len(manual),
        "note": "只删除人工确认绑定；Project 产出的引用保留",
    }


def production_progress(db: Session, series_id: str) -> dict[str, Any]:
    """系列总览用的真实生产进度（只读生产维度，不碰剧情状态）。"""
    get_series(db, series_id)
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series_id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    items: list[dict[str, Any]] = []
    for ep in episodes:
        project_id = _episode_project_id(ep)
        shot_total = 0
        shot_with_video = 0
        asset_count = 0
        if project_id:
            from app.models import Scene, Shot

            shot_q = (
                db.query(Shot)
                .join(Scene, Shot.scene_id == Scene.id)
                .filter(Scene.project_id == project_id)
            )
            shot_total = shot_q.count()
            # 镜头有视频产物时 status 已越过 keyframe 阶段；以 status 判定，
            # 不猜文件路径（clip 资产才是真实产物记录）。
            # 真实镜头状态枚举：pending/generating/review/done/redo；
            # review 表示已有 clip 但音画超容差待审核，同样算「已有视频」。
            shot_with_video = shot_q.filter(
                Shot.status.in_(("done", "review"))
            ).count()
            asset_count = (
                db.query(Asset)
                .filter(Asset.project_id == project_id, Asset.validity == "current")
                .count()
            )
        items.append(
            {
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "title": ep.title,
                "project_id": project_id,
                "production_status": episode_service.resolve_production_status(db, ep),
                "shot_total": shot_total,
                "shot_with_video": shot_with_video,
                "asset_count": asset_count,
                # 真实比例：无镜头时为 None，绝不返回 0% 冒充「未开始」
                "video_ratio": round(shot_with_video / shot_total, 3) if shot_total else None,
            }
        )
    return {
        "series_id": series_id,
        "episodes": items,
        "note": "只反映生产维度；剧情确认与知识状态见 workspace-summary",
    }
