"""系列实体出图、审核入库与快照同步（P5，计划 §6.6）。

纪律：
- 出图以 series_assets / series_asset_variants 为单位，每个实体或变体只出一次
  （已有候选/审核版本即跳过）；结果只作为候选版本，不直接进公共库；
- 只有审核通过（approve）才写 approved_asset_version、更新公共库、并给引用它的各集写
  EpisodeAssetRef（复制快照）；
- 同名不覆盖：sync_project_assets(approved_only=True) 只登记候选版本，不覆盖公共副本；
- 有更新版本：各集本地快照版本 < 实体 approved_asset_version 时提示，可单集或批量同步。
"""
from __future__ import annotations

import hashlib
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import (
    Asset,
    Character,
    EpisodeAssetRef,
    Project,
    Prop,
    Scene,
    Series,
    SeriesAsset,
    SeriesAssetVariant,
    SeriesEntityBinding,
    SeriesEpisode,
    SeriesLibraryAsset,
    Workflow,
)
from app.models import ids
from app.services import errors
from app.services.character_alias import split_entity_alias
from app.services.series import continue_service, library_service
from app.services.series.asset_library_service import (
    _attach_asset_to_entity,
    bump_library_version,
    create_local_reference_asset,
    normalize_name,
)

_ENTITY_MODEL = {"character": Character, "scene": Scene, "prop": Prop}
_ENTITY_NAME_COLUMN = {"character": "name", "scene": "title", "prop": "name"}
_ENTITY_POINTER = {
    "character": "portrait_asset_id",
    "scene": "baseline_asset_id",
    "prop": "anchor_asset_id",
}


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _entity_keys(name: str | None, aliases: list[str] | None = None) -> set[str]:
    main, bracket = split_entity_alias(name or "")
    keys = {normalize_name(n) for n in [name, main, *bracket, *(aliases or [])] if n}
    keys.discard("")
    return keys


def _find_referencing_episodes(db: Session, series: Series, identity: SeriesAsset) -> list[SeriesEpisode]:
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    chapters = set(identity.source_chapters or [])
    keys = [k for k in [identity.canonical_name, *(identity.aliases or [])] if k]
    out: list[SeriesEpisode] = []
    for ep in episodes:
        if ep.episode_number in chapters:
            out.append(ep)
            continue
        text = f"{ep.chapter_text or ''}\n{ep.chapter_summary or ''}"
        if any(k and k in text for k in keys):
            out.append(ep)
    return out


def _ensure_local_entity(
    db: Session,
    project: Project,
    *,
    asset_type: str,
    display_name: str,
    appearance: str | None,
    description: str | None = None,
    episode_no: int = 1,
):
    model = _ENTITY_MODEL[asset_type]
    name_col = _ENTITY_NAME_COLUMN[asset_type]
    existing = (
        db.query(model)
        .filter(model.project_id == project.id, getattr(model, name_col) == display_name)
        .first()
    )
    if existing is not None:
        return existing
    if asset_type == "character":
        row = Character(
            id=ids.character_id(),
            project_id=project.id,
            name=display_name[:100],
            normalized_name=display_name[:100],
            description=description or appearance,
            appearance=appearance,
            character_type="individual",
        )
    elif asset_type == "prop":
        row = Prop(
            id=ids.prop_id(),
            project_id=project.id,
            name=display_name[:100],
            normalized_name=display_name[:100],
            description=description or appearance,
            appearance=appearance,
        )
    else:
        max_seq = (
            db.query(func.max(Scene.seq)).filter(Scene.project_id == project.id).scalar() or 0
        )
        row = Scene(
            id=ids.scene_id(),
            project_id=project.id,
            episode=episode_no,
            seq=int(max_seq) + 1,
            title=display_name[:200],
            normalized_name=display_name[:200],
            description=description or appearance,
            time_note="日",
        )
    db.add(row)
    db.flush()
    return row


def _anchor_episode(db: Session, series: Series, identity: SeriesAsset) -> SeriesEpisode:
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    if not episodes:
        raise errors.invalid_request("系列还没有剧集，无法建立出图项目")
    for chapter in identity.source_chapters or []:
        for ep in episodes:
            if ep.episode_number == chapter:
                return ep
    for ep in episodes:
        if ep.project_id:
            return ep
    return episodes[0]


def _match_image_workflow(db: Session) -> Workflow:
    from app.services.workflow.capabilities import declared_reference_slots

    rows = (
        db.query(Workflow)
        .filter(Workflow.workflow_type == "image")
        .order_by(Workflow.is_default.desc(), Workflow.is_builtin.desc())
        .all()
    )
    # 实体出图只喂提示词，没有参考图可注入；必须选无参考槽位的纯文生图工作流，
    # 否则带参考槽位的工作流会在执行期因媒体槽位全空报 missing_reference_image。
    for wf in rows:
        if not declared_reference_slots(wf.capabilities):
            return wf
    if rows:
        return rows[0]
    raise errors.biz_error(
        code="no_matching_workflow", http=422, message="未找到可用的图片工作流"
    )


def _render_prompt(asset_type: str, name: str, appearance: str | None) -> str:
    look = (appearance or "").strip()
    if asset_type == "character":
        return (
            f"生成一张独立的角色定妆照，画面中只能有一个主体、只有一个人物：{name}。"
            f"角色外观：{look or '按人物身份设定'}。白色干净背景，全身像，自然光。"
        )
    if asset_type == "scene":
        return (
            f"生成一张纯环境场景基准图，画面中不得出现任何人物：{name}。"
            f"场景描述：{look or '按场景名称设定'}。干净构图，自然光。"
        )
    return (
        f"生成一张独立的道具锚定图，画面中只有该道具：{name}。"
        f"道具外观：{look or '按道具名称设定'}。纯色干净背景，居中展示。"
    )


def inflight_render_targets(db: Session, series_id: str) -> dict[str, str]:
    """返回该系列排队/出图中的出图目标：'asset:<id>' / 'variant:<id>' -> queued|rendering。"""
    from app.models import Job

    rows = (
        db.query(Job)
        .filter(
            Job.job_type == "generate_keyframe",
            Job.status.in_(("queued", "running", "submission_unknown")),
        )
        .order_by(Job.created_at.desc())
        .limit(500)
        .all()
    )
    out: dict[str, str] = {}
    for j in rows:
        sr = (j.input_snapshot or {}).get("series_render") or {}
        if not isinstance(sr, dict) or sr.get("series_id") != series_id:
            continue
        if sr.get("variant_id"):
            key = f"variant:{sr.get('variant_id')}"
        elif sr.get("series_asset_id"):
            key = f"asset:{sr.get('series_asset_id')}"
        else:
            continue
        status = "rendering" if j.status in ("running", "submission_unknown") else "queued"
        if out.get(key) != "rendering":
            out[key] = status
    return out


# 同一实体可能被多个批量出图任务并发入队：加锁保证「在途去重查询 + 创建子任务」
# 原子执行，避免两个父任务同时查到无在途任务而各自创建一份重复出图任务。
_ENQUEUE_LOCK = threading.Lock()


def enqueue_entity_render(
    db: Session,
    series: Series,
    *,
    series_asset_id: str | None = None,
    variant_id: str | None = None,
) -> dict[str, Any]:
    with _ENQUEUE_LOCK:
        return _enqueue_entity_render(
            db, series, series_asset_id=series_asset_id, variant_id=variant_id
        )


def _enqueue_entity_render(
    db: Session,
    series: Series,
    *,
    series_asset_id: str | None = None,
    variant_id: str | None = None,
) -> dict[str, Any]:
    """为系列实体或变体入队一次出图任务（已出过候选/审核版本则跳过）。"""
    variant: SeriesAssetVariant | None = None
    if variant_id:
        variant = db.get(SeriesAssetVariant, variant_id)
        if variant is None:
            raise errors.series_asset_variant_not_found()
        identity = db.get(SeriesAsset, variant.series_asset_id)
        if identity is None or identity.series_id != series.id:
            raise errors.series_asset_not_found()
    else:
        if not series_asset_id:
            raise errors.invalid_request("需要 series_asset_id 或 variant_id")
        identity = db.get(SeriesAsset, series_asset_id)
        if identity is None or identity.series_id != series.id:
            raise errors.series_asset_not_found()

    if variant is not None:
        if variant.project_asset_id:
            return {
                "status": "skipped",
                "reason": "already_rendered",
                "series_asset_id": identity.id,
                "variant_id": variant.id,
            }
        display_name = f"{identity.canonical_name}·{variant.name}"[:100]
        appearance = "；".join(
            x for x in [identity.appearance or "", variant.description or ""] if x
        )
        description = variant.description
    else:
        if identity.canonical_asset_id or identity.approved_asset_version or identity.asset_id:
            return {
                "status": "skipped",
                "reason": "already_rendered",
                "series_asset_id": identity.id,
            }
        display_name = identity.canonical_name[:100]
        appearance = identity.appearance or ""
        description = identity.description

    from app.models import Job

    # 在途去重：同一实体/变体已有排队或执行中的出图任务时直接跳过，
    # 避免界面重复点击产生多份同目标生成任务。
    inflight = (
        db.query(Job)
        .filter(
            Job.job_type == "generate_keyframe",
            Job.status.in_(("queued", "running", "submission_unknown")),
        )
        .order_by(Job.created_at.desc())
        .limit(200)
        .all()
    )
    for j in inflight:
        sr = (j.input_snapshot or {}).get("series_render") or {}
        if not isinstance(sr, dict) or sr.get("series_id") != series.id:
            continue
        same_variant = variant is not None and sr.get("variant_id") == variant.id
        same_entity = variant is None and not sr.get("variant_id") and sr.get("series_asset_id") == identity.id
        if same_variant or same_entity:
            # 复用已在途的子任务，让调用方等待其真实结果，而不是误判为 skipped
            return {
                "status": "queued",
                "reason": "already_queued",
                "job_id": j.id,
                "project_id": j.project_id,
                "series_asset_id": identity.id,
                "variant_id": variant.id if variant is not None else None,
            }
    episode = _anchor_episode(db, series, identity)
    project = continue_service.ensure_project(db, series, episode)
    local_entity = _ensure_local_entity(
        db,
        project,
        asset_type=identity.asset_type,
        display_name=display_name,
        appearance=appearance,
        description=description,
        episode_no=episode.episode_number,
    )
    wf = _match_image_workflow(db)
    params: dict[str, Any] = {
        "prompt": _render_prompt(identity.asset_type, display_name, appearance),
        "__asset_prompt_version__": "series-novel-1",
    }
    params_key = {"character": "__character_id__", "scene": "__scene_id__", "prop": "__prop_id__"}[
        identity.asset_type
    ]
    params[params_key] = local_entity.id
    series_render = {
        "series_id": series.id,
        "series_asset_id": identity.id,
        "variant_id": variant.id if variant is not None else None,
        "target_name": display_name,
        "target_type": identity.asset_type,
        "project_entity_id": local_entity.id,
    }
    from app.models import Job

    job = Job(
        id=ids.job_id(),
        project_id=project.id,
        job_type="generate_keyframe",
        workflow_id=wf.id,
        workflow_version=wf.version,
        params=params,
        status="queued",
        created_at=_now(),
        input_snapshot={
            "series_render": series_render,
            "generation_mode": "series_entity_render",
            "params": params,
            "workflow_version": wf.version,
        },
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return {
        "status": "queued",
        "job_id": job.id,
        "project_id": project.id,
        "entity_id": local_entity.id,
        "series_asset_id": identity.id,
        "variant_id": variant.id if variant is not None else None,
    }


def record_render_candidate(db: Session, job, created_assets: list[dict]) -> dict[str, Any] | None:
    """出图任务成功后只登记候选版本，不写公共库、不改 approved_asset_version。"""
    sr = (job.input_snapshot or {}).get("series_render") or (job.params or {}).get("series_render")
    if not isinstance(sr, dict):
        return None
    identity = db.get(SeriesAsset, sr.get("series_asset_id") or "")
    if identity is None:
        return None
    asset_id = None
    for item in created_assets or []:
        if item.get("asset_id"):
            asset_id = item["asset_id"]
            break
    asset = db.get(Asset, asset_id) if asset_id else None
    if asset is None:
        # 实体资产可能原地覆盖已有同名资产：按项目+实体指针反查
        project_id = job.project_id
        entity_id = sr.get("project_entity_id")
        entity = None
        model = _ENTITY_MODEL.get(identity.asset_type)
        if model is not None and entity_id:
            entity = db.get(model, entity_id)
        pointer = _ENTITY_POINTER[identity.asset_type]
        if entity is not None and getattr(entity, pointer):
            asset = db.get(Asset, getattr(entity, pointer))
    if asset is None:
        return None
    now = _now()
    variant = None
    if sr.get("variant_id"):
        variant = db.get(SeriesAssetVariant, sr["variant_id"])
    if variant is not None:
        variant.project_asset_id = asset.id
        variant.asset_version = asset.version
        variant.updated_at = now
    else:
        identity.canonical_asset_id = asset.id
        identity.canonical_asset_version = asset.version
    identity.updated_at = now
    db.flush()
    return {
        "series_asset_id": identity.id,
        "variant_id": variant.id if variant else None,
        "candidate_asset_id": asset.id,
        "candidate_version": asset.version,
    }


def register_project_asset_candidates(db: Session, project_id: str, created_assets: list[dict]) -> dict[str, Any]:
    """新流程单集产物只登记为系列实体候选版本，不写公共库（等待审核）。"""
    out: list[dict] = []
    for item in created_assets or []:
        asset = db.get(Asset, item.get("asset_id") or "")
        if asset is None or asset.asset_type not in _ENTITY_MODEL:
            continue
        binding = None
        if asset.entity_id:
            binding = (
                db.query(SeriesEntityBinding)
                .filter(
                    SeriesEntityBinding.project_id == project_id,
                    SeriesEntityBinding.entity_type == asset.asset_type,
                    SeriesEntityBinding.entity_id == asset.entity_id,
                )
                .first()
            )
        if binding is None:
            continue
        identity = db.get(SeriesAsset, binding.series_asset_id)
        if identity is None:
            continue
        identity.canonical_asset_id = asset.id
        identity.canonical_asset_version = asset.version
        identity.updated_at = _now()
        out.append(
            {
                "series_asset_id": identity.id,
                "candidate_asset_id": asset.id,
                "candidate_version": asset.version,
            }
        )
    if out:
        db.flush()
    return {"candidates": out}


def _upsert_library_snapshot(
    db: Session,
    *,
    series: Series,
    identity: SeriesAsset,
    asset: Asset,
    item_name: str,
    episode_id: str | None,
) -> SeriesLibraryAsset:
    source = library_service._abs_path(asset.file_path)
    if source is None or not source.exists():
        raise errors.invalid_request("候选资产还没有图片文件，无法审核入库")
    normalized = normalize_name(item_name)
    existing = (
        db.query(SeriesLibraryAsset)
        .filter(
            SeriesLibraryAsset.series_id == series.id,
            SeriesLibraryAsset.asset_type == identity.asset_type,
            SeriesLibraryAsset.normalized_name == normalized,
        )
        .first()
    )
    if existing is not None:
        item_id = existing.id
        file_path, thumb_path = library_service._write_library_file(series.id, item_id, source)
        existing.file_path = file_path
        existing.thumb_path = thumb_path
        existing.source_episode_id = episode_id or existing.source_episode_id
        existing.source_asset_id = asset.id
        return existing
    item_id = ids.series_library_asset_id()
    file_path, thumb_path = library_service._write_library_file(series.id, item_id, source)
    row = SeriesLibraryAsset(
        id=item_id,
        series_id=series.id,
        asset_type=identity.asset_type,
        name=item_name[:200],
        normalized_name=normalized,
        file_path=file_path,
        thumb_path=thumb_path,
        source_episode_id=episode_id,
        source_asset_id=asset.id,
        created_at=_now(),
    )
    db.add(row)
    db.flush()
    return row


def _write_approval_refs(
    db: Session,
    *,
    series: Series,
    identity: SeriesAsset,
    asset: Asset,
    approved_version: int,
    variant: SeriesAssetVariant | None,
    item: SeriesLibraryAsset,
) -> list[dict[str, Any]]:
    """审核通过后给引用该实体的各集写 EpisodeAssetRef（复制快照）。"""
    synced: list[dict[str, Any]] = []
    for ep in _find_referencing_episodes(db, series, identity):
        project = continue_service.ensure_project(db, series, ep)
        display_name = identity.canonical_name
        if variant is not None:
            display_name = f"{identity.canonical_name}·{variant.name}"[:100]
        local = library_service._copy_library_into_project(
            db,
            project=project,
            item=item,
            asset_type=identity.asset_type,
            name=display_name[:200],
        )
        snapshot = dict(local.input_snapshot or {})
        snapshot.update(
            {
                "series_asset_id": identity.id,
                "series_variant_id": variant.id if variant else None,
                "series_snapshot_version": approved_version,
                "approved_from_entity_id": identity.id,
            }
        )
        local.input_snapshot = snapshot
        local.updated_at = _now()
        # 同步为当前实体主图指针（显式审核/同步动作，可覆盖旧快照指针）
        model = _ENTITY_MODEL[identity.asset_type]
        entity = _ensure_local_entity(
            db,
            project,
            asset_type=identity.asset_type,
            display_name=identity.canonical_name,
            appearance=identity.appearance,
            description=identity.description,
            episode_no=ep.episode_number,
        )
        setattr(entity, _ENTITY_POINTER[identity.asset_type], local.id)
        local.entity_type = identity.asset_type
        local.entity_id = entity.id
        ref = (
            db.query(EpisodeAssetRef)
            .filter(
                EpisodeAssetRef.episode_id == ep.id,
                EpisodeAssetRef.asset_id == local.id,
                EpisodeAssetRef.asset_version == local.version,
                EpisodeAssetRef.usage_type == identity.asset_type,
            )
            .first()
        )
        if ref is None:
            ref = EpisodeAssetRef(
                id=ids.episode_asset_ref_id(),
                episode_id=ep.id,
                asset_id=local.id,
                asset_version=local.version,
                usage_type=identity.asset_type,
                is_required=False,
                source="series_approval",
                created_at=_now(),
                variant_id=variant.id if variant else None,
                script_version_id=ep.script_current_version_id,
                content_hash=ep.chapter_hash,
            )
            db.add(ref)
        db.flush()
        synced.append(
            {
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "asset_id": local.id,
                "asset_version": local.version,
                "ref_id": ref.id,
            }
        )
    return synced


def approve_asset(
    db: Session,
    series: Series,
    *,
    target_id: str,
    version: int | None = None,
) -> dict[str, Any]:
    """审核通过：写 approved_asset_version、更新公共库、给引用集写 EpisodeAssetRef。"""
    variant = db.get(SeriesAssetVariant, target_id)
    identity: SeriesAsset | None = None
    if variant is not None:
        identity = db.get(SeriesAsset, variant.series_asset_id)
        if identity is None or identity.series_id != series.id:
            raise errors.series_asset_not_found()
        if not variant.project_asset_id:
            raise errors.invalid_request("该变体还没有出图候选，无法审核")
        asset = db.get(Asset, variant.project_asset_id)
        if asset is None:
            raise errors.invalid_request("候选资产不存在")
        if version is not None and asset.version != version:
            alt = (
                db.query(Asset)
                .filter(
                    Asset.project_id == asset.project_id,
                    Asset.asset_type == asset.asset_type,
                    Asset.name == asset.name,
                    Asset.version == version,
                )
                .first()
            )
            if alt is not None:
                asset = alt
        variant.asset_version = asset.version
        variant.project_asset_id = asset.id
        variant.updated_at = _now()
        item_name = f"{identity.canonical_name}·{variant.name}"
        item = _upsert_library_snapshot(
            db, series=series, identity=identity, asset=asset,
            item_name=item_name, episode_id=variant.source_episode_id,
        )
        synced = _write_approval_refs(
            db, series=series, identity=identity, asset=asset,
            approved_version=asset.version, variant=variant, item=item,
        )
        identity.updated_at = _now()
        bump_library_version(series)
        db.commit()
        return {
            "series_asset_id": identity.id,
            "variant_id": variant.id,
            "approved_version": asset.version,
            "library_item_id": item.id,
            "affected_episodes": synced,
            "entity": identity,
            "variant": variant,
        }

    identity = db.get(SeriesAsset, target_id)
    if identity is None or identity.series_id != series.id:
        raise errors.series_asset_not_found()
    asset_id = identity.canonical_asset_id or identity.asset_id
    if not asset_id:
        raise errors.invalid_request("该实体还没有出图候选，无法审核")
    asset = db.get(Asset, asset_id)
    if asset is None:
        raise errors.invalid_request("候选资产不存在")
    if version is not None and asset.version != version:
        alt = (
            db.query(Asset)
            .filter(
                Asset.project_id == asset.project_id,
                Asset.asset_type == asset.asset_type,
                Asset.name == asset.name,
                Asset.version == version,
            )
            .first()
        )
        if alt is not None:
            asset = alt
    source_episode = _anchor_episode(db, series, identity)
    now = _now()
    identity.asset_id = asset.id
    identity.canonical_asset_id = asset.id
    identity.canonical_asset_version = asset.version
    identity.approved_asset_version = asset.version
    identity.entity_status = "confirmed"
    identity.updated_at = now
    item = _upsert_library_snapshot(
        db, series=series, identity=identity, asset=asset,
        item_name=identity.canonical_name, episode_id=source_episode.id,
    )
    synced = _write_approval_refs(
        db, series=series, identity=identity, asset=asset,
        approved_version=asset.version, variant=None, item=item,
    )
    bump_library_version(series)
    db.commit()
    db.refresh(identity)
    return {
        "series_asset_id": identity.id,
        "approved_version": asset.version,
        "library_item_id": item.id,
        "affected_episodes": synced,
        "entity": identity,
    }


def episode_snapshot_status(db: Session, series: Series, identity: SeriesAsset) -> list[dict[str, Any]]:
    """各集当前引用快照版本与实体 approved_asset_version 比对（有新版本提示）。"""
    refs = (
        db.query(EpisodeAssetRef, SeriesEpisode)
        .join(SeriesEpisode, EpisodeAssetRef.episode_id == SeriesEpisode.id)
        .filter(SeriesEpisode.series_id == series.id)
        .all()
    )
    by_ep: dict[str, dict[str, Any]] = {}
    for ref, ep in refs:
        local = db.get(Asset, ref.asset_id)
        snapshot = (local.input_snapshot or {}) if local is not None else {}
        if snapshot.get("series_asset_id") != identity.id and snapshot.get("linked_from_series_asset") != identity.id:
            continue
        version = int(snapshot.get("series_snapshot_version") or snapshot.get("linked_from_asset_version") or ref.asset_version or 0)
        current = by_ep.get(ep.id)
        if current is None or version > current["snapshot_version"]:
            by_ep[ep.id] = {
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "snapshot_version": version,
                "approved_version": identity.approved_asset_version,
                "has_new_version": bool(
                    identity.approved_asset_version
                    and version < int(identity.approved_asset_version)
                ),
            }
    return sorted(by_ep.values(), key=lambda x: x["episode_number"])


def sync_series_refs(
    db: Session,
    series: Series,
    *,
    episode_ids: list[str] | None = None,
) -> dict[str, Any]:
    """批量同步公共库新版本到各集快照（显式动作，逐集复制新快照并写引用）。"""
    episodes_query = db.query(SeriesEpisode).filter(SeriesEpisode.series_id == series.id)
    if episode_ids:
        episodes_query = episodes_query.filter(SeriesEpisode.id.in_(episode_ids))
    episodes = episodes_query.order_by(SeriesEpisode.episode_number.asc()).all()
    identities = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series.id,
            SeriesAsset.asset_id.is_not(None),
            SeriesAsset.lifecycle_status == "active",
            SeriesAsset.approved_asset_version.isnot(None),
        )
        .all()
    )
    updated: list[dict] = []
    skipped: list[dict] = []
    for ep in episodes:
        for identity in identities:
            if ep not in _find_referencing_episodes(db, series, identity):
                continue
            status_rows = {r["episode_id"]: r for r in episode_snapshot_status(db, series, identity)}
            current = status_rows.get(ep.id)
            if current and not current["has_new_version"]:
                skipped.append(
                    {
                        "episode_id": ep.id,
                        "series_asset_id": identity.id,
                        "reason": "up_to_date",
                    }
                )
                continue
            asset = db.get(Asset, identity.canonical_asset_id or identity.asset_id)
            if asset is None:
                skipped.append(
                    {"episode_id": ep.id, "series_asset_id": identity.id, "reason": "asset_missing"}
                )
                continue
            project = continue_service.ensure_project(db, series, ep)
            local, _created, _note = create_local_reference_asset(
                db,
                series=series,
                series_asset=identity,
                source_asset=asset,
                episode=ep,
            )
            snapshot = dict(local.input_snapshot or {})
            snapshot.update(
                {
                    "series_asset_id": identity.id,
                    "series_snapshot_version": int(identity.approved_asset_version or asset.version),
                }
            )
            local.input_snapshot = snapshot
            local.updated_at = _now()
            entity = _ensure_local_entity(
                db,
                project,
                asset_type=identity.asset_type,
                display_name=identity.canonical_name,
                appearance=identity.appearance,
                description=identity.description,
                episode_no=ep.episode_number,
            )
            setattr(entity, _ENTITY_POINTER[identity.asset_type], local.id)
            local.entity_type = identity.asset_type
            local.entity_id = entity.id
            ref = (
                db.query(EpisodeAssetRef)
                .filter(
                    EpisodeAssetRef.episode_id == ep.id,
                    EpisodeAssetRef.asset_id == local.id,
                    EpisodeAssetRef.asset_version == local.version,
                    EpisodeAssetRef.usage_type == identity.asset_type,
                )
                .first()
            )
            if ref is None:
                ref = EpisodeAssetRef(
                    id=ids.episode_asset_ref_id(),
                    episode_id=ep.id,
                    asset_id=local.id,
                    asset_version=local.version,
                    usage_type=identity.asset_type,
                    is_required=False,
                    source="series_sync_refs",
                    created_at=_now(),
                    script_version_id=ep.script_current_version_id,
                    content_hash=ep.chapter_hash,
                )
                db.add(ref)
            updated.append(
                {
                    "episode_id": ep.id,
                    "series_asset_id": identity.id,
                    "asset_id": local.id,
                    "asset_version": local.version,
                }
            )
        db.commit()
    return {"updated": updated, "skipped": skipped}
