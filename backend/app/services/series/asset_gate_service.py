"""基线资产门判定。

基线门（`series.assets_gate_passed_at`）只在首次满足时记录，通过后永久有效：
- 只统计 active 且 `is_incremental=False` 的实体；
- 全部基线实体 `entity_status=confirmed` 且 `approved_asset_version` 非空；
- 基线内没有待入库候选（canonical 版本与已审核版本不一致）；
- 没有 pending 合并候选。

通过后新增实体统一标记 `is_incremental=True`，不参与门控。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.models import Series, SeriesAsset, SeriesEntityMergeCandidate


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def active_baseline_rows(db: Session, series_id: str) -> list[SeriesAsset]:
    return (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series_id,
            SeriesAsset.lifecycle_status == "active",
            SeriesAsset.entity_status.notin_(("archived", "merged")),
            SeriesAsset.is_incremental.is_(False),
        )
        .all()
    )


def pending_merge_count(db: Session, series_id: str) -> int:
    return (
        db.query(SeriesEntityMergeCandidate)
        .filter(
            SeriesEntityMergeCandidate.series_id == series_id,
            SeriesEntityMergeCandidate.kind == "candidate",
            SeriesEntityMergeCandidate.status == "pending",
        )
        .count()
    )


def has_pending_approval(row: SeriesAsset) -> bool:
    """实体已有新候选图但尚未审核入库（或审核版本落后于候选版本）。"""
    if not row.canonical_asset_id:
        return False
    if row.approved_asset_version is None:
        return True
    return row.canonical_asset_version != row.approved_asset_version


def _row_baseline_confirmed(row: SeriesAsset) -> bool:
    return (
        row.entity_status == "confirmed"
        and row.approved_asset_version is not None
        and not has_pending_approval(row)
    )


def baseline_condition_met(rows: list[SeriesAsset], pending_merges: int) -> bool:
    if not rows or pending_merges:
        return False
    return all(_row_baseline_confirmed(row) for row in rows)


def ensure_assets_gate_passed(
    db: Session, series: Series, *, commit: bool = False
) -> bool:
    """基线门已通过返回 True；首次满足时写入通过时间并返回 True。"""
    if series.assets_gate_passed_at is not None:
        return True
    db.flush()
    rows = active_baseline_rows(db, series.id)
    if not baseline_condition_met(rows, pending_merge_count(db, series.id)):
        return False
    series.assets_gate_passed_at = _now()
    if commit:
        db.commit()
    else:
        db.flush()
    return True
