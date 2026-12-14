"""系列 V3 接口：逐集用户剧本提交、三路分析、系列知识提案。

路径约定（与既有 `/api/series` 风格一致）：
- `GET  /api/series/{series_id}/workspace-summary`  工作台摘要（含 recommended_action）
- `POST /api/series/{series_id}/episodes/{episode_id}/script-versions`  提交用户剧本
- `GET  /api/episodes/{episode_id}/scripts/current`  当前用户版本
- `POST /api/episodes/{episode_id}/analysis`         启动三路子任务
- `GET  /api/episodes/{episode_id}/analysis`         三路结果与就绪度
- `POST /api/episodes/{episode_id}/analysis/retry`   只重试指定子任务
- `GET  /api/series/{series_id}/knowledge`           正式世界观与人物档案
- `GET  /api/episodes/{episode_id}/knowledge-proposals[/{pid}]`
- `POST /api/episodes/{episode_id}/knowledge-proposals/{pid}/confirm|reject`
- `POST /api/episodes/{episode_id}/knowledge-proposals/recheck`

纪律：本文件只做参数校验、归属校验与事务边界，业务规则全部在 service 层。
"""
from typing import Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import Series, SeriesEpisode, SeriesKnowledgeProposal, SeriesScriptVersion
from app.services import errors
from app.services.series import (
    analysis_orchestrator,
    asset_mapping_service,
    bible_service,
    episode_analysis_service,
    knowledge_commit_service,
    knowledge_schema,
    script_submission_service,
    series_service,
    workspace_summary_service,
)

router = APIRouter(prefix="/api", tags=["series-v3"])


# ---------------------------------------------------------------- schemas


class UserScriptSubmitIn(BaseModel):
    """提交本集用户剧本：只有正文必填，其余都是可选。"""

    content: str = Field(min_length=1)
    title: str | None = Field(default=None, max_length=200)
    production_note: str | None = Field(default=None, max_length=4000)
    client_request_id: str | None = Field(default=None, max_length=64)
    source_filename: str | None = Field(default=None, max_length=255)


class AnalysisStartIn(BaseModel):
    series_script_version_id: str | None = Field(default=None, max_length=32)
    force: bool = False


class AnalysisRetryIn(BaseModel):
    stage: str = Field(min_length=1, max_length=32)
    series_script_version_id: str | None = Field(default=None, max_length=32)


class KnowledgeConfirmIn(BaseModel):
    expected_bible_version_id: str | None = Field(default=None, max_length=32)
    accepted_worldbuilding: list[str] | None = None
    accepted_characters: list[str] | None = None
    edits: dict | None = None
    decision_note: str | None = Field(default=None, max_length=1000)


class KnowledgeRejectIn(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


# ---------------------------------------------------------------- helpers


def _episode(db: Session, episode_id: str) -> SeriesEpisode:
    ep = db.get(SeriesEpisode, episode_id)
    if ep is None:
        raise errors.series_episode_not_found()
    return ep


def _series_of_episode(db: Session, episode: SeriesEpisode) -> Series:
    return series_service.get_series(db, episode.series_id)


def _script_of_episode(
    db: Session, episode: SeriesEpisode, script_version_id: str | None
) -> SeriesScriptVersion:
    """未指定版本时取当前用户提交版本（不猜历史 AI 版本）。"""
    if script_version_id:
        row = db.get(SeriesScriptVersion, script_version_id)
        if row is None or row.episode_id != episode.id:
            raise errors.series_script_not_found()
        return row
    row = script_submission_service.current_user_script(db, episode)
    if row is None:
        raise errors.series_script_not_found()
    return row


# ---------------------------------------------------------------- workspace


@router.get("/series/{series_id}/workspace-summary")
def get_workspace_summary(series_id: str, db: Session = Depends(get_db)) -> dict:
    series = series_service.get_series(db, series_id)
    return workspace_summary_service.workspace_summary(db, series)


# ---------------------------------------------------------------- script submit


@router.post(
    "/series/{series_id}/episodes/{episode_id}/script-versions",
    status_code=status.HTTP_201_CREATED,
)
def submit_user_script(
    series_id: str,
    episode_id: str,
    payload: UserScriptSubmitIn,
    db: Session = Depends(get_db),
) -> dict:
    """保存用户提供的本集剧本原文（不触发任何 AI 生成/改写）。"""
    series = series_service.get_series(db, series_id)
    ep = _episode(db, episode_id)
    if ep.series_id != series_id:
        raise errors.series_episode_not_found()
    return script_submission_service.submit_user_script(
        db,
        series=series,
        episode=ep,
        content=payload.content,
        title=payload.title,
        production_note=payload.production_note,
        client_request_id=payload.client_request_id,
        source_filename=payload.source_filename,
    )


@router.get("/episodes/{episode_id}/scripts/current")
def get_current_script(episode_id: str, db: Session = Depends(get_db)) -> dict:
    ep = _episode(db, episode_id)
    row = script_submission_service.current_user_script(db, ep)
    if row is None:
        return {
            "exists": False,
            "episode_id": ep.id,
            "episode_number": ep.episode_number,
            "narrative_status": ep.narrative_status,
            "knowledge_status": ep.knowledge_status,
        }
    project_version = None
    if row.project_script_version_id:
        from app.models import ScriptVersion

        project_version = db.get(ScriptVersion, row.project_script_version_id)
    return {
        "exists": True,
        "episode_id": ep.id,
        "episode_number": ep.episode_number,
        "series_script_version_id": row.id,
        "version": row.version,
        "content": row.content,
        "content_hash": row.content_hash,
        "source_kind": row.source_kind,
        "analysis_status": row.analysis_status,
        "status": row.status,
        "created_at": row.created_at,
        "project_id": ep.project_id,
        "project_script_version_id": row.project_script_version_id,
        "project_content_hash": project_version.content_hash if project_version else None,
        "hash_consistent": bool(
            project_version and project_version.content_hash == row.content_hash
        ),
        "narrative_status": ep.narrative_status,
        "knowledge_status": ep.knowledge_status,
    }


# ---------------------------------------------------------------- analysis


@router.post("/episodes/{episode_id}/analysis", status_code=status.HTTP_202_ACCEPTED)
def start_analysis(
    episode_id: str,
    payload: AnalysisStartIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """启动本集三路分析（制作解析 / 剧情分析 / 系列知识提取）。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    body = payload or AnalysisStartIn()
    script = _script_of_episode(db, ep, body.series_script_version_id)
    return analysis_orchestrator.start_analysis(
        db, series=series, episode=ep, script_version=script, force=body.force
    )


@router.post("/episodes/{episode_id}/analysis/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_analysis(
    episode_id: str,
    payload: AnalysisRetryIn,
    db: Session = Depends(get_db),
) -> dict:
    """只重试失败/过期的单个子任务，不重跑其他成功的子任务。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    script = _script_of_episode(db, ep, payload.series_script_version_id)
    return analysis_orchestrator.retry_stage(
        db, series=series, episode=ep, script_version=script, stage=payload.stage
    )


@router.get("/episodes/{episode_id}/analysis")
def get_analysis(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """三路分析结果 + 各自就绪度与阻断原因（互不冒充）。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    view = workspace_summary_service.episode_view(db, ep)
    latest = episode_analysis_service.latest_analysis(db, episode_id)
    proposals = knowledge_commit_service.list_proposals(db, episode_id)

    narrative_blockers: list[str] = []
    if not latest:
        narrative_blockers.append("本集还没有可用的剧情分析结果")
    if view["narrative_status"] == "failed":
        narrative_blockers.append("剧情分析失败，可单独重试")

    knowledge_blockers: list[str] = []
    if not proposals:
        knowledge_blockers.append("本集还没有世界观/人物候选提案")
    if view["knowledge_status"] == "knowledge_failed":
        knowledge_blockers.append("知识提取失败，可单独重试")
    order_blockers = knowledge_commit_service.knowledge_order_blockers(db, series, ep)
    if order_blockers:
        knowledge_blockers.extend(b["message"] for b in order_blockers)

    parse_blockers: list[str] = []
    if view["project_parse_status"] in ("not_started", "analyzing"):
        parse_blockers.append("制作解析尚未完成")
    if not ep.project_id:
        parse_blockers.append("该集尚未建立生产项目（先提交剧本）")

    return {
        "episode": view,
        "series_state_version": series.state_version,
        "analysis": latest,
        "knowledge_proposals": [
            knowledge_commit_service.proposal_payload(p) for p in proposals
        ],
        "readiness": {
            "project_parse": {
                "status": view["project_parse_status"],
                "ready": view["project_parse_status"] == "review"
                and not parse_blockers,
                "blockers": parse_blockers,
            },
            "narrative": {
                "status": view["narrative_status"],
                "ready": bool(latest) and view["narrative_status"] in ("analysis_review", "received"),
                "confirmed": view["narrative_confirmed"],
                "blockers": narrative_blockers,
            },
            "knowledge": {
                "status": view["knowledge_status"],
                "ready": bool(proposals)
                and any(p.status in ("proposed", "conflict") for p in proposals),
                "confirmed": view["knowledge_confirmed"],
                "blockers": knowledge_blockers,
                "is_provisional": any(p.is_provisional for p in proposals),
            },
        },
    }


# ---------------------------------------------------------------- knowledge


@router.get("/series/{series_id}/knowledge")
def get_series_knowledge(series_id: str, db: Session = Depends(get_db)) -> dict:
    """正式世界观分组 + 主要人物档案 + 版本历史摘要 + 待审核提案数。"""
    series = series_service.get_series(db, series_id)
    active = knowledge_commit_service.active_bible(db, series_id)
    content = dict((active.content if active else {}) or {})
    summary = workspace_summary_service._knowledge_summary(db, series_id)
    versions = bible_service.list_bible_versions(db, series_id)
    pending = (
        db.query(SeriesKnowledgeProposal)
        .filter(
            SeriesKnowledgeProposal.series_id == series_id,
            SeriesKnowledgeProposal.status.in_(("proposed", "conflict")),
        )
        .order_by(SeriesKnowledgeProposal.created_at.desc())
        .limit(50)
        .all()
    )
    return {
        "series_id": series.id,
        "series_name": series.name,
        "bible_version_id": active.id if active else None,
        "bible_version": active.version if active else 0,
        "schema_version": active.schema_version if active else None,
        "based_on_version_id": active.based_on_version_id if active else None,
        "change_summary": active.change_summary if active else None,
        "worldbuilding": content.get("worldbuilding") or {},
        "character_profiles": content.get("character_profiles") or [],
        "summary": summary,
        "versions": [
            {
                "id": v.id,
                "version": v.version,
                "is_active": v.is_active,
                "change_summary": v.change_summary,
                "created_at": v.created_at,
                "created_by": v.created_by,
                "schema_version": v.schema_version,
                "source_proposal_id": v.source_proposal_id,
            }
            for v in versions[:20]
        ],
        "pending_proposals": [
            {
                "proposal_id": p.id,
                "episode_id": p.episode_id,
                "status": p.status,
                "is_provisional": p.is_provisional,
                "summary": p.summary,
                "counts": (p.proposal_json or {}).get("counts"),
                "created_at": p.created_at,
            }
            for p in pending
        ],
        "dimensions": list(knowledge_schema.WORLDBUILDING_DIMENSIONS),
    }


@router.get("/episodes/{episode_id}/knowledge-proposals")
def list_knowledge_proposals(episode_id: str, db: Session = Depends(get_db)) -> dict:
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    rows = knowledge_commit_service.list_proposals(db, episode_id)
    return {
        "episode_id": ep.id,
        "series_id": ep.series_id,
        "knowledge_status": ep.knowledge_status,
        "proposals": [knowledge_commit_service.proposal_payload(r) for r in rows],
        "order_blockers": knowledge_commit_service.knowledge_order_blockers(db, series, ep),
    }


@router.get("/episodes/{episode_id}/knowledge-proposals/{proposal_id}")
def get_knowledge_proposal(
    episode_id: str, proposal_id: str, db: Session = Depends(get_db)
) -> dict:
    _episode(db, episode_id)
    row = knowledge_commit_service.get_proposal(db, episode_id, proposal_id)
    return knowledge_commit_service.proposal_payload(row)


@router.post("/episodes/{episode_id}/knowledge-proposals/{proposal_id}/confirm")
def confirm_knowledge_proposal(
    episode_id: str,
    proposal_id: str,
    payload: KnowledgeConfirmIn,
    db: Session = Depends(get_db),
) -> dict:
    """确认提案 → 创建新的正式 SeriesBibleVersion（乐观锁 + 顺序守卫 + 幂等）。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    proposal = knowledge_commit_service.get_proposal(db, episode_id, proposal_id)
    return knowledge_commit_service.confirm_proposal(
        db,
        series=series,
        episode=ep,
        proposal=proposal,
        expected_bible_version_id=payload.expected_bible_version_id,
        accepted_worldbuilding=payload.accepted_worldbuilding,
        accepted_characters=payload.accepted_characters,
        edits=payload.edits,
        decision_note=payload.decision_note,
    )


@router.post("/episodes/{episode_id}/knowledge-proposals/{proposal_id}/reject")
def reject_knowledge_proposal(
    episode_id: str,
    proposal_id: str,
    payload: KnowledgeRejectIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    ep = _episode(db, episode_id)
    proposal = knowledge_commit_service.get_proposal(db, episode_id, proposal_id)
    row = knowledge_commit_service.reject_proposal(
        db, episode=ep, proposal=proposal, reason=(payload.reason if payload else None)
    )
    return knowledge_commit_service.proposal_payload(row)


@router.post("/episodes/{episode_id}/knowledge-proposals/recheck")
def recheck_knowledge_proposals(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """前序 Bible 更新后重算 Diff：只重跑知识合并，不重复制作解析。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    active = knowledge_commit_service.active_bible(db, series.id)
    rows = knowledge_commit_service.list_proposals(db, episode_id)
    stale = [r for r in rows if r.base_bible_version_id != (active.id if active else None)]
    for row in stale:
        if row.status in ("proposed", "conflict"):
            row.status = "conflict"
    if stale:
        ep.knowledge_status = "knowledge_stale"
        db.commit()
    return {
        "episode_id": ep.id,
        "current_bible_version_id": active.id if active else None,
        "rechecked": len(stale),
        "knowledge_status": ep.knowledge_status,
        "order_blockers": knowledge_commit_service.knowledge_order_blockers(db, series, ep),
        "note": "仅重算知识提案的基准版本差异，未重跑制作解析",
    }


@router.post("/episodes/{episode_id}/continuity/recheck")
def recheck_continuity(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """前序剧情确认后重检本集连续性。

    计划 §13 Phase 5-4：只重检受影响的连续性结果，不重复 Project 制作解析、
    不重建资产、不重做分镜。前序集仍未确认时保持 `provisional`，不假装一致。
    """
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    script_version = (
        db.get(SeriesScriptVersion, ep.confirmed_script_version_id)
        if ep.confirmed_script_version_id
        else None
    )
    if script_version is None:
        script_version = (
            db.query(SeriesScriptVersion)
            .filter(SeriesScriptVersion.episode_id == ep.id)
            .order_by(SeriesScriptVersion.version.desc())
            .first()
        )
    if script_version is None:
        raise errors.series_script_empty()

    validation = dict(script_version.validation_result or {})
    narrative = validation.get("narrative") or {}
    if not narrative:
        return {
            "episode_id": ep.id,
            "rechecked": False,
            "continuity_status": ep.continuity_status,
            "note": "本集尚无剧情分析结果，无需重检",
        }

    # 复用分析阶段同一套连续性检查，不重新调 LLM
    continuity = episode_analysis_service.attach_continuity(
        db,
        series=series,
        episode=ep,
        script_version=script_version,
        analysis=narrative,
    )
    validation["continuity"] = continuity
    script_version.validation_result = validation
    ep.continuity_status = continuity.get("status") or ep.continuity_status
    if continuity.get("provisional"):
        ep.continuity_status = "provisional"
    db.commit()
    return {
        "episode_id": ep.id,
        "rechecked": True,
        "continuity_status": ep.continuity_status,
        "provisional": bool(continuity.get("provisional")),
        "issue_count": len(continuity.get("issues") or []),
        "blocked_by_episodes": continuity.get("blocked_by_episodes") or [],
        "note": "仅重检连续性，未重跑制作解析、未重建资产与分镜",
    }


# ------------------------------------------------- Phase 6：资产映射与生产衔接


class BindAssetPayload(BaseModel):
    asset_id: str
    usage_type: str | None = None
    is_required: bool = False


@router.post("/episodes/{episode_id}/assets/sync")
def sync_episode_assets(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """把本集 Project 已产出的资产登记为系列共享资产 + 本集使用记录。

    只登记本 Project 自有的 character/scene/prop；同名资产不自动合并。
    """
    return asset_mapping_service.sync_episode_assets(db, episode_id)


@router.get("/episodes/{episode_id}/assets/candidates")
def episode_asset_candidates(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """本集需要的实体名 → 系列已有资产候选（只提示，不绑定）。"""
    return asset_mapping_service.resolve_candidates(db, episode_id)


@router.post("/episodes/{episode_id}/assets/bind")
def bind_episode_asset(
    episode_id: str, payload: BindAssetPayload, db: Session = Depends(get_db)
) -> dict:
    """人工确认把某个系列资产绑定到本集——候选转正式的唯一入口。"""
    return asset_mapping_service.bind_asset(
        db,
        episode_id=episode_id,
        asset_id=payload.asset_id,
        usage_type=payload.usage_type,
        is_required=payload.is_required,
    )


@router.delete("/episodes/{episode_id}/assets/{asset_id}")
def unbind_episode_asset(
    episode_id: str, asset_id: str, db: Session = Depends(get_db)
) -> dict:
    """撤销人工绑定（Project 产出的引用不会被删）。"""
    return asset_mapping_service.unbind_asset(db, episode_id=episode_id, asset_id=asset_id)


@router.get("/series/{series_id}/production-progress")
def series_production_progress(series_id: str, db: Session = Depends(get_db)) -> dict:
    """真实生产进度：每集镜头总数/已出视频数/资产数，只读生产维度。"""
    return asset_mapping_service.production_progress(db, series_id)
