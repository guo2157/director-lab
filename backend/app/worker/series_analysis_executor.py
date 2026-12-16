"""系列单集分析作业执行器（job_type = series_narrative_agent / series_knowledge_agent）。

两个执行器共享同一原文与上下文构建，但产物字段与确认状态完全独立：
- `series_narrative_agent`：剧情分析（梗概/事件候选/剧情线/连续性），写
  `series_script_versions.validation_result`，事件一律 `proposed`；开启
  `series_narrative_auto_confirm` 时分析后立即自动确认写入正式剧情，
  关闭时停在待审核。
- `series_knowledge_agent`：世界观与人物档案候选，写
  `series_knowledge_proposals`；开启 `series_knowledge_auto_confirm` 时提取后
  立即自动确认并入 `series_bible_versions`，关闭时停在提案等待人工审核。

纪律：
- 不生成、不改写任何剧本正文。
- 不改 `series.state_version`，不写正式 StoryEvent / ContinuitySnapshot。
- 失败只影响自己：一个子任务失败不抹掉另外两个的成功结果。
"""
import logging
from datetime import datetime

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.integrations.llm import LLMError
from app.models import Job, JobEvent, Series, SeriesEpisode, SeriesScriptVersion
from app.services import task_orchestrator
from app.services.series import (
    asset_matching_service,
    context_builder_service,
    episode_analysis_service,
    knowledge_commit_service,
    knowledge_extraction_service,
    state_commit_service,
)

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _write_event(db: Session, job: Job, event_type: str, payload: dict | None = None) -> None:
    ev = JobEvent(job_id=job.id, event_type=event_type, payload=payload or {}, created_at=_now())
    db.add(ev)
    db.flush()
    job.event_seq = ev.event_seq
    # 统一任务编排层桥接：job_event → task_event，阶段状态与任务卡才能闭环
    try:
        task_orchestrator.bridge_job_event(
            db, job_id=job.id, event_type=event_type, payload=payload or {}
        )
    except Exception:  # noqa: BLE001
        pass  # 桥接失败不影响执行链路


def _fail(db: Session, job: Job, code: str, message: str) -> None:
    job.status = "failed"
    job.error_code = code[:48]
    job.error_msg = message[:2000]
    job.finished_at = _now()
    _write_event(db, job, "job.failed", {"error_code": code, "error_msg": message[:1000]})
    db.commit()


def _load(db: Session, job: Job) -> tuple[Series, SeriesEpisode, SeriesScriptVersion] | None:
    params = dict(job.params or {})
    series = db.get(Series, params.get("series_id") or "")
    episode = db.get(SeriesEpisode, params.get("episode_id") or "")
    script_version = db.get(SeriesScriptVersion, params.get("series_script_version_id") or "")
    if series is None or episode is None or script_version is None:
        return None
    if script_version.episode_id != episode.id:
        return None
    return series, episode, script_version


def _build_context(db: Session, series: Series, episode: SeriesEpisode) -> dict:
    """复用确定性上下文构建（Bible + 快照 + 历史事件 + 共享资产）。

    与本集分析相关的上下文缺失时不阻断：分析用户原文本身不依赖前序确认，
    只是跨集比对结论会被标记 provisional。
    """
    try:
        return context_builder_service.build_context(
            db,
            series=series,
            target_episode_number=episode.episode_number,
            user_instruction="",
            constraints=None,
        )
    except Exception:  # noqa: BLE001 - 上下文缺失不应让分析无法进行
        logger.info("series analysis context unavailable for episode %s", episode.id)
        return {}


def _auto_confirm_narrative(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    script_version: SeriesScriptVersion,
) -> bool:
    """分析完成后直接确认剧情：事件入账、剧情线推进、生成连续性快照。

    复用人工确认的 `confirm_script` 链路，只把 created_by 换成 system：歧义已由
    AI 自行判定，不再要求用户逐条审核，因此阻断级问题也一并放行（结果仍保留在
    连续性检查里可回溯）。前序集未确认属于集号顺序约束，无法绕过，会抛错并
    保持待确认状态。
    """
    if script_version.status == "confirmed":
        return False
    validation = dict(script_version.validation_result or {})
    proposal: dict = {"events": validation.get("events") or []}
    state_changes = validation.get("state_changes") or {}
    for key in ("props", "characters", "scenes"):
        if isinstance(state_changes, dict) and state_changes.get(key):
            proposal[key] = state_changes[key]
    state_commit_service.confirm_script(
        db,
        series=series,
        episode=episode,
        script_version=script_version,
        expected_state_version=series.state_version,
        proposal=proposal,
        review_note="系统自动确认：AI 分析结果直接写入正式剧情",
        created_by="system",
        ignore_warnings=True,
    )
    return True


def execute_narrative_job(job_id: str) -> dict:
    db: Session = SessionLocal()
    try:
        job = db.get(Job, job_id)
        if job is None:
            return {"ok": False, "reason": "job_not_found"}
        if job.status != "queued":
            return {"ok": False, "reason": f"invalid_status:{job.status}"}

        job.status = "running"
        job.started_at = _now()
        job.attempts = (job.attempts or 0) + 1
        _write_event(db, job, "series.narrative.started", {"attempt": job.attempts})
        db.commit()

        loaded = _load(db, job)
        if loaded is None:
            _fail(db, job, "series_not_found", "连续集/剧集/剧本版本不存在或归属不一致")
            return {"ok": False, "reason": "series_not_found"}
        series, episode, script_version = loaded

        episode.narrative_status = "analyzing"
        db.commit()

        context = _build_context(db, series, episode)
        try:
            analysis = episode_analysis_service.analyze_user_script(
                db,
                series=series,
                episode=episode,
                script_version=script_version,
                context=context,
            )
            continuity = episode_analysis_service.attach_continuity(
                db,
                series=series,
                episode=episode,
                script_version=script_version,
                analysis=analysis,
            )
            episode_analysis_service.store_analysis(
                db,
                episode=episode,
                script_version=script_version,
                analysis=analysis,
                continuity=continuity,
            )
            db.commit()
        except LLMError as exc:
            db.rollback()
            episode = db.get(SeriesEpisode, episode.id)
            if episode is not None:
                episode.narrative_status = "failed"
                episode.updated_at = _now()
            db.commit()
            _fail(db, job, exc.code, exc.message)
            return {"ok": False, "reason": exc.code}
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            episode = db.get(SeriesEpisode, episode.id)
            if episode is not None:
                episode.narrative_status = "failed"
                episode.updated_at = _now()
            db.commit()
            _fail(db, job, "series_narrative_failed", str(exc)[:1000])
            return {"ok": False, "reason": "series_narrative_failed"}

        # 本集是当前最新版本才推进剧本分析状态，避免旧版本覆盖新版本
        latest = (
            db.query(SeriesScriptVersion)
            .filter(SeriesScriptVersion.episode_id == episode.id)
            .order_by(SeriesScriptVersion.version.desc())
            .first()
        )
        if latest is not None and latest.id == script_version.id:
            # 已确认版本重新分析只刷新结果，不回退确认状态
            if script_version.status != "confirmed":
                script_version.analysis_status = "review"
        else:
            script_version.analysis_status = "stale"

        # 确定性资产匹配（V5）：只生成提案，不建正式身份；失败不影响分析结果
        match_summary: dict = {}
        try:
            match_summary = asset_matching_service.generate_proposals(
                db, series=series, episode=episode, script_version=script_version, commit=False
            )
            db.commit()
        except Exception:  # noqa: BLE001 - 匹配失败不回滚已保存的分析结果
            db.rollback()
            logger.exception("asset matching failed for episode %s", episode.id)
            match_summary = {"error": "asset_matching_failed"}

        # 自动确认剧情：分析结果直接写入正式剧情，不再要求用户审核
        auto_confirmed = False
        if get_settings().series_narrative_auto_confirm:
            try:
                auto_confirmed = _auto_confirm_narrative(
                    db, series=series, episode=episode, script_version=script_version
                )
            except Exception:  # noqa: BLE001 - 自动确认失败保留分析结果与待确认状态
                db.rollback()
                logger.exception("series narrative auto-confirm failed for episode %s", episode.id)

        job.status = "succeeded"
        job.finished_at = _now()
        job.result = {
            "stage": "narrative",
            "episode_id": episode.id,
            "series_script_version_id": script_version.id,
            "content_hash": script_version.content_hash,
            "event_count": len(analysis.get("events") or []),
            "continuity_status": continuity.get("status"),
            "provisional": continuity.get("provisional", False),
            "auto_confirmed": auto_confirmed,
            "asset_proposals": {
                "generated": match_summary.get("generated"),
                "updated": match_summary.get("updated"),
                "asset_library_version": match_summary.get("asset_library_version"),
            },
            "produces_script": False,
        }
        _write_event(
            db,
            job,
            "job.finished",
            {"summary": "本集剧情分析完成并自动写入正式剧情" if auto_confirmed else "本集剧情分析完成"},
        )
        db.commit()
        return {
            "ok": True,
            "continuity_status": continuity.get("status"),
            "auto_confirmed": auto_confirmed,
        }

    except Exception as exc:  # noqa: BLE001
        logger.exception("series narrative job %s 执行异常", job_id)
        db.rollback()
        try:
            job = db.get(Job, job_id)
            if job is not None and job.status not in ("succeeded", "failed", "cancelled"):
                _fail(db, job, "series_internal_error", str(exc)[:1000])
        except Exception:  # noqa: BLE001
            db.rollback()
        return {"ok": False, "reason": "series_internal_error"}
    finally:
        db.close()


def execute_knowledge_job(job_id: str) -> dict:
    db: Session = SessionLocal()
    try:
        job = db.get(Job, job_id)
        if job is None:
            return {"ok": False, "reason": "job_not_found"}
        if job.status != "queued":
            return {"ok": False, "reason": f"invalid_status:{job.status}"}

        job.status = "running"
        job.started_at = _now()
        job.attempts = (job.attempts or 0) + 1
        _write_event(db, job, "series.knowledge.started", {"attempt": job.attempts})
        db.commit()

        loaded = _load(db, job)
        if loaded is None:
            _fail(db, job, "series_not_found", "连续集/剧集/剧本版本不存在或归属不一致")
            return {"ok": False, "reason": "series_not_found"}
        series, episode, script_version = loaded

        episode.knowledge_status = "knowledge_extracting"
        db.commit()

        base = knowledge_commit_service.active_bible(db, series.id)
        current_content = dict((base.content if base else {}) or {})
        try:
            raw = knowledge_extraction_service.extract_candidates(
                db,
                series=series,
                episode=episode,
                script_version=script_version,
                current_bible=current_content,
            )
            proposal = knowledge_commit_service.save_proposal(
                db,
                series=series,
                episode=episode,
                script_version=script_version,
                raw_proposal=raw,
            )
            db.commit()
        except LLMError as exc:
            db.rollback()
            episode = db.get(SeriesEpisode, episode.id)
            if episode is not None:
                episode.knowledge_status = "knowledge_failed"
                episode.updated_at = _now()
            db.commit()
            _fail(db, job, exc.code, exc.message)
            return {"ok": False, "reason": exc.code}
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            episode = db.get(SeriesEpisode, episode.id)
            if episode is not None:
                episode.knowledge_status = "knowledge_failed"
                episode.updated_at = _now()
            db.commit()
            _fail(db, job, "series_knowledge_failed", str(exc)[:1000])
            return {"ok": False, "reason": "series_knowledge_failed"}

        counts = (proposal.proposal_json or {}).get("counts") or {}
        proposal_id = proposal.id
        extraction_provisional = proposal.is_provisional
        auto_confirmed = False
        if get_settings().series_knowledge_auto_confirm:
            try:
                auto_confirmed = bool(
                    knowledge_commit_service.auto_confirm_pending(
                        db, series=series, episode=episode
                    )
                )
            except Exception:  # noqa: BLE001 - 自动确认失败不丢弃已提取的提案
                db.rollback()
                logger.exception("series knowledge auto-confirm failed for episode %s", episode.id)
        # 知识候选可能补充人物身份 → 刷新资产匹配提案（仍只是提案）
        try:
            asset_matching_service.generate_proposals(
                db, series=series, episode=episode, script_version=script_version, commit=False
            )
            db.commit()
        except Exception:  # noqa: BLE001 - 匹配失败不影响知识提案落库
            db.rollback()
            logger.exception("asset matching refresh failed for episode %s", episode.id)
        job.status = "succeeded"
        job.finished_at = _now()
        job.result = {
            "stage": "knowledge",
            "episode_id": episode.id,
            "series_script_version_id": script_version.id,
            "content_hash": script_version.content_hash,
            "proposal_id": proposal_id,
            "is_provisional": extraction_provisional,
            "auto_confirmed": auto_confirmed,
            "counts": counts,
            "base_bible_version_id": proposal.base_bible_version_id,
        }
        _write_event(
            db,
            job,
            "job.finished",
            {
                "summary": "连续集知识已自动合入正式设定"
                if auto_confirmed
                else "连续集知识候选提取完成，等待审核"
            },
        )
        db.commit()
        return {"ok": True, "proposal_id": proposal_id, "auto_confirmed": auto_confirmed}

    except Exception as exc:  # noqa: BLE001
        logger.exception("series knowledge job %s 执行异常", job_id)
        db.rollback()
        try:
            job = db.get(Job, job_id)
            if job is not None and job.status not in ("succeeded", "failed", "cancelled"):
                _fail(db, job, "series_internal_error", str(exc)[:1000])
        except Exception:  # noqa: BLE001
            db.rollback()
        return {"ok": False, "reason": "series_internal_error"}
    finally:
        db.close()
