"""小说前置层批量作业执行器（P3 起；P4/P5 扩展生成、检查、分析、出图、同步）。

纪律：
- 逐集处理，单集失败跳过并记入失败清单，不拖垮整批；
- 取消只设置标志位并在步骤间检查，不重启服务；
- 进度写入父 job 的 result.items（每集一条状态），不伪造进度。
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import Job, JobEvent, Series, SeriesEpisode
from app.services.series import entity_extraction_service, script_generation_service

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _event(db: Session, job: Job, event_type: str, payload: dict | None = None) -> None:
    ev = JobEvent(job_id=job.id, event_type=event_type, payload=payload or {}, created_at=_now())
    db.add(ev)
    db.flush()
    job.event_seq = ev.event_seq


def _cancel_requested(job: Job) -> bool:
    snap = job.input_snapshot or {}
    return bool(snap.get("cancel_requested"))


def _load_running_job(db: Session, job_id: str) -> Job | None:
    job = db.get(Job, job_id)
    if job is None or job.status != "queued":
        return None
    job.status = "running"
    job.started_at = _now()
    job.attempts = (job.attempts or 0) + 1
    _event(db, job, "job.started", {"job_type": job.job_type})
    db.commit()
    return job


def _finish_job(
    db: Session,
    job: Job,
    *,
    ok: bool,
    result: dict,
    error_code: str | None = None,
    error_msg: str | None = None,
) -> None:
    job.status = "succeeded" if ok else "failed"
    job.result = result
    job.error_code = error_code
    job.error_msg = error_msg
    job.finished_at = _now()
    _event(
        db,
        job,
        "job.finished" if ok else "job.failed",
        {
            "status": job.status,
            "error_code": error_code,
            "error_msg": (error_msg or "")[:1000],
            "failed_count": len(result.get("failed") or []),
        },
    )
    db.commit()


def execute_series_extract_entities_job(job_id: str) -> dict:
    """逐章实体提取作业（job_type = series_extract_entities）。"""
    db: Session = SessionLocal()
    try:
        job = _load_running_job(db, job_id)
        if job is None:
            return {"ok": False, "reason": "invalid_status_or_missing"}
        params = dict(job.params or {})
        series = db.get(Series, params.get("series_id") or "")
        if series is None:
            _finish_job(
                db, job, ok=False, result={"items": []},
                error_code="series_not_found", error_msg="连续集不存在",
            )
            return {"ok": False, "reason": "series_not_found"}

        episode_ids = [str(e) for e in (params.get("episode_ids") or [])]
        episodes = (
            db.query(SeriesEpisode)
            .filter(
                SeriesEpisode.series_id == series.id,
                SeriesEpisode.id.in_(episode_ids),
            )
            .order_by(SeriesEpisode.episode_number.asc())
            .all()
            if episode_ids
            else []
        )
        items = [
            {
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "title": ep.chapter_title or ep.title,
                "status": "pending",
            }
            for ep in episodes
        ]
        result: dict = {"series_id": series.id, "items": items, "failed": []}
        job.result = result
        _event(db, job, "series_extract_entities.started", {"total": len(episodes)})
        db.commit()

        succeeded = 0
        cancelled = False
        for item, ep in zip(items, episodes):
            if _cancel_requested(job):
                cancelled = True
                item["status"] = "cancelled"
                continue
            item["status"] = "running"
            job.result = {**result}
            db.commit()
            try:
                extracted = entity_extraction_service.extract_chapter_entities(ep)
                entity_extraction_service.store_episode_extraction(db, ep, extracted)
                item["status"] = "succeeded"
                item["summary"] = extracted.get("summary") or ""
                succeeded += 1
            except Exception as exc:  # noqa: BLE001 - 单章失败跳过，记录失败清单
                db.rollback()
                logger.exception("entity extract failed for episode %s", ep.id)
                item["status"] = "failed"
                item["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
                result["failed"].append(
                    {"episode_id": ep.id, "error": item["error"]}
                )
            job.result = {**result, "items": items}
            _event(
                db, job, "series_extract_entities.progress",
                {"episode_id": ep.id, "status": item["status"]},
            )
            db.commit()

        merge_result = None
        if succeeded:
            try:
                merge_result = entity_extraction_service.merge_series_entities(db, series)
            except Exception as exc:  # noqa: BLE001 - 合并失败不影响已提取章节
                logger.exception("entity merge failed for series %s", series.id)
                db.rollback()
                result["merge_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"

        result["items"] = items
        result["merge"] = merge_result
        result["succeeded"] = succeeded
        result["cancelled"] = cancelled
        ok = succeeded > 0 and not result["failed"] and not cancelled
        _finish_job(
            db,
            job,
            ok=ok,
            result=result,
            error_code=None if ok else ("job_cancelled" if cancelled else "entity_extract_failed"),
            error_msg=None if ok else f"提取完成 {succeeded}/{len(episodes)}，失败 {len(result['failed'])} 集",
        )
        return {"ok": ok, "succeeded": succeeded, "failed": len(result["failed"])}
    except Exception as exc:  # noqa: BLE001
        logger.exception("series extract entities job crashed: %s", job_id)
        try:
            job = db.get(Job, job_id)
            if job is not None and job.status not in ("succeeded", "failed"):
                _finish_job(
                    db, job, ok=False, result=job.result or {},
                    error_code="executor_exception",
                    error_msg=f"{type(exc).__name__}: {str(exc)[:300]}",
                )
        except Exception:  # noqa: BLE001
            db.rollback()
        return {"ok": False, "reason": f"executor_exception:{exc}"}
    finally:
        db.close()


def _execute_episode_script_job(
    job_id: str,
    *,
    mode: str,
    error_code: str,
    skip_confirmed: bool = False,
) -> dict:
    """批量生成/检查剧本作业的公共逐集执行框架。"""
    db: Session = SessionLocal()
    try:
        job = _load_running_job(db, job_id)
        if job is None:
            return {"ok": False, "reason": "invalid_status_or_missing"}
        params = dict(job.params or {})
        series = db.get(Series, params.get("series_id") or "")
        if series is None:
            _finish_job(
                db, job, ok=False, result={"items": []},
                error_code="series_not_found", error_msg="连续集不存在",
            )
            return {"ok": False, "reason": "series_not_found"}
        episode_ids = [str(e) for e in (params.get("episode_ids") or [])]
        episodes = (
            db.query(SeriesEpisode)
            .filter(
                SeriesEpisode.series_id == series.id,
                SeriesEpisode.id.in_(episode_ids),
            )
            .order_by(SeriesEpisode.episode_number.asc())
            .all()
            if episode_ids
            else []
        )
        items = [
            {
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "title": ep.chapter_title or ep.title,
                "status": "pending",
            }
            for ep in episodes
        ]
        result: dict = {"series_id": series.id, "items": items, "failed": []}
        job.result = result
        _event(db, job, f"{job.job_type}.started", {"total": len(episodes), "mode": mode})
        db.commit()

        succeeded = 0
        failed = 0
        skipped = 0
        cancelled = False
        for item, ep in zip(items, episodes):
            if _cancel_requested(job):
                cancelled = True
                item["status"] = "cancelled"
                continue
            if skip_confirmed and ep.generation_status == "confirmed":
                item["status"] = "skipped"
                item["reason"] = "already_confirmed"
                skipped += 1
                continue
            item["status"] = "running"
            job.result = {**result, "items": items}
            db.commit()
            try:
                payload = script_generation_service.generate_episode_script(
                    db, ep.id, mode=mode
                )
                item["status"] = "succeeded"
                item["generation_status"] = payload.get("generation_status")
                item["generation_round"] = payload.get("generation_round")
                report = payload.get("report") or {}
                if report.get("passed") is False:
                    # 代码检查未通过：本集生成任务算完成但结果记 failed，便于只重跑失败集
                    item["status"] = "failed"
                    item["error"] = "代码检查未通过"
                    item["issues"] = report.get("issues") or []
                    result["failed"].append(
                        {"episode_id": ep.id, "error": "代码检查未通过"}
                    )
                    failed += 1
                else:
                    succeeded += 1
            except Exception as exc:  # noqa: BLE001 - 单集失败跳过，不拖垮整批
                db.rollback()
                logger.exception("series script job failed for episode %s", ep.id)
                item["status"] = "failed"
                item["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
                result["failed"].append({"episode_id": ep.id, "error": item["error"]})
                failed += 1
            job.result = {**result, "items": items}
            _event(
                db, job, f"{job.job_type}.progress",
                {"episode_id": ep.id, "status": item["status"]},
            )
            db.commit()

        result["items"] = items
        result["succeeded"] = succeeded
        result["failed_count"] = failed
        result["skipped"] = skipped
        result["cancelled"] = cancelled
        ok = (failed == 0 and not cancelled) and (succeeded > 0 or skipped == len(episodes))
        _finish_job(
            db,
            job,
            ok=ok,
            result=result,
            error_code=None if ok else ("job_cancelled" if cancelled else error_code),
            error_msg=None
            if ok
            else f"完成 {succeeded} 集，失败 {failed} 集，跳过 {skipped} 集",
        )
        return {"ok": ok, "succeeded": succeeded, "failed": failed, "skipped": skipped}
    except Exception as exc:  # noqa: BLE001
        logger.exception("series episode job crashed: %s", job_id)
        try:
            job = db.get(Job, job_id)
            if job is not None and job.status not in ("succeeded", "failed"):
                _finish_job(
                    db, job, ok=False, result=job.result or {},
                    error_code="executor_exception",
                    error_msg=f"{type(exc).__name__}: {str(exc)[:300]}",
                )
        except Exception:  # noqa: BLE001
            db.rollback()
        return {"ok": False, "reason": f"executor_exception:{exc}"}
    finally:
        db.close()


def execute_series_generate_scripts_job(job_id: str) -> dict:
    return _execute_episode_script_job(
        job_id, mode="generate", error_code="script_generation_failed", skip_confirmed=True
    )


def execute_series_check_scripts_job(job_id: str) -> dict:
    return _execute_episode_script_job(
        job_id, mode="check", error_code="script_check_failed"
    )
