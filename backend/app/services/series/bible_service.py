"""系列设定（Series Bible）版本管理。

纪律：
- 更新设定时只新增版本，绝不覆盖历史版本。
- 同一时刻只有一个 is_active=True 的版本，由同一事务内切换。
- 不自动重写历史剧本，影响分析交由上层展示。
"""
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import SeriesBibleVersion, ids
from app.services import errors

from . import bible_v2
from .series_service import get_series


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def list_bible_versions(db: Session, series_id: str) -> list[SeriesBibleVersion]:
    get_series(db, series_id)
    return (
        db.query(SeriesBibleVersion)
        .filter(SeriesBibleVersion.series_id == series_id)
        .order_by(SeriesBibleVersion.version.desc())
        .all()
    )


def get_bible_version(db: Session, series_id: str, version: int) -> SeriesBibleVersion:
    get_series(db, series_id)
    row = (
        db.query(SeriesBibleVersion)
        .filter(
            SeriesBibleVersion.series_id == series_id,
            SeriesBibleVersion.version == version,
        )
        .first()
    )
    if row is None:
        raise errors.series_bible_not_found()
    return row


def save_bible_version(
    db: Session, series_id: str, *, content: dict, change_summary: str | None, created_by: str
) -> SeriesBibleVersion:
    """保存新版本：递增版本号并激活，旧版本保留但置为非激活。"""
    get_series(db, series_id)
    latest = (
        db.query(func.max(SeriesBibleVersion.version))
        .filter(SeriesBibleVersion.series_id == series_id)
        .scalar()
    )
    next_version = int(latest or 0) + 1
    db.query(SeriesBibleVersion).filter(
        SeriesBibleVersion.series_id == series_id,
        SeriesBibleVersion.is_active.is_(True),
    ).update({SeriesBibleVersion.is_active: False}, synchronize_session=False)

    row = SeriesBibleVersion(
        id=ids.series_bible_version_id(),
        series_id=series_id,
        version=next_version,
        content=content,
        change_summary=change_summary,
        created_by=created_by,
        created_at=_now(),
        is_active=True,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def bible_payload_for_context(db: Session, series_id: str) -> dict[str, Any] | None:
    """供上下文构建使用：只读取当前激活版本；缺失时返回 None，由调用方决定是否失败。"""
    row = (
        db.query(SeriesBibleVersion)
        .filter(
            SeriesBibleVersion.series_id == series_id,
            SeriesBibleVersion.is_active.is_(True),
        )
        .order_by(SeriesBibleVersion.version.desc())
        .first()
    )
    if row is None:
        return None
    return {"version": row.version, "content": row.content or {}}


# ---------------- Bible v2 草稿 / 确认 ----------------


def active_row(db: Session, series_id: str) -> SeriesBibleVersion | None:
    return (
        db.query(SeriesBibleVersion)
        .filter(
            SeriesBibleVersion.series_id == series_id,
            SeriesBibleVersion.is_active.is_(True),
        )
        .order_by(SeriesBibleVersion.version.desc())
        .first()
    )


def draft_row(db: Session, series_id: str) -> SeriesBibleVersion | None:
    return (
        db.query(SeriesBibleVersion)
        .filter(
            SeriesBibleVersion.series_id == series_id,
            SeriesBibleVersion.status == "draft",
        )
        .order_by(SeriesBibleVersion.version.desc())
        .first()
    )


def current_draft_content(db: Session, series_id: str) -> dict[str, Any]:
    """当前可编辑的设定内容：优先草稿，其次已确认版本，最后空 v2。"""
    row = draft_row(db, series_id)
    if row is not None:
        return bible_v2.normalize_bible(row.content)
    active = active_row(db, series_id)
    if active is not None:
        return bible_v2.normalize_bible(active.content)
    return bible_v2.empty_bible()


def get_or_create_draft(db: Session, series_id: str) -> SeriesBibleVersion:
    get_series(db, series_id)
    row = draft_row(db, series_id)
    if row is not None:
        return row
    latest = (
        db.query(func.max(SeriesBibleVersion.version))
        .filter(SeriesBibleVersion.series_id == series_id)
        .scalar()
    )
    row = SeriesBibleVersion(
        id=ids.series_bible_version_id(),
        series_id=series_id,
        version=int(latest or 0) + 1,
        content=current_draft_content(db, series_id),
        change_summary=None,
        created_by="user",
        created_at=_now(),
        is_active=False,
        status="draft",
    )
    db.add(row)
    db.flush()
    return row


def save_draft_content(
    db: Session, series_id: str, content: dict, *, change_summary: str | None = None
) -> SeriesBibleVersion:
    row = get_or_create_draft(db, series_id)
    row.content = bible_v2.apply_user_edits(row.content, content)
    row.change_summary = change_summary
    row.created_by = "user"
    db.flush()
    _sync_setup_status(db, series_id, row.content)
    return row


def confirm_draft(
    db: Session, series_id: str, *, change_summary: str | None = None
) -> tuple[SeriesBibleVersion, bool, list[str]]:
    """确认设定：门槛不满足时不落库；满足时把草稿转为已确认版本。"""
    series = get_series(db, series_id)
    row = get_or_create_draft(db, series_id)
    content = bible_v2.normalize_bible(row.content)
    ready, missing = bible_v2.bible_ready(content)
    if not ready:
        return row, False, missing
    db.query(SeriesBibleVersion).filter(
        SeriesBibleVersion.series_id == series_id,
        SeriesBibleVersion.is_active.is_(True),
    ).update({SeriesBibleVersion.is_active: False}, synchronize_session=False)
    row.content = content
    row.status = "confirmed"
    row.is_active = True
    row.confirmed_at = _now()
    row.change_summary = change_summary or row.change_summary or "确认故事设定"
    row.created_by = "user"
    series.setup_status = "ready"
    series.updated_at = _now()
    db.flush()
    return row, True, []


def _sync_setup_status(db: Session, series_id: str, content: dict) -> None:
    """草稿第一次满足门槛时进入 bible_review；已确认（ready）期间不回退。"""
    series = get_series(db, series_id)
    if series.setup_status == "ready":
        return
    ready, _ = bible_v2.bible_ready(content)
    if ready and series.setup_status == "incubating":
        series.setup_status = "bible_review"
        series.updated_at = _now()
        db.flush()
