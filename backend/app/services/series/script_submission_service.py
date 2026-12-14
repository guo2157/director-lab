"""用户逐集剧本提交服务（V3）。

业务事实（对应 docs/series/10-user-script-refactor-audit.md）：
- 剧本由用户创作并逐集提供，AI 不创作、不续写、不改写。
- 用户原文是唯一事实来源：本服务只**保存**原文，绝不生成或改写正文。
- 系列层 `SeriesScriptVersion` 与 Project 层 `ScriptVersion` 必须在**同一事务**
  内写入完全一致的正文，并记录 `project_script_version_id` 映射；
  两边 `content_hash` 不一致时禁止排解析任务。

纪律：
1. 幂等：同一 `client_request_id` 重复提交返回同一结果，不重复建 Project / 版本。
2. 不覆盖历史版本：每次提交都新建版本，旧版本标记 `analysis_status=stale`。
3. 建立 Project 只在「该集第一次提交剧本」时发生；历史已绑定则复用。
4. 不修改任何正式剧情状态（story_events / snapshots / state_version）。
"""
import hashlib
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    Project,
    ScriptVersion,
    Series,
    SeriesEpisode,
    SeriesScriptVersion,
)
from app.models import ids
from app.services import errors

from . import continue_service

# 与 Project 剧本版本端点（ScriptVersionCreate.text）保持一致的单集正文上限
MAX_SCRIPT_CHARS = 50000
ANALYSIS_SCHEMA_VERSION = "series_analysis_v1"


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ensure_project(db: Session, series: Series, episode: SeriesEpisode) -> Project:
    """复用既有 Project 或为该集建立真实生产项目（不造无生产意义的假 Project）。"""
    return continue_service.ensure_project(db, series, episode)


def find_by_client_request(
    db: Session, episode_id: str, client_request_id: str | None
) -> SeriesScriptVersion | None:
    if not client_request_id:
        return None
    return (
        db.query(SeriesScriptVersion)
        .filter(
            SeriesScriptVersion.episode_id == episode_id,
            SeriesScriptVersion.client_request_id == client_request_id,
        )
        .first()
    )


def current_user_script(db: Session, episode: SeriesEpisode) -> SeriesScriptVersion | None:
    """当前用户提交版本：优先 latest_received_script_version_id，其次最新 user_provided 版本。"""
    if episode.latest_received_script_version_id:
        row = db.get(SeriesScriptVersion, episode.latest_received_script_version_id)
        if row is not None:
            return row
    return (
        db.query(SeriesScriptVersion)
        .filter(
            SeriesScriptVersion.episode_id == episode.id,
            SeriesScriptVersion.source_kind == "user_provided",
        )
        .order_by(SeriesScriptVersion.version.desc())
        .first()
    )


def latest_script(db: Session, episode_id: str) -> SeriesScriptVersion | None:
    return (
        db.query(SeriesScriptVersion)
        .filter(SeriesScriptVersion.episode_id == episode_id)
        .order_by(SeriesScriptVersion.version.desc())
        .first()
    )


def _next_series_version(db: Session, episode_id: str) -> int:
    current = (
        db.query(func.max(SeriesScriptVersion.version))
        .filter(SeriesScriptVersion.episode_id == episode_id)
        .scalar()
    )
    return int(current or 0) + 1


def _next_project_version(db: Session, project_id: str) -> int:
    current = (
        db.query(func.max(ScriptVersion.version))
        .filter(ScriptVersion.project_id == project_id)
        .scalar()
    )
    return int(current or 0) + 1


def _mark_previous_analysis_stale(db: Session, episode_id: str, keep_id: str) -> None:
    """新版本到达：把旧版本的「分析产物」标记为过期，绝不改动已确认剧本状态。"""
    db.query(SeriesScriptVersion).filter(
        SeriesScriptVersion.episode_id == episode_id,
        SeriesScriptVersion.id != keep_id,
        SeriesScriptVersion.analysis_status.in_(("review", "analyzing", "not_analyzed")),
    ).update({SeriesScriptVersion.analysis_status: "stale"}, synchronize_session=False)


def submit_user_script(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    content: str,
    title: str | None = None,
    production_note: str | None = None,
    client_request_id: str | None = None,
    source_filename: str | None = None,
) -> dict[str, Any]:
    """保存一集用户剧本：返回版本映射与真实状态（不触发任何分析任务）。"""
    if series.status != "active":
        raise errors.series_archived()

    text = (content or "").replace("\r\n", "\n").strip()
    if not text:
        raise errors.series_script_empty()
    if len(text) > MAX_SCRIPT_CHARS:
        raise errors.series_script_too_long(
            f"单集剧本正文不能超过 {MAX_SCRIPT_CHARS} 个字符（当前 {len(text)}）"
        )

    existing = find_by_client_request(db, episode.id, client_request_id)
    if existing is not None:
        return _submission_payload(db, episode, existing, reused=True)

    project = ensure_project(db, series, episode)
    digest = content_hash(text)

    row = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=_next_series_version(db, episode.id),
        content=text,
        synopsis=None,
        validation_result=None,
        continuity_result=None,
        status="draft",
        created_at=_now(),
        created_by="user",
        source_kind="user_provided",
        content_hash=digest,
        analysis_schema_version=ANALYSIS_SCHEMA_VERSION,
        analysis_status="not_analyzed",
        source_filename=source_filename,
        client_request_id=client_request_id,
    )
    db.add(row)
    db.flush()

    # 同一事务内写入 Project 层快照：直接插入新行，避免复用覆盖式端点
    # （该端点会 commit、会受解析锁稿限制，且无法保证与系列版本同事务）。
    project_version = ScriptVersion(
        id=ids.script_version_id(),
        project_id=project.id,
        version=_next_project_version(db, project.id),
        content_snapshot=text,
        content_hash=digest,
        created_at=_now(),
    )
    db.add(project_version)
    db.flush()

    # 落映射前再校验一次：两边 hash 必须一致，否则拒绝映射（宁可失败也不脏映射）
    if project_version.content_hash != row.content_hash:
        db.rollback()
        raise errors.series_script_hash_mismatch()

    row.project_script_version_id = project_version.id
    project.current_script_version_id = project_version.id

    _mark_previous_analysis_stale(db, episode.id, row.id)

    episode.script_current_version_id = row.id
    episode.latest_received_script_version_id = row.id
    episode.script_status = "draft"
    episode.narrative_status = "received"
    if title and title.strip():
        episode.title = title.strip()[:200]
    if production_note and production_note.strip() and not episode.synopsis:
        # 制作备注只作为制作约束，不参与改写正文
        episode.synopsis = production_note.strip()[:4000]
    episode.updated_at = _now()

    series.updated_at = _now()
    db.commit()
    db.refresh(row)
    return _submission_payload(db, episode, row, reused=False)


def _submission_payload(
    db: Session, episode: SeriesEpisode, row: SeriesScriptVersion, *, reused: bool
) -> dict[str, Any]:
    project_version = (
        db.get(ScriptVersion, row.project_script_version_id)
        if row.project_script_version_id
        else None
    )
    return {
        "episode_id": episode.id,
        "series_id": episode.series_id,
        "episode_number": episode.episode_number,
        "series_script_version_id": row.id,
        "series_script_version": row.version,
        "project_id": episode.project_id,
        "project_script_version_id": row.project_script_version_id,
        "content_hash": row.content_hash,
        "project_content_hash": project_version.content_hash if project_version else None,
        "source_kind": row.source_kind,
        "analysis_status": row.analysis_status,
        "narrative_status": episode.narrative_status,
        "script_status": episode.script_status,
        "reused": reused,
    }


def assert_mapping_consistent(db: Session, row: SeriesScriptVersion) -> ScriptVersion:
    """解析前置校验：系列版本必须映射到同文同 hash 的 Project 版本。"""
    if not row.project_script_version_id:
        raise errors.series_script_hash_mismatch(
            "该连续集剧本版本尚未映射到项目剧本版本（历史数据或提交失败），请重新提交本集剧本"
        )
    project_version = db.get(ScriptVersion, row.project_script_version_id)
    if project_version is None:
        raise errors.series_script_hash_mismatch("映射的项目剧本版本不存在，请重新提交本集剧本")
    expected = row.content_hash or content_hash(row.content or "")
    if project_version.content_hash != expected:
        raise errors.series_script_hash_mismatch(
            "连续集剧本与项目剧本正文哈希不一致，已阻止解析任务；请重新提交本集剧本"
        )
    if (project_version.content_snapshot or "") != (row.content or ""):
        raise errors.series_script_hash_mismatch(
            "连续集剧本与项目剧本正文内容不一致，已阻止解析任务；请重新提交本集剧本"
        )
    return project_version
