"""剧本确认后的生产项目同步。

D-16：生产项目在剧本确认时创建，并写入剧本正文。
- 已开始解析的项目不覆盖正文，只在 settings 里打上「剧本有新版本」标记。
- 每集仍绑定现有 Project 生产，不复制第二套 Project / Asset / Task 体系。
"""
from __future__ import annotations

import hashlib
from datetime import datetime

from sqlalchemy.orm import Session

from app.models import ParseVersion, Project, ScriptVersion, Series, SeriesEpisode, SeriesScriptVersion, ids
from app.services import review_policy, style_config

from . import style_service


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _project_settings(series: Series) -> dict:
    settings = style_config.default_style_config()
    if series.style_config:
        normalized = style_service.normalize_series_style(series.style_config)
        settings.update(normalized)
    settings["style_config_version"] = style_config.STYLE_CONFIG_VERSION
    settings[review_policy.SETTINGS_KEY] = review_policy.policy_settings(
        review_policy.new_project_policy()
    )
    return settings


def _parsing_started(db: Session, project: Project) -> bool:
    if project.current_parse_version_id:
        return True
    return (
        db.query(ParseVersion)
        .filter(ParseVersion.project_id == project.id, ParseVersion.status == "current")
        .first()
        is not None
    )


def _write_script_version(db: Session, project: Project, content: str) -> ScriptVersion:
    row = (
        db.query(ScriptVersion)
        .filter(ScriptVersion.project_id == project.id)
        .order_by(ScriptVersion.version.desc())
        .first()
    )
    if row is None:
        row = ScriptVersion(
            id=ids.script_version_id(),
            project_id=project.id,
            version=1,
            content_snapshot=content,
            content_hash=_hash(content),
            created_at=_now(),
        )
        db.add(row)
    else:
        row.content_snapshot = content
        row.content_hash = _hash(content)
        row.version += 1
        row.created_at = _now()
    project.current_script_version_id = row.id
    if project.status == "draft":
        project.status = "active"
    return row


def sync_confirmed_script(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    script_version: SeriesScriptVersion,
) -> Project:
    """确认事务内调用：确保生产项目存在并同步剧本正文。"""
    project: Project | None = None
    if episode.project_id:
        candidate = db.get(Project, episode.project_id)
        if candidate is not None and candidate.deleted_at is None:
            project = candidate
    if project is None:
        project = Project(
            id=ids.project_id(),
            name=f"{series.name} 第 {episode.episode_number} 集"[:200],
            creation_type="script",
            description=episode.synopsis or series.description,
            aspect_ratio=series.aspect_ratio or "9:16",
            status="draft",
            settings=_project_settings(series),
        )
        db.add(project)
        db.flush()
        episode.project_id = project.id
        episode.project_episode_no = 1
        episode.updated_at = _now()

    content = script_version.content or ""
    if _parsing_started(db, project):
        settings = dict(project.settings or {})
        settings["series_script_update_available"] = {
            "episode_number": episode.episode_number,
            "script_version_id": script_version.id,
            "version": script_version.version,
            "at": _now().isoformat(),
        }
        project.settings = settings
        db.flush()
        return project

    _write_script_version(db, project, content)
    db.flush()
    return project
