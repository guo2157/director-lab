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
from app.models import Job, JobEvent, Series, SeriesAsset, SeriesEpisode
from app.services.series import (
    entity_asset_service,
    entity_extraction_service,
    script_generation_service,
    script_submission_service,
    series_batch_job_service,
)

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


def _series_of_item(db: Session, item: dict, job: Job) -> Series:
    if item.get("episode_id"):
        ep = db.get(SeriesEpisode, item["episode_id"])
        if ep is not None:
            series = db.get(Series, ep.series_id)
            if series is not None:
                return series
    if item.get("series_asset_id"):
        identity = db.get(SeriesAsset, item["series_asset_id"])
        if identity is not None:
            series = db.get(Series, identity.series_id)
            if series is not None:
                return series
    series_id = (job.params or {}).get("series_id")
    if series_id:
        series = db.get(Series, series_id)
        if series is not None:
            return series
    raise errors.series_not_found()


def execute_series_extract_entities_job(job_id: str) -> dict:
    """逐章实体提取作业（并发受 gen_concurrency 限制；单章失败跳过）。"""
    from app.core.config import get_settings

    def _precheck(db: Session, item: dict) -> str | None:
        ep = db.get(SeriesEpisode, item.get("episode_id") or "")
        if ep is None:
            return "episode_not_found"
        if not (ep.chapter_text or "").strip():
            return "chapter_empty"
        if entity_extraction_service.episode_extraction_is_current(ep):
            return "already_extracted"
        return None

    def _task(db: Session, item: dict) -> dict:
        ep = db.get(SeriesEpisode, item["episode_id"])
        if ep is None:
            raise errors.series_episode_not_found()
        extracted = entity_extraction_service.extract_chapter_entities(ep)
        entity_extraction_service.store_episode_extraction(db, ep, extracted)
        db.commit()
        return {"episode_id": ep.id, "summary": extracted.get("summary") or ""}

    def _post(db: Session, job: Job, ctx: dict) -> dict | None:
        if not any(i.get("status") == "succeeded" for i in ctx["items"]):
            return None
        db.expire_all()
        series = db.get(Series, (job.params or {}).get("series_id") or "")
        if series is None:
            return None
        merge_result = entity_extraction_service.merge_series_entities(db, series)
        # 实体表内容对用户隐藏：合并后自动裁决候选并确认整表（same 合并，其余驳回）
        confirm_result = entity_extraction_service.auto_resolve_and_confirm_entities(
            db, series, force_summary=True
        )
        return {
            **merge_result,
            "confirmed": confirm_result.get("confirmed"),
            "auto_merged": confirm_result.get("auto_merged"),
            "auto_rejected": confirm_result.get("auto_rejected"),
        }

    return series_batch_job_service.run_batch_job(
        job_id,
        task_fn=_task,
        error_code="entity_extract_failed",
        concurrency_fn=lambda series, settings: series_batch_job_service.effective_text_concurrency(
            series, settings or get_settings()
        ),
        precheck_fn=_precheck,
        post_fn=_post,
    )


def _execute_episode_script_job(
    job_id: str,
    *,
    mode: str,
    error_code: str,
    skip_confirmed: bool = False,
) -> dict:
    """批量生成/检查剧本作业：并发受 gen_concurrency 限制，单集失败跳过。"""
    from app.core.config import get_settings

    def _precheck(db: Session, item: dict) -> str | None:
        ep = db.get(SeriesEpisode, item.get("episode_id") or "")
        if ep is None:
            return "episode_not_found"
        if skip_confirmed and not script_generation_service.episode_needs_generation(ep):
            return (
                "already_confirmed"
                if ep.generation_status == "confirmed"
                else "already_generated"
            )
        if mode == "check":
            from app.models import SeriesScriptDraft

            has_draft = (
                db.query(SeriesScriptDraft.id)
                .filter(
                    SeriesScriptDraft.episode_id == ep.id,
                    SeriesScriptDraft.content.isnot(None),
                )
                .first()
            )
            if has_draft is None:
                return "no_script_draft"
        return None

    def _task(db: Session, item: dict) -> dict:
        payload = script_generation_service.generate_episode_script(
            db, item["episode_id"], mode=mode
        )
        report = payload.get("report") or {}
        if payload.get("generation_status") != "passed":
            return {
                "_status": "failed",
                "error": "代码检查未通过",
                "issues": report.get("issues") or [],
            }
        return {
            "episode_id": payload.get("episode_id"),
            "generation_status": payload.get("generation_status"),
            "generation_round": payload.get("generation_round"),
        }

    return series_batch_job_service.run_batch_job(
        job_id,
        task_fn=_task,
        error_code=error_code,
        concurrency_fn=lambda series, settings: series_batch_job_service.effective_text_concurrency(
            series, settings or get_settings()
        ),
        precheck_fn=_precheck,
    )


def execute_series_generate_scripts_job(job_id: str) -> dict:
    return _execute_episode_script_job(
        job_id, mode="generate", error_code="script_generation_failed", skip_confirmed=True
    )


def execute_series_check_scripts_job(job_id: str) -> dict:
    return _execute_episode_script_job(
        job_id, mode="check", error_code="script_check_failed"
    )


def execute_series_batch_analysis_job(job_id: str) -> dict:
    """批量分析：只接受 generation_status=confirmed 的集，其余直接 skipped。"""
    from app.core.config import get_settings
    from app.services.series import analysis_orchestrator

    def _precheck(db: Session, item: dict) -> str | None:
        ep = db.get(SeriesEpisode, item.get("episode_id") or "")
        if ep is None:
            return "episode_not_found"
        if ep.generation_status != "confirmed":
            return "generation_not_confirmed"
        script = script_submission_service.current_user_script(db, ep)
        if script is None:
            return "script_version_missing"
        return None

    def _task(db: Session, item: dict) -> dict:
        ep = db.get(SeriesEpisode, item["episode_id"])
        series = db.get(Series, ep.series_id)
        script = script_submission_service.current_user_script(db, ep)
        if script is None:
            raise errors.series_script_not_found()
        # 用户显式点击「分析」即要求重新解析：同输入也排新任务，
        # 否则会复用旧成功任务而既无运行中状态也无新结果。
        res = analysis_orchestrator.start_analysis(
            db, series=series, episode=ep, script_version=script, force=True
        )
        db.commit()
        return res

    return series_batch_job_service.run_batch_job(
        job_id,
        task_fn=_task,
        error_code="batch_analysis_failed",
        concurrency_fn=lambda series, settings: series_batch_job_service.effective_text_concurrency(
            series, settings or get_settings()
        ),
        precheck_fn=_precheck,
    )


def _wait_entity_render_job(child_job_id: str) -> tuple[str, str | None]:
    """轮询实际出图任务直到终态，让批量出图子项状态反映真实结果。"""
    import time

    from app.core.config import get_settings

    timeout = float(getattr(get_settings(), "comfyui_job_timeout_seconds", 1800.0) or 1800.0)
    timeout = max(timeout + 60.0, 180.0)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        probe = SessionLocal()
        try:
            child = probe.get(Job, child_job_id)
            if child is None:
                return "failed", "出图任务不存在"
            if child.status in ("succeeded", "failed", "cancelled"):
                return child.status, child.error_msg or child.error_code
        finally:
            probe.close()
        time.sleep(2)
    return "timeout", "等待出图完成超时"


def execute_series_render_entities_job(job_id: str) -> dict:
    """按实体出图：进入现有渲染队列（并发 1），等待实际出图完成再汇报子项状态。"""

    def _task(db: Session, item: dict) -> dict:
        if item.get("variant_id") and not item.get("series_asset_id"):
            # 历史造型出图子项：造型图片链路已移除，安全跳过
            return {"_status": "skipped", "reason": "variant_render_removed"}
        job = db.get(Job, job_id)
        series = _series_of_item(db, item, job)
        res = entity_asset_service.enqueue_entity_render(
            db, series, series_asset_id=item.get("series_asset_id")
        )
        if res.get("status") == "skipped":
            return {"_status": "skipped", "reason": res.get("reason") or "skipped"}
        child_job_id = res.get("job_id")
        if not child_job_id:
            return res
        status, error = _wait_entity_render_job(str(child_job_id))
        if status == "succeeded":
            return res
        if status == "cancelled":
            return {"_status": "skipped", "reason": "已取消"}
        return {"_status": "failed", "error": error or "出图失败"}

    return series_batch_job_service.run_batch_job(
        job_id,
        task_fn=_task,
        error_code="series_render_failed",
        concurrency_fn=lambda series, settings: 1,
    )


def execute_series_sync_refs_job(job_id: str) -> dict:
    """批量同步公共库已审核快照到各集（逐集复制快照 + 写 EpisodeAssetRef）。"""

    def _task(db: Session, item: dict) -> dict:
        job = db.get(Job, job_id)
        series = _series_of_item(db, item, job)
        res = entity_asset_service.sync_series_refs(
            db, series, episode_ids=[item["episode_id"]]
        )
        return {
            "updated": len(res.get("updated") or []),
            "skipped": len(res.get("skipped") or []),
        }

    return series_batch_job_service.run_batch_job(
        job_id,
        task_fn=_task,
        error_code="series_sync_refs_failed",
        concurrency_fn=lambda series, settings: 1,
    )


def _utc_naive_now() -> datetime:
    from datetime import timezone

    return datetime.now(timezone.utc).replace(tzinfo=None)


def _compose_export_child_timeout() -> float:
    from app.core.config import get_settings

    raw = float(getattr(get_settings(), "comfyui_job_timeout_seconds", 1800.0) or 1800.0)
    return max(raw + 60.0, 300.0)


def _wait_compose_export_child(
    child_job_id: str, *, parent_job_id: str, timeout: float
) -> tuple[str, str | None, dict | None]:
    """等待合成/导出子任务终态；父任务取消时把排队中的子任务一并取消。"""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if series_batch_job_service._cancel_requested(parent_job_id):
            probe = SessionLocal()
            try:
                child = probe.get(Job, child_job_id)
                if child is not None and child.status == "queued":
                    child.status = "cancelled"
                    child.error_code = "job_cancelled"
                    child.error_msg = "批量任务已取消"
                    child.finished_at = _utc_naive_now()
                    probe.commit()
                    return "cancelled", "已取消", None
            finally:
                probe.close()
        probe = SessionLocal()
        try:
            child = probe.get(Job, child_job_id)
            if child is None:
                return "failed", "子任务不存在", None
            if child.status in ("succeeded", "failed", "cancelled"):
                return (
                    child.status,
                    child.error_msg or child.error_code,
                    dict(child.result or {}) or None,
                )
        finally:
            probe.close()
        time.sleep(1)
    return "timeout", "等待子任务完成超时", None


def _run_episode_compose_export(db: Session, item: dict, parent_job_id: str) -> dict:
    """单集「合成 → 导出」：子任务走现有 compose/export 队列，返回导出结果或跳过/失败。"""
    from app.models import Project, ids

    ep = db.get(SeriesEpisode, item.get("episode_id") or "")
    if ep is None:
        return {"_status": "skipped", "reason": "episode_not_found"}
    project = db.get(Project, ep.project_id) if ep.project_id else None
    if project is None or project.deleted_at is not None:
        return {"_status": "skipped", "reason": "project_not_created"}
    if project.status == "draft":
        project.status = "active"

    item_id = str(item.get("item_id"))
    now = _utc_naive_now()
    compose_job = Job(
        id=ids.job_id(),
        project_id=project.id,
        job_type="compose",
        params={
            "episode": ep.project_episode_no,
            "include_subtitle": True,
            "subtitle_mode": "burn",
            "compose_tolerance": 0.5,
        },
        status="queued",
        created_at=now,
        priority=500,
    )
    db.add(compose_job)
    db.commit()
    series_batch_job_service._update_item(
        parent_job_id, item_id, "running", stage="composing", child_job_id=compose_job.id
    )
    timeout = _compose_export_child_timeout()
    status, error, result = _wait_compose_export_child(
        compose_job.id, parent_job_id=parent_job_id, timeout=timeout
    )
    if status == "cancelled" or series_batch_job_service._cancel_requested(parent_job_id):
        return {"_status": "skipped", "reason": "已取消"}
    if status != "succeeded":
        fallback = "合成超时" if status == "timeout" else "合成失败"
        return {"_status": "failed", "error": error or fallback}
    composition_id = (result or {}).get("composition_id")
    if not composition_id:
        return {"_status": "failed", "error": "合成任务未返回合成版本"}

    export_job = Job(
        id=ids.job_id(),
        project_id=project.id,
        job_type="export",
        params={"composition_id": composition_id, "delivery_profile": "standard"},
        status="queued",
        created_at=_utc_naive_now(),
        priority=500,
    )
    db.add(export_job)
    db.commit()
    series_batch_job_service._update_item(
        parent_job_id, item_id, "running", stage="exporting", child_job_id=export_job.id
    )
    status, error, result = _wait_compose_export_child(
        export_job.id, parent_job_id=parent_job_id, timeout=timeout
    )
    if status == "cancelled" or series_batch_job_service._cancel_requested(parent_job_id):
        return {"_status": "skipped", "reason": "已取消"}
    if status != "succeeded":
        fallback = "导出超时" if status == "timeout" else "导出失败"
        return {"_status": "failed", "error": error or fallback}
    export_id = (result or {}).get("export_id")
    return {"composition_id": composition_id, "export_id": export_id}


def execute_series_batch_compose_export_job(job_id: str) -> dict:
    """批量合成并导出：逐集串行，先合成再导出；未就绪/已有成片的集跳过。"""
    from app.services.series import final_video_service

    def _precheck(db: Session, item: dict) -> str | None:
        ep = db.get(SeriesEpisode, item.get("episode_id") or "")
        if ep is None:
            return "episode_not_found"
        item["episode_number"] = ep.episode_number
        item["title"] = ep.chapter_title or ep.title
        item["project_id"] = ep.project_id
        return final_video_service.precheck_episode_for_batch(db, ep)

    def _task(db: Session, item: dict) -> dict:
        return _run_episode_compose_export(db, item, job_id)

    return series_batch_job_service.run_batch_job(
        job_id,
        task_fn=_task,
        error_code="series_batch_compose_export_failed",
        concurrency_fn=lambda series, settings: 1,
        precheck_fn=_precheck,
    )
