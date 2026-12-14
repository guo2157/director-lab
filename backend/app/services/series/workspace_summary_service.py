"""系列工作台摘要：服务端统一判断「下一步该做什么」。

纪律（计划 §4.2 / §11.1）：
- `recommended_action` 只代表**推荐**操作，不是全局互斥锁；其他并行操作仍可执行。
- `attention_items` 可以同时包含多集待审核、失败、制作中。
- 不返回伪造的全局百分比进度；所有计数都是真实查询结果。
- 生产状态绝不参与「能否提交/分析下一集」的判断。
"""
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    ContinuitySnapshot,
    Project,
    Series,
    SeriesBibleVersion,
    SeriesEpisode,
    SeriesKnowledgeProposal,
    SeriesScriptVersion,
)

# 生产状态视为「正在进行」的集合（仅用于摘要展示，不作为门禁）
_ACTIVE_PRODUCTION = ("queued", "running", "reviewing")


def _parse_status(db: Session, episode: SeriesEpisode) -> str:
    """Project 制作解析状态：从 Project / ParseVersion 派生，不新增落库字段。"""
    if not episode.project_id:
        return "not_started"
    project = db.get(Project, episode.project_id)
    if project is None:
        return "not_started"
    if not project.current_parse_version_id:
        # 有在途 script_agent 任务时显示分析中
        from app.models import Job

        running = (
            db.query(Job.id)
            .filter(
                Job.project_id == project.id,
                Job.job_type == "script_agent",
                Job.status.in_(("queued", "running")),
            )
            .first()
        )
        return "analyzing" if running else "not_started"
    from app.models import ParseVersion

    pv = db.get(ParseVersion, project.current_parse_version_id)
    if pv is None:
        return "not_started"
    return "confirmed" if pv.status == "current" else "review"


def episode_view(db: Session, episode: SeriesEpisode) -> dict[str, Any]:
    """单集的两条独立状态 + 三种确认就绪度（前端只渲染，不自己推导）。"""
    parse_status = _parse_status(db, episode)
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
    return {
        "episode_id": episode.id,
        "series_id": episode.series_id,
        "episode_number": episode.episode_number,
        "title": episode.title,
        "synopsis": episode.synopsis,
        "project_id": episode.project_id,
        "project_episode_no": episode.project_episode_no,
        "script_status": episode.script_status,
        "production_status": episode.production_status,
        "continuity_status": episode.continuity_status,
        "narrative_status": episode.narrative_status,
        "knowledge_status": episode.knowledge_status,
        # 三类确认分别返回，不用单一 analysis_confirmed 冒充全部
        "project_parse_status": parse_status,
        "narrative_confirmed": episode.script_status == "confirmed",
        "knowledge_confirmed": episode.knowledge_status == "knowledge_confirmed",
        "pending_knowledge_proposals": int(pending_knowledge),
        "series_script_version_id": latest_script.id if latest_script else None,
        "content_hash": latest_script.content_hash if latest_script else None,
        "analysis_status": latest_script.analysis_status if latest_script else None,
        "knowledge_proposal_id": proposal.id if proposal else None,
        "knowledge_is_provisional": bool(proposal.is_provisional) if proposal else False,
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


def workspace_summary(db: Session, series: Series) -> dict[str, Any]:
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    views = [episode_view(db, ep) for ep in episodes]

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

    return {
        "series_id": series.id,
        "series_name": series.name,
        "series_status": series.status,
        "description": series.description,
        "genre": series.genre,
        "style": series.style,
        "next_episode_number": next_number,
        "state_version": series.state_version,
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
    """按计划 §4.2 的优先级给出**推荐**动作（不是唯一可执行动作）。"""
    if series.status != "active":
        return {"type": "none", "label": "系列已归档，恢复后可继续提交剧本"}

    # 1. 失败任务优先处理
    for e in views:
        if e["narrative_status"] == "failed" or e["knowledge_status"] == "knowledge_failed":
            return {
                "type": "retry_analysis",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"第 {e['episode_number']} 集分析失败，去重试",
            }

    # 2. 待审核的分析结果 / 知识提案
    for e in views:
        if e["pending_knowledge_proposals"] > 0 or e["narrative_status"] == "analysis_review":
            return {
                "type": "review_episode_analysis",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"查看第 {e['episode_number']} 集分析结果",
            }

    # 3. 已收到剧本但还没分析：此时推荐「确认剧情」用户点进去无事可做
    for e in views:
        if e["narrative_status"] in ("received", "stale") and e["series_script_version_id"]:
            return {
                "type": "analyze_episode",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"分析第 {e['episode_number']} 集剧本",
            }

    # 4. 有待确认的剧情 / 知识
    for e in views:
        if e["narrative_status"] == "analysis_review" and not e["narrative_confirmed"]:
            return {
                "type": "confirm_episode_narrative",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"确认第 {e['episode_number']} 集剧情",
            }

    # 5. 已具备生产条件但未开始
    for e in views:
        if e["narrative_confirmed"] and e["production_status"] == "not_started":
            return {
                "type": "start_production",
                "episode_id": e["episode_id"],
                "episode_number": e["episode_number"],
                "label": f"进入第 {e['episode_number']} 集制作",
            }

    # 6. 没有待办 → 可以提交下一集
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
