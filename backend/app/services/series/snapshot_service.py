"""连续性快照按集计算与回放。

规则（对应文档 §4.6）：
- 第 K 集确认时的基准快照 = 第 K-1 集那份快照（based_on_episode_id = 第 K-1 集，取最大 version）。
- 第 1 集用空状态。
- 修订第 K 集后，第 K+1..M 集按各自已入账提案顺序重放，并标记 needs_review。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    ContinuityChangeProposal,
    ContinuitySnapshot,
    Series,
    SeriesEpisode,
    ids,
)


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def state_hash(state: dict | None) -> str:
    raw = json.dumps(state or {}, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def apply_state_patch(state: dict | None, proposal: dict | None) -> dict:
    """把提案中的结构化状态变更合并进快照；不做语义推断。"""
    merged = json.loads(json.dumps(state or {}))
    data = proposal or {}
    # 兼容直接给 characters/props/scenes，或包在 state_patch 里两种写法
    patch = data.get("state_patch") if isinstance(data.get("state_patch"), dict) else data
    for key in ("characters", "props", "scenes"):
        incoming = patch.get(key)
        if not isinstance(incoming, dict):
            continue
        bucket = merged.setdefault(key, {})
        for asset_id, item in incoming.items():
            if not isinstance(item, dict):
                continue
            current = bucket.get(asset_id) or {}
            current.update(item)
            bucket[asset_id] = current
    return merged


def snapshot_for_episode(db: Session, series_id: str, episode_id: str) -> ContinuitySnapshot | None:
    return (
        db.query(ContinuitySnapshot)
        .filter(
            ContinuitySnapshot.series_id == series_id,
            ContinuitySnapshot.based_on_episode_id == episode_id,
        )
        .order_by(ContinuitySnapshot.version.desc())
        .first()
    )


def base_snapshot(db: Session, series_id: str, episode_number: int) -> ContinuitySnapshot | None:
    """第 K 集的基准快照：第 K-1 集最新那份；K=1 返回 None。"""
    if episode_number <= 1:
        return None
    prev = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series_id,
            SeriesEpisode.episode_number < episode_number,
            SeriesEpisode.script_status.in_(("confirmed", "needs_review")),
        )
        .order_by(SeriesEpisode.episode_number.desc())
        .first()
    )
    if prev is None:
        return None
    return snapshot_for_episode(db, series_id, prev.id)


def next_snapshot_version(db: Session, series_id: str) -> int:
    latest = (
        db.query(func.max(ContinuitySnapshot.version))
        .filter(ContinuitySnapshot.series_id == series_id)
        .scalar()
    )
    return int(latest or 0) + 1


def create_snapshot(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    script_version_id: str,
    base_state: dict | None,
    proposal: dict | None,
    created_by: str = "user",
) -> ContinuitySnapshot:
    state = apply_state_patch(base_state, proposal)
    row = ContinuitySnapshot(
        id=ids.continuity_snapshot_id(),
        series_id=series.id,
        mainline_id=series.mainline_id or "main",
        version=next_snapshot_version(db, series.id),
        based_on_episode_id=episode.id,
        based_on_script_version_id=script_version_id,
        state_json=state,
        state_hash=state_hash(state),
        created_at=_now(),
        created_by=created_by,
    )
    db.add(row)
    db.flush()
    return row


def replay_downstream(
    db: Session,
    *,
    series: Series,
    from_episode_number: int,
    trigger: SeriesEpisode,
) -> list[dict[str, Any]]:
    """从 from_episode_number+1 开始，按顺序重放已确认集的快照并标记需复核。"""
    episodes = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series.id,
            SeriesEpisode.episode_number > from_episode_number,
            SeriesEpisode.script_status.in_(("confirmed", "needs_review")),
        )
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    touched: list[dict[str, Any]] = []
    previous_snapshot = snapshot_for_episode(db, series.id, trigger.id)
    for episode in episodes:
        script_version_id = episode.confirmed_script_version_id
        if not script_version_id:
            continue
        proposal = (
            db.query(ContinuityChangeProposal)
            .filter(
                ContinuityChangeProposal.episode_id == episode.id,
                ContinuityChangeProposal.script_version_id == script_version_id,
                ContinuityChangeProposal.status == "committed",
            )
            .order_by(ContinuityChangeProposal.created_at.desc())
            .first()
        )
        snapshot = create_snapshot(
            db,
            series=series,
            episode=episode,
            script_version_id=script_version_id,
            base_state=previous_snapshot.state_json if previous_snapshot else None,
            proposal=proposal.proposal_json if proposal else None,
            created_by="system",
        )
        previous_snapshot = snapshot
        episode.script_status = "needs_review"
        episode.continuity_status = "needs_review"
        episode.review_reason = {
            "trigger_episode_id": trigger.id,
            "trigger_episode_number": trigger.episode_number,
            "snapshot_version": snapshot.version,
            "message": f"第 {trigger.episode_number} 集已修订，本集需要复核",
        }
        episode.updated_at = _now()
        touched.append(
            {
                "episode_id": episode.id,
                "episode_number": episode.episode_number,
                "snapshot_version": snapshot.version,
            }
        )
    db.flush()
    return touched
