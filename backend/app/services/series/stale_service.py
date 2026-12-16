"""过期传播（P5，计划 §6.7）。

规则（Q8）：
- 仅「章节原文（chapter_hash）变化」或「实体标准名 / 外形描述变化」触发；
- 章节变化：本集过期；后续集（episode_number 更大）因注入了其摘要，尚未分析的也标过期；
- 实体变化：引用该实体（source_chapters 对应集）的集标过期；
- 只改某集剧本不影响后续集（不调用本服务）；
- 已分析的集只设提示，不改任何业务数据（剧本版本、分析结果、任务都保留）；
- 未分析的集标过期，由用户勾选后批量重新生成。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.models import SeriesAsset, SeriesEpisode

ANALYZED_NARRATIVE_STATUSES = ("confirmed",)


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _is_analyzed(episode: SeriesEpisode) -> bool:
    return (
        episode.narrative_status in ANALYZED_NARRATIVE_STATUSES
        or bool(episode.analysis_status == "confirmed" if hasattr(episode, "analysis_status") else False)
    )


def mark_downstream_stale(
    db: Session,
    series_id: str,
    reason: str,
    *,
    from_episode: SeriesEpisode | None = None,
    entity_id: str | None = None,
    commit: bool = True,
) -> dict:
    """按章节变化或实体变化标记受影响剧集过期，返回受影响集清单。"""
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series_id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    affected: list[SeriesEpisode] = []
    if from_episode is not None:
        for ep in episodes:
            if ep.id == from_episode.id:
                affected.append(ep)
                continue
            # 本集之后的后续集（注入了本集摘要）；尚未分析才标过期
            if ep.episode_number > from_episode.episode_number and not _is_analyzed(ep):
                affected.append(ep)
    elif entity_id:
        entity = db.get(SeriesAsset, entity_id)
        if entity is None or entity.series_id != series_id:
            return {"affected": [], "analyzed": [], "unanalyzed": []}
        chapters = set(entity.source_chapters or [])
        for ep in episodes:
            if ep.episode_number in chapters:
                affected.append(ep)
    else:
        return {"affected": [], "analyzed": [], "unanalyzed": []}

    now = _now()
    analyzed_ids: list[str] = []
    unanalyzed_ids: list[str] = []
    for ep in affected:
        analyzed = _is_analyzed(ep)
        ep.is_stale = True
        ep.stale_reason = reason[:200]
        ep.updated_at = now
        if analyzed:
            analyzed_ids.append(ep.id)
        else:
            unanalyzed_ids.append(ep.id)
    db.flush()
    if commit:
        db.commit()
    return {
        "affected": [ep.id for ep in affected],
        "analyzed": analyzed_ids,
        "unanalyzed": unanalyzed_ids,
        "reason": reason,
    }


def clear_stale(episode: SeriesEpisode) -> None:
    episode.is_stale = False
    episode.stale_reason = None
    episode.updated_at = _now()
