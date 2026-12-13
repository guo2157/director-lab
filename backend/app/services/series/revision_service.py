"""已确认剧集的修订与影响复核。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Series, SeriesEpisode, SeriesScriptVersion, ids
from app.services import errors

from . import impact_analysis_service


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _confirmed_version(db: Session, episode: SeriesEpisode) -> SeriesScriptVersion | None:
    if episode.confirmed_script_version_id:
        row = db.get(SeriesScriptVersion, episode.confirmed_script_version_id)
        if row is not None:
            return row
    return (
        db.query(SeriesScriptVersion)
        .filter(
            SeriesScriptVersion.episode_id == episode.id,
            SeriesScriptVersion.status == "confirmed",
        )
        .order_by(SeriesScriptVersion.version.desc())
        .first()
    )


def start_revision(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    idea: str | None = None,
    acknowledge_impact: bool = False,
) -> dict[str, Any]:
    """修订已确认集：第一次调用只返回影响分析；确认后才生成新草稿。"""
    confirmed = _confirmed_version(db, episode)
    if confirmed is None:
        raise errors.series_script_status_conflict("该集还没有已确认剧本，无法修订")

    if not acknowledge_impact:
        impact = impact_analysis_service.analyze_script_change(
            db, series=series, episode=episode, script_version=confirmed
        )
        return {"requires_ack": True, "impact": impact, "episode_id": episode.id}

    latest = (
        db.query(func.max(SeriesScriptVersion.version))
        .filter(SeriesScriptVersion.episode_id == episode.id)
        .scalar()
    )
    validation = dict(confirmed.validation_result or {})
    validation["revision_instruction"] = (idea or "").strip()[:2000] or None
    # 修订入口已经完成影响确认：确认草稿时不再重复要求 acknowledge_impact
    validation["impact_acknowledged"] = True
    draft = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=int(latest or 0) + 1,
        content=confirmed.content,
        synopsis=confirmed.synopsis,
        source_context_manifest_id=confirmed.source_context_manifest_id,
        prompt_template_version=confirmed.prompt_template_version,
        model=confirmed.model,
        validation_result=validation,
        continuity_result=None,
        # 修改后必须重新抽取事实，用户核对后才能再次确认
        facts_status="pending",
        status="draft",
        source="ai_revision",
        is_outline=False,
        created_at=_now(),
        created_by="user",
    )
    db.add(draft)
    db.flush()
    db.refresh(draft)
    episode.script_status = "draft"
    episode.script_current_version_id = draft.id
    episode.review_reason = None
    episode.updated_at = _now()
    db.commit()
    return {
        "requires_ack": False,
        "episode_id": episode.id,
        "script_version_id": draft.id,
        "version": draft.version,
    }


def accept_impact_review(
    db: Session, *, series: Series, episode: SeriesEpisode, note: str | None = None
) -> dict[str, Any]:
    """复核通过：保持原剧本，清除 needs_review 标记。"""
    if episode.script_status != "needs_review":
        raise errors.series_script_status_conflict("该集当前不需要复核")
    confirmed = _confirmed_version(db, episode)
    if confirmed is not None and note:
        validation = dict(confirmed.validation_result or {})
        validation["impact_review_note"] = note[:1000]
        confirmed.validation_result = validation
    episode.script_status = "confirmed"
    episode.script_current_version_id = confirmed.id if confirmed else episode.script_current_version_id
    episode.continuity_status = "consistent"
    episode.review_reason = None
    episode.updated_at = _now()
    series.updated_at = _now()
    db.commit()
    return {
        "episode_id": episode.id,
        "script_status": episode.script_status,
        "script_version_id": confirmed.id if confirmed else None,
    }
