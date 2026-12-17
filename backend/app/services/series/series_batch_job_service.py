"""系列批量作业调度（P5，计划 §6.5）。

复用现有 `Job`：
- 父 job 的 `params` 记录 `episode_ids` / `series_asset_ids`，`result.items` 每项一条子进度
  （pending / running / succeeded / failed / cancelled / skipped）；
- 文本任务用线程池 + 信号量控并发，上限 `min(series.gen_concurrency, llm_job_concurrency)`；
- 429 / 5xx 指数退避重试最多 3 次；
- 单集失败跳过并记录失败清单；只重跑失败 = 新建 job 仅包含失败子项；
- 取消只设置 `input_snapshot.cancel_requested` 标志位，子项在步骤之间检查，不重启服务。
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.core import database as _db
from app.models import Job, JobEvent, Series, ids
from app.services import errors

logger = logging.getLogger(__name__)

MAX_ITEM_ATTEMPTS = 3
RETRY_BASE_DELAY_SECONDS = 0.5
_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
_RETRYABLE_KEYWORDS = ("429", "500", "502", "503", "504", "rate limit", "too many requests", "timeout")
_update_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _event(db: Session, job: Job, event_type: str, payload: dict | None = None) -> None:
    ev = JobEvent(job_id=job.id, event_type=event_type, payload=payload or {}, created_at=_now())
    db.add(ev)
    db.flush()
    job.event_seq = ev.event_seq


def effective_text_concurrency(series: Series, settings: Any) -> int:
    llm_conc = int(getattr(settings, "llm_job_concurrency", 3) or 3)
    llm_conc = max(1, llm_conc)
    raw = getattr(series, "gen_concurrency", None)
    try:
        series_conc = int(raw) if raw else llm_conc
    except (TypeError, ValueError):
        series_conc = llm_conc
    return max(1, min(series_conc, llm_conc))


def is_retryable_error(exc: BaseException) -> bool:
    for attr in ("status", "status_code", "http_status"):
        code = getattr(exc, attr, None)
        if isinstance(code, int) and code in _RETRYABLE_STATUSES:
            return True
    code = str(getattr(exc, "code", "") or "").lower()
    if code in ("llm_rate_limited", "llm_timeout", "llm_unreachable"):
        return True
    message = str(exc).lower()
    return any(k in message for k in _RETRYABLE_KEYWORDS)


def _cancel_requested(job_id: str) -> bool:
    db = _db.SessionLocal()
    try:
        snap = db.query(Job.input_snapshot).filter(Job.id == job_id).scalar()
        return bool((snap or {}).get("cancel_requested"))
    except Exception:  # noqa: BLE001
        return False
    finally:
        db.close()


def _update_item(job_id: str, item_id: str, status: str, **extra: Any) -> None:
    """线程安全地更新父 job 中一条子项状态，并写进度事件。"""
    with _update_lock:
        db = _db.SessionLocal()
        try:
            job = db.get(Job, job_id)
            if job is None:
                return
            result = dict(job.result or {})
            items = [dict(x) for x in (result.get("items") or [])]
            for item in items:
                if str(item.get("item_id")) == str(item_id):
                    item["status"] = status
                    item.update(extra)
                    break
            result["items"] = items
            job.result = result
            _event(
                db, job, f"{job.job_type}.item",
                {"item_id": item_id, "status": status, **{k: extra.get(k) for k in ("error",) if k in extra}},
            )
            db.commit()
        except Exception:  # noqa: BLE001 - 进度更新失败不能拖垮执行
            logger.exception("update batch item failed job=%s item=%s", job_id, item_id)
            db.rollback()
        finally:
            db.close()


def build_series_items(
    *,
    job_type: str,
    episode_ids: list[str] | None = None,
    series_asset_ids: list[str] | None = None,
    variant_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for eid in episode_ids or []:
        items.append(
            {
                "item_id": f"ep:{eid}",
                "kind": "episode",
                "episode_id": eid,
                "status": "pending",
            }
        )
    for aid in series_asset_ids or []:
        items.append(
            {
                "item_id": f"asset:{aid}",
                "kind": "asset",
                "series_asset_id": aid,
                "status": "pending",
            }
        )
    for vid in variant_ids or []:
        items.append(
            {
                "item_id": f"variant:{vid}",
                "kind": "variant",
                "variant_id": vid,
                "status": "pending",
            }
        )
    return items


def create_batch_job(
    db: Session,
    *,
    series: Series,
    project_id: str,
    job_type: str,
    params: dict[str, Any],
    items: list[dict[str, Any]],
) -> Job:
    job = Job(
        id=ids.job_id(),
        project_id=project_id,
        job_type=job_type,
        status="queued",
        params={"series_id": series.id, **params},
        input_snapshot={"cancel_requested": False},
        result={"series_id": series.id, "items": items, "failed": []},
        created_at=_now(),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def job_payload(db: Session, job: Job) -> dict[str, Any]:
    result = dict(job.result or {})
    items = list(result.get("items") or [])
    return {
        "id": job.id,
        "series_id": (job.params or {}).get("series_id"),
        "job_type": job.job_type,
        "status": job.status,
        "error_code": job.error_code,
        "error_msg": job.error_msg,
        "progress": {
            "total": len(items),
            "succeeded": sum(1 for i in items if i.get("status") == "succeeded"),
            "failed": sum(1 for i in items if i.get("status") == "failed"),
            "skipped": sum(1 for i in items if i.get("status") == "skipped"),
            "cancelled": sum(1 for i in items if i.get("status") == "cancelled"),
            "running": sum(1 for i in items if i.get("status") == "running"),
            "pending": sum(1 for i in items if i.get("status") == "pending"),
        },
        "items": items,
        "failed": [
            {"item_id": i.get("item_id"), "episode_id": i.get("episode_id"),
             "series_asset_id": i.get("series_asset_id"), "variant_id": i.get("variant_id"),
             "error": i.get("error")}
            for i in items if i.get("status") == "failed"
        ],
        "result": result,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


def run_batch_job(
    job_id: str,
    *,
    task_fn: Callable[[Session, dict[str, Any]], Any],
    error_code: str,
    concurrency_fn: Callable[[Series, Any], int] | None = None,
    precheck_fn: Callable[[Session, dict[str, Any]], str | None] | None = None,
    post_fn: Callable[[Session, Job, dict[str, Any]], Any] | None = None,
) -> dict:
    """通用的系列批量作业执行循环（线程并发 + 重试 + 取消 + 单集跳过）。"""
    from app.core.config import get_settings

    db: Session = _db.SessionLocal()
    try:
        job = db.get(Job, job_id)
        if job is None or job.status != "queued":
            return {"ok": False, "reason": "invalid_status_or_missing"}
        job.status = "running"
        job.started_at = _now()
        job.attempts = (job.attempts or 0) + 1
        _event(db, job, "job.started", {"job_type": job.job_type})
        db.commit()

        params = dict(job.params or {})
        series = db.get(Series, params.get("series_id") or "")
        if series is None:
            job.status = "failed"
            job.error_code = "series_not_found"
            job.error_msg = "连续集不存在"
            job.finished_at = _now()
            db.commit()
            return {"ok": False, "reason": "series_not_found"}

        result = dict(job.result or {})
        items = [dict(x) for x in (result.get("items") or [])]
        if not items:
            items = build_series_items(
                job_type=job.job_type,
                episode_ids=params.get("episode_ids"),
                series_asset_ids=params.get("series_asset_ids") or params.get("asset_ids"),
                variant_ids=params.get("variant_ids"),
            )
            for item in items:
                if "item_id" not in item:
                    if item.get("episode_id"):
                        item["item_id"] = f"ep:{item['episode_id']}"
                    elif item.get("series_asset_id"):
                        item["item_id"] = f"asset:{item['series_asset_id']}"
                    elif item.get("variant_id"):
                        item["item_id"] = f"variant:{item['variant_id']}"

        # 保证每条子项都有稳定 item_id（旧 API 创建的 items 可能只有 episode_id）
        for item in items:
            if not item.get("item_id"):
                if item.get("episode_id"):
                    item["item_id"] = f"ep:{item['episode_id']}"
                elif item.get("series_asset_id"):
                    item["item_id"] = f"asset:{item['series_asset_id']}"
                elif item.get("variant_id"):
                    item["item_id"] = f"variant:{item['variant_id']}"

        # 预检查：例如未确认的集在批量分析中直接 skipped
        for item in items:
            # 任务中断恢复：上次运行残留的 running 子项回到 pending 重新执行
            if item.get("status") == "running":
                item["status"] = "pending"
            if precheck_fn is not None:
                reason = precheck_fn(db, item)
                if reason:
                    item["status"] = "skipped"
                    item["reason"] = reason
        result["items"] = items
        job.result = result
        db.commit()

        settings = get_settings()
        concurrency = (
            concurrency_fn(series, settings) if concurrency_fn else 1
        )
        concurrency = max(1, int(concurrency or 1))

        def _worker(item: dict[str, Any]) -> None:
            item_id = str(item.get("item_id"))
            if _cancel_requested(job_id):
                _update_item(job_id, item_id, "cancelled")
                return
            _update_item(job_id, item_id, "running")
            last_error: Exception | None = None
            for attempt in range(1, MAX_ITEM_ATTEMPTS + 1):
                if _cancel_requested(job_id):
                    _update_item(job_id, item_id, "cancelled")
                    return
                wdb: Session = _db.SessionLocal()
                try:
                    out = task_fn(wdb, dict(item))
                    if isinstance(out, dict) and out.get("_status") == "failed":
                        wdb.rollback()
                        _update_item(
                            job_id, item_id, "failed",
                            error=out.get("error") or "检查未通过",
                            issues=out.get("issues"),
                        )
                        return
                    if isinstance(out, dict) and out.get("_status") == "skipped":
                        wdb.rollback()
                        _update_item(
                            job_id, item_id, "skipped",
                            reason=out.get("reason") or "skipped",
                        )
                        return
                    _update_item(
                        job_id, item_id, "succeeded",
                        **({"output": out} if isinstance(out, dict) else {}),
                    )
                    return
                except Exception as exc:  # noqa: BLE001
                    wdb.rollback()
                    last_error = exc
                    if attempt < MAX_ITEM_ATTEMPTS and is_retryable_error(exc):
                        delay = RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1))
                        time.sleep(delay)
                        continue
                    break
                finally:
                    wdb.close()
            _update_item(
                job_id, item_id, "failed",
                error=f"{type(last_error).__name__}: {str(last_error)[:300]}"
                if last_error is not None
                else "unknown_error",
            )

        runnable = [i for i in items if i.get("status") == "pending"]
        if runnable:
            with ThreadPoolExecutor(
                max_workers=min(concurrency, len(runnable)),
                thread_name_prefix="series-batch",
            ) as pool:
                futures = [pool.submit(_worker, item) for item in runnable]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception:  # noqa: BLE001
                        logger.exception("batch worker crashed job=%s", job_id)

        db.expire_all()
        job = db.get(Job, job_id)
        result = dict(job.result or {})
        items = [dict(x) for x in (result.get("items") or [])]
        cancelled_flag = bool((job.input_snapshot or {}).get("cancel_requested"))
        if post_fn is not None:
            try:
                post_result = post_fn(db, job, {"series": series, "items": items})
                if post_result is not None:
                    result["post"] = post_result
            except Exception as exc:  # noqa: BLE001
                logger.exception("batch post hook failed job=%s", job_id)
                db.rollback()
                result["post_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"

        failed_items = [i for i in items if i.get("status") == "failed"]
        cancelled_items = [i for i in items if i.get("status") == "cancelled"]
        skipped_items = [i for i in items if i.get("status") == "skipped"]
        succeeded_items = [i for i in items if i.get("status") == "succeeded"]
        result["items"] = items
        result["failed"] = [
            {
                "item_id": i.get("item_id"),
                "episode_id": i.get("episode_id"),
                "series_asset_id": i.get("series_asset_id"),
                "variant_id": i.get("variant_id"),
                "error": i.get("error"),
            }
            for i in failed_items
        ]
        result["succeeded"] = len(succeeded_items)
        result["failed_count"] = len(failed_items)
        result["skipped"] = len(skipped_items)
        result["cancelled"] = len(cancelled_items) if cancelled_flag else bool(cancelled_items)
        job.result = result
        job.finished_at = _now()
        if cancelled_flag or cancelled_items:
            job.status = "cancelled"
            job.error_code = "job_cancelled"
            job.error_msg = f"已取消：完成 {len(succeeded_items)}，取消 {len(cancelled_items)}"
        elif failed_items:
            job.status = "failed"
            job.error_code = error_code
            job.error_msg = f"完成 {len(succeeded_items)} 集，失败 {len(failed_items)} 集"
        else:
            job.status = "succeeded"
            job.error_code = None
            job.error_msg = None
        _event(
            db, job,
            "job.finished" if job.status == "succeeded" else "job.failed",
            {
                "status": job.status,
                "succeeded": len(succeeded_items),
                "failed": len(failed_items),
                "skipped": len(skipped_items),
                "cancelled": len(cancelled_items),
            },
        )
        db.commit()
        return {
            "ok": job.status == "succeeded",
            "status": job.status,
            "succeeded": len(succeeded_items),
            "failed": len(failed_items),
            "skipped": len(skipped_items),
            "cancelled": len(cancelled_items),
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("batch job crashed: %s", job_id)
        try:
            db.rollback()
            job = db.get(Job, job_id)
            if job is not None and job.status not in ("succeeded", "failed", "cancelled"):
                job.status = "failed"
                job.error_code = "executor_exception"
                job.error_msg = f"{type(exc).__name__}: {str(exc)[:300]}"
                job.finished_at = _now()
                _event(db, job, "job.failed", {"error_code": "executor_exception"})
                db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        return {"ok": False, "reason": f"executor_exception:{exc}"}
    finally:
        db.close()


def get_series_job(db: Session, series_id: str, job_id: str) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise errors.job_not_found()
    if str((job.params or {}).get("series_id") or "") != series_id:
        raise errors.job_not_found()
    return job


def cancel_job(db: Session, series_id: str, job_id: str) -> dict:
    job = get_series_job(db, series_id, job_id)
    if job.status not in ("queued", "running"):
        raise errors.invalid_state_transition(f"任务状态 {job.status} 不可取消")
    snap = dict(job.input_snapshot or {})
    snap["cancel_requested"] = True
    job.input_snapshot = snap
    if job.status == "queued":
        job.status = "cancelled"
        job.error_code = "job_cancelled"
        job.error_msg = "任务在排队阶段被取消"
        job.finished_at = _now()
        result = dict(job.result or {})
        items = [dict(x) for x in (result.get("items") or [])]
        for item in items:
            if item.get("status") == "pending":
                item["status"] = "cancelled"
        result["items"] = items
        job.result = result
    _event(db, job, "job.cancel_requested", {"job_id": job.id})
    db.commit()
    db.refresh(job)
    return job_payload(db, job)


def retry_failed_job(db: Session, series_id: str, job_id: str) -> dict:
    job = get_series_job(db, series_id, job_id)
    result = dict(job.result or {})
    items = list(result.get("items") or [])
    failed_episode_ids = [i["episode_id"] for i in items if i.get("status") == "failed" and i.get("episode_id")]
    failed_asset_ids = [
        i["series_asset_id"] for i in items
        if i.get("status") == "failed" and i.get("series_asset_id")
    ]
    failed_variant_ids = [
        i["variant_id"] for i in items
        if i.get("status") == "failed" and i.get("variant_id")
    ]
    if not (failed_episode_ids or failed_asset_ids or failed_variant_ids):
        raise errors.invalid_request("没有失败子项可重跑")
    new_items = build_series_items(
        job_type=job.job_type,
        episode_ids=failed_episode_ids,
        series_asset_ids=failed_asset_ids,
        variant_ids=failed_variant_ids,
    )
    params: dict[str, Any] = {"series_id": series_id}
    if failed_episode_ids:
        params["episode_ids"] = failed_episode_ids
    if failed_asset_ids:
        params["series_asset_ids"] = failed_asset_ids
    if failed_variant_ids:
        params["variant_ids"] = failed_variant_ids
    new_job = Job(
        id=ids.job_id(),
        project_id=job.project_id,
        job_type=job.job_type,
        status="queued",
        params=params,
        input_snapshot={"cancel_requested": False},
        result={"series_id": series_id, "items": new_items, "failed": []},
        created_at=_now(),
    )
    db.add(new_job)
    db.commit()
    db.refresh(new_job)
    payload = job_payload(db, new_job)
    payload["source_job_id"] = job.id
    payload["retried"] = len(new_items)
    return payload
