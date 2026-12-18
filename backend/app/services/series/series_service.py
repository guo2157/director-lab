"""系列管理服务：创建、查询、更新、归档。

纪律：
- 归档不物理删除任何历史数据。
- 列表中的统计数字全部来自真实查询，缺少数据时返回 0，不填充假数据。
"""
from datetime import datetime
from typing import Any

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.models import (
    Asset,
    Composition,
    Export,
    PlotThread,
    Series,
    SeriesAsset,
    SeriesBibleVersion,
    SeriesEpisode,
    StoryEvent,
)
from app.models import ids
from app.services import errors


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def get_series(db: Session, series_id: str) -> Series:
    s = db.get(Series, series_id)
    if s is None:
        raise errors.series_not_found()
    return s


def get_active_series(db: Session, series_id: str) -> Series:
    s = get_series(db, series_id)
    if s.status != "active":
        raise errors.series_script_status_conflict("连续集已归档，请先恢复后再操作")
    return s


def create_series(db: Session, payload: Any) -> Series:
    s = Series(
        id=ids.series_id(),
        name=payload.name.strip(),
        description=payload.description,
        cover_image=payload.cover_image,
        genre=payload.genre,
        style=payload.style,
        aspect_ratio=payload.aspect_ratio or "16:9",
        language=payload.language or "zh-CN",
        status="active",
        mainline_id="main",
        state_version=1,
    )
    db.add(s)
    db.flush()
    # 创建即建立 Bible V1，避免后续上下文构建时缺项
    bible = SeriesBibleVersion(
        id=ids.series_bible_version_id(),
        series_id=s.id,
        version=1,
        content=payload.bible or {},
        change_summary="初始版本",
        created_by="user",
        created_at=_now(),
        is_active=True,
    )
    db.add(bible)
    db.commit()
    db.refresh(s)
    return s


def update_series(db: Session, series_id: str, payload: Any) -> Series:
    s = get_series(db, series_id)
    data = payload.model_dump(exclude_unset=True, exclude_none=True)
    for key, value in data.items():
        if key == "name":
            value = value.strip()
        setattr(s, key, value)
    s.updated_at = _now()
    db.commit()
    db.refresh(s)
    return s


def archive_series(db: Session, series_id: str) -> Series:
    s = get_series(db, series_id)
    if s.status == "archived":
        raise errors.invalid_state_transition("连续集已归档")
    s.status = "archived"
    s.updated_at = _now()
    db.commit()
    db.refresh(s)
    return s


def unarchive_series(db: Session, series_id: str) -> Series:
    s = get_series(db, series_id)
    if s.status != "archived":
        raise errors.invalid_state_transition("连续集未归档")
    s.status = "active"
    s.updated_at = _now()
    db.commit()
    db.refresh(s)
    return s


# 封面优先级：分镜图 > 场景基准图 > 角色定妆图，与作品卡片的封面口径一致
_COVER_ASSET_TYPES = ("keyframe", "scene", "character")
_COVER_TYPE_RANK = case(
    {"keyframe": 0, "scene": 1, "character": 2},
    value=Asset.asset_type,
    else_=9,
)

_EMPTY_STATS: dict[str, int] = {
    "episode_count": 0,
    "confirmed_script_count": 0,
    "completed_video_count": 0,
    "open_plot_thread_count": 0,
    "bible_version": 0,
}


def _asset_cover_url(asset: Asset) -> str | None:
    """资产封面地址：序列化口径与 /api/assets 一致，带 updated_at 版本戳防缓存。"""
    if not asset.file_path:
        return None
    stamp = int(asset.updated_at.timestamp()) if asset.updated_at else 0
    if asset.thumb_path:
        return f"/api/assets/{asset.id}/file?thumb=true&v={stamp}"
    return f"/api/assets/{asset.id}/file?v={stamp}"


def series_cover_urls(db: Session, rows: list[Series]) -> dict[str, str | None]:
    """批量解析连续集封面：显式 cover_image 优先，否则取共享资产中最有画面感的一张。"""
    covers: dict[str, str | None] = {s.id: s.cover_image or None for s in rows}
    missing = [s.id for s in rows if not covers[s.id]]
    if not missing:
        return covers
    assets = (
        db.query(SeriesAsset.series_id, Asset)
        .join(Asset, Asset.id == SeriesAsset.asset_id)
        .filter(
            SeriesAsset.series_id.in_(missing),
            Asset.asset_type.in_(_COVER_ASSET_TYPES),
        )
        .order_by(SeriesAsset.series_id, _COVER_TYPE_RANK, Asset.updated_at.desc())
        .all()
    )
    for series_id, asset in assets:
        if covers.get(series_id):
            continue
        url = _asset_cover_url(asset)
        if url:
            covers[series_id] = url
    return covers


def project_cover_urls(db: Session, project_ids: list[str]) -> dict[str, str | None]:
    """批量解析单集项目封面：keyframe > scene > character，每个项目取一张。"""
    wanted = sorted({pid for pid in project_ids if pid})
    if not wanted:
        return {}
    assets = (
        db.query(Asset)
        .filter(Asset.project_id.in_(wanted), Asset.asset_type.in_(_COVER_ASSET_TYPES))
        .order_by(Asset.project_id, _COVER_TYPE_RANK, Asset.updated_at.desc())
        .all()
    )
    covers: dict[str, str | None] = {}
    for asset in assets:
        if covers.get(asset.project_id):
            continue
        url = _asset_cover_url(asset)
        if url:
            covers[asset.project_id] = url
    return covers


def series_stats_bulk(db: Session, series_ids: list[str]) -> dict[str, dict[str, int]]:
    """批量派生统计：分组查询替代逐条聚合，避免列表页 N+1。"""
    ids_ = sorted({sid for sid in series_ids if sid})
    if not ids_:
        return {}
    result: dict[str, dict[str, int]] = {sid: dict(_EMPTY_STATS) for sid in ids_}

    episode_rows = (
        db.query(
            SeriesEpisode.series_id,
            func.count(SeriesEpisode.id),
            func.sum(case((SeriesEpisode.script_status == "confirmed", 1), else_=0)),
        )
        .filter(SeriesEpisode.series_id.in_(ids_))
        .group_by(SeriesEpisode.series_id)
        .all()
    )
    for sid, total, confirmed in episode_rows:
        result[sid].update(
            episode_count=int(total or 0),
            confirmed_script_count=int(confirmed or 0),
        )

    # 已合成/已导出视频的集同样计入已完成，避免历史 production_status 残留导致统计偏小
    episodes = (
        db.query(
            SeriesEpisode.series_id,
            SeriesEpisode.project_id,
            SeriesEpisode.production_status,
        )
        .filter(SeriesEpisode.series_id.in_(ids_))
        .all()
    )
    project_ids = sorted({row.project_id for row in episodes if row.project_id})
    done_projects: set[str] = set()
    if project_ids:
        done_projects.update(
            row[0]
            for row in db.query(Composition.project_id)
            .filter(
                Composition.project_id.in_(project_ids),
                Composition.status == "done",
            )
            .distinct()
            .all()
        )
        done_projects.update(
            row[0]
            for row in db.query(Export.project_id)
            .filter(
                Export.project_id.in_(project_ids),
                Export.status == "done",
            )
            .distinct()
            .all()
        )
    completed_counts: dict[str, int] = {}
    for row in episodes:
        if row.production_status == "completed" or (
            row.project_id and row.project_id in done_projects
        ):
            completed_counts[row.series_id] = completed_counts.get(row.series_id, 0) + 1
    for sid in ids_:
        result[sid]["completed_video_count"] = completed_counts.get(sid, 0)

    thread_rows = (
        db.query(PlotThread.series_id, func.count(PlotThread.id))
        .filter(
            PlotThread.series_id.in_(ids_),
            PlotThread.status.in_(("open", "in_progress")),
        )
        .group_by(PlotThread.series_id)
        .all()
    )
    for sid, total in thread_rows:
        result[sid]["open_plot_thread_count"] = int(total or 0)

    bible_rows = (
        db.query(SeriesBibleVersion.series_id, func.max(SeriesBibleVersion.version))
        .filter(
            SeriesBibleVersion.series_id.in_(ids_),
            SeriesBibleVersion.is_active.is_(True),
        )
        .group_by(SeriesBibleVersion.series_id)
        .all()
    )
    for sid, version in bible_rows:
        result[sid]["bible_version"] = int(version or 0)
    return result


def series_stats(db: Session, series_id: str) -> dict[str, int]:
    """单条系列派生统计（详情页复用批量实现，口径只有一个）。"""
    return series_stats_bulk(db, [series_id]).get(series_id, dict(_EMPTY_STATS))


def list_series(
    db: Session,
    *,
    keyword: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[dict], int]:
    q = db.query(Series)
    if status:
        q = q.filter(Series.status == status)
    if keyword:
        like = f"%{keyword.strip()}%"
        q = q.filter(Series.name.like(like))
    total = q.count()
    rows = (
        q.order_by(Series.updated_at.desc(), Series.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    stats_map = series_stats_bulk(db, [s.id for s in rows])
    cover_map = series_cover_urls(db, rows)
    items: list[dict] = []
    for s in rows:
        stats = dict(stats_map.get(s.id, _EMPTY_STATS))
        stats["cover_url"] = cover_map.get(s.id)
        items.append({"series": s, "stats": stats})
    return items, total


def active_bible(db: Session, series_id: str) -> SeriesBibleVersion | None:
    return (
        db.query(SeriesBibleVersion)
        .filter(
            SeriesBibleVersion.series_id == series_id,
            SeriesBibleVersion.is_active.is_(True),
        )
        .order_by(SeriesBibleVersion.version.desc())
        .first()
    )


def confirmed_event_count(db: Session, series_id: str) -> int:
    return int(
        db.query(func.count(StoryEvent.id))
        .filter(
            StoryEvent.series_id == series_id,
            StoryEvent.fact_status == "confirmed",
        )
        .scalar()
        or 0
    )
