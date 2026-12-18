"""系列工作台摘要：服务端统一判断「下一步该做什么」。

纪律（计划 §4.2 / §11.1）：
- `recommended_action` 只代表**推荐**操作，不是全局互斥锁；其他并行操作仍可执行。
- `attention_items` 可以同时包含多集待审核、失败、制作中。
- 不返回伪造的全局百分比进度；所有计数都是真实查询结果。
- 生产状态绝不参与「能否提交/分析下一集」的判断。
"""
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    ContinuitySnapshot,
    Job,
    Project,
    Series,
    SeriesAsset,
    SeriesAssetProposal,
    SeriesBibleVersion,
    SeriesEpisode,
    SeriesKnowledgeProposal,
    SeriesScriptVersion,
)
from app.services.series import episode_service
from app.services.series.series_service import project_cover_urls

# 生产状态视为「正在进行」的集合（仅用于摘要展示，不作为门禁）
_ACTIVE_PRODUCTION = ("queued", "running", "reviewing")


def _parse_status(db: Session, episode: SeriesEpisode) -> str:
    """Project 制作解析状态：从 Project / ParseVersion / Job 派生，不新增落库字段。

    关键口径：**在途任务优先**，其次是「最新候选版本」与已确认指针的关系。
    旧实现先看已确认指针，重传剧本并重新解析时会一直显示「已确认」，
    导致剧集页和保存后轮询误以为解析已完成。
    """
    from app.models import Job, ParseVersion

    if not episode.project_id:
        return "not_started"
    project = db.get(Project, episode.project_id)
    if project is None:
        return "not_started"

    running = (
        db.query(Job.id)
        .filter(
            Job.project_id == project.id,
            Job.job_type == "script_agent",
            Job.status.in_(("queued", "running")),
        )
        .first()
    )
    if running:
        return "analyzing"

    latest_job = (
        db.query(Job)
        .filter(Job.project_id == project.id, Job.job_type == "script_agent")
        .order_by(Job.created_at.desc())
        .first()
    )
    latest_pv = (
        db.query(ParseVersion)
        .filter(ParseVersion.project_id == project.id)
        .order_by(ParseVersion.created_at.desc())
        .first()
    )

    if project.current_parse_version_id:
        # 没有比已确认版本更新的解析结果：旧版本仍然有效
        if latest_pv is None or latest_pv.id == project.current_parse_version_id:
            return "confirmed"
        failed_latest = bool(
            latest_job is not None
            and latest_job.status == "failed"
            and latest_pv.completion_status != "complete"
        )
        return "failed" if failed_latest else "review"

    if (
        latest_job is not None
        and latest_job.status == "failed"
        and (latest_pv is None or latest_pv.completion_status != "complete")
    ):
        return "failed"
    return "review" if latest_pv is not None else "not_started"


def _latest_parse_version(db: Session, episode: SeriesEpisode):
    """本集最新的解析版本（含尚未确认的候选），供前端确认解析时使用。"""
    from app.models import ParseVersion

    if not episode.project_id:
        return None
    project = db.get(Project, episode.project_id)
    if project is None:
        return None
    return (
        db.query(ParseVersion)
        .filter(ParseVersion.project_id == project.id)
        .order_by(ParseVersion.created_at.desc())
        .first()
    )


def episode_view(
    db: Session,
    episode: SeriesEpisode,
    covers: dict[str, str | None] | None = None,
    asset_pending: int | None = None,
) -> dict[str, Any]:
    """单集的两条独立状态 + 三种确认就绪度（前端只渲染，不自己推导）。"""
    parse_status = _parse_status(db, episode)
    analysis_elapsed_seconds: int | None = None
    if parse_status == "analyzing" and episode.project_id:
        running_job = (
            db.query(Job)
            .filter(
                Job.project_id == episode.project_id,
                Job.job_type == "script_agent",
                Job.status.in_(("queued", "running")),
            )
            .order_by(Job.created_at.asc())
            .first()
        )
        if running_job is not None and running_job.created_at is not None:
            elapsed = (datetime.now() - running_job.created_at).total_seconds()
            analysis_elapsed_seconds = max(0, int(elapsed))
    parse_version = _latest_parse_version(db, episode)
    latest_script = (
        db.query(SeriesScriptVersion)
        .filter(SeriesScriptVersion.episode_id == episode.id)
        .order_by(SeriesScriptVersion.version.desc())
        .first()
    )
    proposal = None
    if episode.knowledge_proposal_id:
        proposal = db.get(SeriesKnowledgeProposal, episode.knowledge_proposal_id)
    pending_knowledge = (
        db.query(func.count(SeriesKnowledgeProposal.id))
        .filter(
            SeriesKnowledgeProposal.episode_id == episode.id,
            SeriesKnowledgeProposal.status.in_(("proposed", "conflict")),
        )
        .scalar()
        or 0
    )
    if asset_pending is None:
        asset_pending = int(
            db.query(func.count(SeriesAssetProposal.id))
            .filter(
                SeriesAssetProposal.episode_id == episode.id,
                SeriesAssetProposal.status.in_(("proposed", "stale")),
            )
            .scalar()
            or 0
        )
    return {
        "episode_id": episode.id,
        "series_id": episode.series_id,
        "episode_number": episode.episode_number,
        "title": episode.title,
        "synopsis": episode.synopsis,
        "project_id": episode.project_id,
        "project_episode_no": episode.project_episode_no,
        # 剧集卡封面：来自该集绑定项目的现有资产；无项目时留空由前端回退占位
        "cover_url": (covers or {}).get(episode.project_id or "") or None,
        "script_status": episode.script_status,
        "production_status": episode_service.resolve_production_status(db, episode),
        "continuity_status": episode.continuity_status,
        "narrative_status": episode.narrative_status,
        "knowledge_status": episode.knowledge_status,
        # 三类确认分别返回，不用单一 analysis_confirmed 冒充全部
        "project_parse_status": parse_status,
        "analysis_elapsed_seconds": analysis_elapsed_seconds,
        # 当前解析版本（供前端直达解析确认，不暴露 job_id 等工程细节）
        "project_parse_version_id": parse_version.id if parse_version else None,
        "narrative_confirmed": episode.script_status == "confirmed",
        "knowledge_confirmed": episode.knowledge_status == "knowledge_confirmed",
        "pending_knowledge_proposals": int(pending_knowledge),
        "series_script_version_id": latest_script.id if latest_script else None,
        "content_hash": latest_script.content_hash if latest_script else None,
        "analysis_status": latest_script.analysis_status if latest_script else None,
        "knowledge_proposal_id": proposal.id if proposal else None,
        "knowledge_is_provisional": bool(proposal.is_provisional) if proposal else False,
        # V5：资产匹配待审核数（提案数，不可当作已确认公共资产数）
        "pending_asset_proposals": int(asset_pending or 0),
        "updated_at": episode.updated_at,
    }


def _knowledge_summary(db: Session, series_id: str) -> dict[str, Any]:
    active = (
        db.query(SeriesBibleVersion)
        .filter(
            SeriesBibleVersion.series_id == series_id,
            SeriesBibleVersion.is_active.is_(True),
        )
        .order_by(SeriesBibleVersion.version.desc())
        .first()
    )
    content = dict((active.content if active else {}) or {})
    characters = [
        c for c in (content.get("character_profiles") or []) if isinstance(c, dict)
    ]
    worldbuilding = content.get("worldbuilding") or {}
    pending = (
        db.query(func.count(SeriesKnowledgeProposal.id))
        .filter(
            SeriesKnowledgeProposal.series_id == series_id,
            SeriesKnowledgeProposal.status.in_(("proposed", "conflict")),
        )
        .scalar()
        or 0
    )
    if pending:
        status = "待审核"
    elif characters or worldbuilding:
        status = "已确认"
    elif active is not None:
        status = "未建立"
    else:
        status = "未建立"
    return {
        "bible_version_id": active.id if active else None,
        "bible_version": active.version if active else 0,
        "schema_version": active.schema_version if active else None,
        "worldbuilding_dimensions": len([k for k, v in worldbuilding.items() if v]),
        # 只统计已确认档案，不把 AI 候选算作正式人物数
        "character_count": len(characters),
        "character_names": [
            str(c.get("canonical_name")) for c in characters[:8] if c.get("canonical_name")
        ],
        "pending_proposals": int(pending),
        "status": status,
    }


def _pending_asset_proposals_by_episode(
    db: Session, episode_ids: list[str]
) -> dict[str, int]:
    """批量统计每集待审核资产提案数（避免逐集查询）。"""
    if not episode_ids:
        return {}
    rows = (
        db.query(SeriesAssetProposal.episode_id, func.count(SeriesAssetProposal.id))
        .filter(
            SeriesAssetProposal.episode_id.in_(episode_ids),
            SeriesAssetProposal.status.in_(("proposed", "stale")),
        )
        .group_by(SeriesAssetProposal.episode_id)
        .all()
    )
    return {ep_id: int(count or 0) for ep_id, count in rows}


def _shared_asset_counts(db: Session, series_id: str) -> dict[str, int]:
    """公共素材库计数（人工收录的快照条目，不再有“待审提案”）。"""
    from app.models import SeriesLibraryAsset

    rows = (
        db.query(SeriesLibraryAsset.asset_type, func.count(SeriesLibraryAsset.id))
        .filter(SeriesLibraryAsset.series_id == series_id)
        .group_by(SeriesLibraryAsset.asset_type)
        .all()
    )
    counts = {"characters": 0, "scenes": 0, "props": 0, "total": 0}
    mapping = {"character": "characters", "scene": "scenes", "prop": "props"}
    for asset_type, count in rows:
        key = mapping.get(asset_type)
        if key:
            counts[key] = int(count or 0)
            counts["total"] += int(count or 0)
    return counts


def workspace_summary(db: Session, series: Series) -> dict[str, Any]:
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    covers = project_cover_urls(db, [ep.project_id or "" for ep in episodes])
    pending_assets = _pending_asset_proposals_by_episode(db, [ep.id for ep in episodes])
    views = [
        episode_view(db, ep, covers, asset_pending=pending_assets.get(ep.id, 0))
        for ep in episodes
    ]

    counts = {
        "script_received": sum(1 for e in views if e["series_script_version_id"]),
        "analysis_running": sum(
            1 for e in views if e["narrative_status"] == "analyzing" or e["project_parse_status"] == "analyzing"
        ),
        "analysis_review": sum(
            1
            for e in views
            if e["narrative_status"] == "analysis_review"
            or e["project_parse_status"] == "review"
            or e["pending_knowledge_proposals"] > 0
        ),
        "narrative_confirmed": sum(1 for e in views if e["narrative_confirmed"]),
        "knowledge_confirmed": sum(1 for e in views if e["knowledge_confirmed"]),
        "production_running": sum(
            1 for e in views if e["production_status"] in _ACTIVE_PRODUCTION
        ),
        "production_completed": sum(
            1 for e in views if e["production_status"] == "completed"
        ),
        "production_failed": sum(1 for e in views if e["production_status"] == "failed"),
        "analysis_failed": sum(
            1 for e in views if e["narrative_status"] == "failed"
        ),
        "knowledge_failed": sum(
            1 for e in views if e["knowledge_status"] == "knowledge_failed"
        ),
        # V5：资产匹配待审核（提案数，不等于已确认公共资产）
        "asset_mapping_review": sum(
            1 for e in views if e["pending_asset_proposals"] > 0
        ),
    }

    attention: list[dict[str, Any]] = []
    for e in views:
        no = e["episode_number"]
        if e["narrative_status"] == "failed":
            attention.append(
                {
                    "kind": "analysis_failed",
                    "episode_id": e["episode_id"],
                    "episode_number": no,
                    "label": f"第 {no} 集剧情分析失败，可重试",
                    "severity": "error",
                }
            )
        if e["knowledge_status"] == "knowledge_failed":
            attention.append(
                {
                    "kind": "knowledge_failed",
                    "episode_id": e["episode_id"],
                    "episode_number": no,
                    "label": f"第 {no} 集世界观/人物提取失败，可单独重试",
                    "severity": "error",
                }
            )
        if e["production_status"] == "failed":
            attention.append(
                {
                    "kind": "production_failed",
                    "episode_id": e["episode_id"],
                    "episode_number": no,
                    "label": f"第 {no} 集制作失败",
                    "severity": "error",
                }
            )
        if e["pending_knowledge_proposals"] > 0:
            attention.append(
                {
                    "kind": "knowledge_review",
                    "episode_id": e["episode_id"],
                    "episode_number": no,
                    "label": f"第 {no} 集有 {e['pending_knowledge_proposals']} 条世界观/人物更新待审核",
                    "severity": "warning",
                }
            )
        if e["narrative_status"] == "analysis_review":
            attention.append(
                {
                    "kind": "narrative_review",
                    "episode_id": e["episode_id"],
                    "episode_number": no,
                    "label": f"第 {no} 集分析结果待审核确认",
                    "severity": "warning",
                }
            )
        if e["pending_asset_proposals"] > 0:
            attention.append(
                {
                    "kind": "asset_review",
                    "episode_id": e["episode_id"],
                    "episode_number": no,
                    "label": f"第 {no} 集有 {e['pending_asset_proposals']} 条资产匹配待审核",
                    "severity": "warning",
                }
            )
        if e["production_status"] in ("queued", "running"):
            attention.append(
                {
                    "kind": "production_running",
                    "episode_id": e["episode_id"],
                    "episode_number": no,
                    "label": f"第 {no} 集正在制作",
                    "severity": "info",
                }
            )

    next_number = (max((e["episode_number"] for e in views), default=0)) + 1
    recommended = _recommend(views, next_number, series)
    shared = _shared_asset_counts(db, series.id)
    from app.services.series.entity_asset_service import asset_readiness

    readiness = asset_readiness(db, series.id)

    return {
        "series_id": series.id,
        "series_name": series.name,
        "series_status": series.status,
        "description": series.description,
        "genre": series.genre,
        "style": series.style,
        "next_episode_number": next_number,
        "state_version": series.state_version,
        "asset_library_version": int(series.asset_library_version or 1),
        "shared_asset_counts": shared,
        "library_asset_total": shared["total"],
        # 资产出图 → 存入公共资产库是进入分析与制作的必须环节
        "asset_readiness": readiness,
        "episode_counts": counts,
        "episodes": views,
        "knowledge": _knowledge_summary(db, series.id),
        "recommended_action": recommended,
        "attention_items": attention,
        "active_production_jobs": [
            {
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "production_status": e["production_status"],
                "project_id": e["project_id"],
            }
            for e in views
            if e["production_status"] in _ACTIVE_PRODUCTION
        ],
        "updated_at": series.updated_at,
    }


def _recommend(
    views: list[dict[str, Any]], next_number: int, series: Series
) -> dict[str, Any]:
    """推荐下一步：提交剧本 → 解析制作数据 → 进入制作 → 提交下一集。"""
    if series.status != "active":
        return {"type": "none", "label": "连续集已归档，恢复后可继续提交剧本"}

    for e in views:
        if e["project_parse_status"] == "failed":
            return {
                "type": "retry_parse",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"第 {e['episode_number']} 集解析失败，去重试",
            }

    for e in views:
        if not e["series_script_version_id"]:
            return {
                "type": "submit_script",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"提交第 {e['episode_number']} 集剧本",
            }

    for e in views:
        if e["project_parse_status"] in ("not_started", "review", "analyzing"):
            return {
                "type": "parse_episode",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"解析第 {e['episode_number']} 集制作数据",
            }

    for e in views:
        if e["project_parse_status"] == "confirmed" and e["production_status"] == "not_started":
            return {
                "type": "start_production",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"进入第 {e['episode_number']} 集制作",
            }

    return {
        "type": "submit_script",
        "episode_number": next_number,
        "label": f"提交第 {next_number} 集剧本",
    }


def latest_snapshot_version(db: Session, series_id: str) -> int | None:
    row = (
        db.query(ContinuitySnapshot)
        .filter(ContinuitySnapshot.series_id == series_id)
        .order_by(ContinuitySnapshot.version.desc())
        .first()
    )
    return row.version if row else None
