"""连续集最终成片：聚合查询、整部打包下载与批量合成导出预检。

口径：
- 每集最终视频取该集最新一条 `status=done` 的导出记录；
- 集匹配按 `SeriesEpisode.project_id + project_episode_no` 对应 `Composition.episode`，
  匹配不到回退该 Project 最新一条已完成导出（兼容历史多集项目 / episode 为空的整部合成）；
- 最新导出失败或在途时仍回退上一条已完成导出，仅作为状态角标提示；
- 未出片的集展示占位并给出原因，不参与批量合成导出。
"""
from __future__ import annotations

import io
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Asset, Composition, Export, Job, Project, Scene, Series, SeriesEpisode, Shot
from app.services import errors
from app.services.series import series_batch_job_service

BATCH_JOB_TYPE = "series_batch_compose_export"
# 与 compose.py 保持一致：合成/导出只跑本地 FFmpeg，优先级高于普通生成
_COMPOSE_JOB_PRIORITY = 500


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _media_url(file_name: str | None) -> str | None:
    if not file_name:
        return None
    return f"/api/media/{file_name.lstrip('/')}"


def _export_file_exists(file_name: str | None) -> bool:
    if not file_name:
        return False
    media_dir = Path(get_settings().media_dir)
    try:
        return (media_dir / file_name).is_file()
    except OSError:
        return False


def _export_payload(export: Export, comp: Composition | None) -> dict[str, Any]:
    return {
        "export_id": export.id,
        "composition_id": export.composition_id,
        "file_name": export.file_name,
        "size": export.size,
        "duration": comp.duration if comp is not None else None,
        "created_at": export.created_at.isoformat() if export.created_at else None,
        "download_url": f"/api/exports/{export.id}/download",
        "preview_url": _media_url(export.file_name),
    }


def resolve_episode_final_export(
    db: Session, episode: SeriesEpisode
) -> tuple[Export | None, Composition | None]:
    """取某集最终成片对应的导出记录与合成记录。"""
    if episode is None or not episode.project_id:
        return None, None
    rows = (
        db.query(Export, Composition)
        .join(Composition, Composition.id == Export.composition_id)
        .filter(
            Export.project_id == episode.project_id,
            Export.status == "done",
            Export.file_name.isnot(None),
            Composition.project_id == episode.project_id,
        )
        .order_by(Export.created_at.desc())
        .all()
    )
    rows = [(e, c) for e, c in rows if _export_file_exists(e.file_name)]
    if not rows:
        return None, None
    ep_no = episode.project_episode_no
    if ep_no is not None:
        for export, comp in rows:
            if comp.episode == ep_no:
                return export, comp
    # 回退：兼容历史整部合成（composition.episode 为空）或集号不匹配
    return rows[0]


def _latest_project_compose_export_job(db: Session, project_id: str) -> Job | None:
    return (
        db.query(Job)
        .filter(
            Job.project_id == project_id,
            Job.job_type.in_(("compose", "export")),
        )
        .order_by(Job.created_at.desc())
        .first()
    )


def _inflight_project_job(db: Session, project_id: str) -> Job | None:
    return (
        db.query(Job)
        .filter(
            Job.project_id == project_id,
            Job.job_type.in_(("compose", "export")),
            Job.status.in_(("queued", "running")),
        )
        .order_by(Job.created_at.desc())
        .first()
    )


def _episode_item(db: Session, episode: SeriesEpisode) -> dict[str, Any]:
    title = episode.chapter_title or episode.title
    base: dict[str, Any] = {
        "episode_id": episode.id,
        "episode_number": episode.episode_number,
        "title": title,
        "project_id": episode.project_id,
        "project_episode_no": episode.project_episode_no,
    }
    export, comp = resolve_episode_final_export(db, episode)
    job = (
        _latest_project_compose_export_job(db, episode.project_id)
        if episode.project_id
        else None
    )
    activity: str | None = None
    activity_error: str | None = None
    if job is not None:
        if job.status in ("queued", "running"):
            activity = "composing" if job.job_type == "compose" else "exporting"
        elif job.status == "failed":
            # 旧失败任务早于当前成片时不提示，避免成片页显示过期错误
            if export is None or (
                job.created_at is not None
                and export.created_at is not None
                and job.created_at > export.created_at
            ):
                activity = "failed"
                activity_error = job.error_msg or job.error_code
    if export is not None:
        return {
            **base,
            "status": "ready",
            "badge": activity if activity in ("composing", "exporting", "failed") else None,
            "error": activity_error if activity == "failed" else None,
            "export": _export_payload(export, comp),
        }
    if activity in ("composing", "exporting"):
        return {**base, "status": activity, "badge": None, "error": None, "export": None}
    if activity == "failed":
        return {**base, "status": "failed", "badge": None, "error": activity_error, "export": None}
    return {**base, "status": "missing", "badge": None, "error": None, "export": None}


def _series_episodes(db: Session, series: Series) -> list[SeriesEpisode]:
    return (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )


def series_final_videos(db: Session, series: Series) -> dict[str, Any]:
    """整部剧各集最终成片总览（按集号升序）。"""
    episodes = _series_episodes(db, series)
    items = [_episode_item(db, ep) for ep in episodes]
    return {
        "series_id": series.id,
        "series_name": series.name,
        "aspect_ratio": series.aspect_ratio or "16:9",
        "total": len(items),
        "ready_count": sum(1 for i in items if i["status"] == "ready"),
        "items": items,
    }


def _shots_of_episode(db: Session, project_id: str, episode_no: int | None) -> list[Shot]:
    q = (
        db.query(Shot)
        .join(Scene, Shot.scene_id == Scene.id)
        .filter(Scene.project_id == project_id)
    )
    if episode_no is not None:
        q = q.filter(Shot.episode == episode_no)
    return q.all()


def _shot_has_clip(db: Session, shot_id: str) -> bool:
    row = (
        db.query(Asset.id)
        .join(Job, Job.id == Asset.source_job_id)
        .filter(
            Job.shot_id == shot_id,
            Job.status == "succeeded",
            Asset.asset_type == "clip",
        )
        .first()
    )
    return row is not None


def precheck_episode_for_batch(db: Session, episode: SeriesEpisode | None) -> str | None:
    """批量合成导出预检：None=可处理，否则返回跳过原因码。"""
    if episode is None:
        return "episode_not_found"
    if not episode.project_id:
        return "project_not_created"
    project = db.get(Project, episode.project_id)
    if project is None or project.deleted_at is not None:
        return "project_not_created"
    if project.status == "archived":
        return "project_archived"
    export, _comp = resolve_episode_final_export(db, episode)
    if export is not None:
        return "final_exists"
    if _inflight_project_job(db, project.id) is not None:
        return "in_flight"
    shots = _shots_of_episode(db, project.id, episode.project_episode_no)
    if not shots:
        return "no_shots"
    if any(s.status == "review" for s in shots):
        return "review_required"
    if any(s.status != "done" for s in shots):
        return "shots_not_ready"
    if any(not _shot_has_clip(db, s.id) for s in shots):
        return "output_missing"
    return None


def batch_plan(db: Session, series: Series) -> dict[str, Any]:
    """批量合成导出预检计划：哪些集将处理、哪些集跳过及原因。"""
    items = []
    for ep in _series_episodes(db, series):
        reason = precheck_episode_for_batch(db, ep)
        items.append(
            {
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "title": ep.chapter_title or ep.title,
                "action": "skip" if reason else "process",
                "reason": reason,
            }
        )
    return {
        "series_id": series.id,
        "items": items,
        "process_count": sum(1 for i in items if i["action"] == "process"),
        "skip_count": sum(1 for i in items if i["action"] == "skip"),
    }


def create_batch_compose_job(db: Session, series: Series) -> dict[str, Any]:
    """为所有可处理的集创建批量「合成→导出」任务；已有成片/未就绪的集跳过。"""
    episodes = _series_episodes(db, series)
    process: list[SeriesEpisode] = []
    skipped = 0
    for ep in episodes:
        if precheck_episode_for_batch(db, ep) is None:
            process.append(ep)
        else:
            skipped += 1
    if not process:
        return {
            "job_id": None,
            "status": "skipped",
            "episode_count": 0,
            "item_count": 0,
            "skipped": skipped,
            "queued": False,
        }
    items = [
        {
            "item_id": f"ep:{ep.id}",
            "kind": "episode",
            "episode_id": ep.id,
            "episode_number": ep.episode_number,
            "title": ep.chapter_title or ep.title,
            "project_id": ep.project_id,
            "status": "pending",
        }
        for ep in process
    ]
    job = series_batch_job_service.create_batch_job(
        db,
        series=series,
        project_id=process[0].project_id or "",
        job_type=BATCH_JOB_TYPE,
        params={"episode_ids": [e.id for e in process]},
        items=items,
    )
    return {
        "job_id": job.id,
        "status": job.status,
        "episode_count": len(process),
        "item_count": len(items),
        "skipped": skipped,
        "queued": True,
    }


def _safe_name(text: str | None) -> str:
    raw = (text or "").strip()
    raw = re.sub(r'[\\/:*?"<>|\r\n]+', "_", raw)
    return raw[:80] or "未命名"


def build_final_videos_zip(db: Session, series: Series) -> tuple[io.BytesIO, str]:
    """把已有成片的集打包成 zip（zip 内命名 第01集_标题.mp4）。"""
    media_dir = Path(get_settings().media_dir)
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for ep in _series_episodes(db, series):
            export, _comp = resolve_episode_final_export(db, ep)
            if export is None or not export.file_name:
                continue
            path = media_dir / export.file_name
            if not path.is_file():
                continue
            title = _safe_name(ep.chapter_title or ep.title)
            arcname = f"第{int(ep.episode_number):02d}集_{title}.mp4"
            zf.write(path, arcname=arcname)
            count += 1
    if count == 0:
        raise errors.invalid_request("还没有可下载的最终成片")
    buf.seek(0)
    return buf, f"{_safe_name(series.name)}_最终成片.zip"
