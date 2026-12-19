"""系列（连续集）对话工具注册表（独立于 TOOL_REGISTRY，并入 agent_tool_catalog 第四来源表）。

系列续写走 series_handler 独立确定性状态机（挂统一 Task/TaskStage），
本模块只承载工具契约与执行函数；render_series_assets 需人工审批（Q3）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from app.models import AgentConfirmation, Job, Series, SeriesAsset, SeriesEpisode, ids
from app.schemas.series import ContinueIn, EpisodeCreate
from app.services import errors
from app.services.agent_tool_impls import ToolResult
from app.services.series import (
    continue_service,
    entity_asset_service,
    episode_service,
    series_batch_job_service,
    series_service,
)


# ---------------------------------------------------------------- Input models


class ContinueEpisodeInput(BaseModel):
    series_id: str = Field(min_length=1, max_length=32)
    user_instruction: str = Field(default="继续写下一集", min_length=1, max_length=4000)
    direction: str = Field(default="continue", max_length=32)
    target_episode_number: int | None = Field(default=None, ge=1, le=9999)
    title: str | None = Field(default=None, max_length=200)


class BatchAnalysisSeriesInput(BaseModel):
    series_id: str = Field(min_length=1, max_length=32)
    episode_ids: list[str] | None = None


class RenderSeriesAssetsInput(BaseModel):
    series_id: str | None = Field(default=None, max_length=32)
    series_asset_ids: list[str] | None = None


# ---------------------------------------------------------------- helpers


def _http_error_result(exc: HTTPException) -> ToolResult:
    detail = exc.detail
    if isinstance(detail, dict):
        code = str(detail.get("code") or "invalid_request")
        message = str(detail.get("message") or code)
    else:
        code, message = "invalid_request", str(detail)
    return ToolResult(ok=False, error_code=code, error_message=message)


def _ensure_series_assets_ready(db: Session, series: Series) -> None:
    """与 /series/{id}/analysis/batch 同一门禁：基线资产未出齐时阻断批量分析。"""
    readiness = entity_asset_service.asset_readiness(db, series.id)
    if (
        not readiness["gate_passed"]
        and readiness["baseline_total"] > 0
        and not readiness["ready"]
    ):
        raise errors.series_assets_not_ready(
            "请先在「资产出图」完成全部基线角色/场景/道具出图并存入公共资产库"
            f"（已入库 {readiness['baseline_approved']}/{readiness['baseline_total']}）"
        )


def _select_series_episodes(
    db: Session, series: Series, episode_ids: list[str] | None
) -> list[SeriesEpisode]:
    if not episode_ids:
        return (
            db.query(SeriesEpisode)
            .filter(SeriesEpisode.series_id == series.id)
            .order_by(SeriesEpisode.episode_number.asc())
            .all()
        )
    wanted = list(dict.fromkeys(episode_ids))
    rows = db.query(SeriesEpisode).filter(SeriesEpisode.id.in_(wanted)).all()
    by_id = {ep.id: ep for ep in rows}
    for eid in wanted:
        ep = by_id.get(eid)
        if ep is None or ep.series_id != series.id:
            raise errors.series_episode_not_found()
    return [by_id[eid] for eid in wanted]


def _create_episode_batch_job(
    db: Session, series: Series, episodes: list[SeriesEpisode], job_type: str
) -> dict:
    if not episodes:
        raise errors.invalid_request("没有可处理的章节")
    project = continue_service.ensure_project(db, series, episodes[0])
    now = datetime.now().replace(microsecond=0)
    job = Job(
        id=ids.job_id(),
        project_id=project.id,
        job_type=job_type,
        status="queued",
        params={"series_id": series.id, "episode_ids": [e.id for e in episodes]},
        input_snapshot={"cancel_requested": False},
        result={
            "series_id": series.id,
            "items": [
                {
                    "episode_id": e.id,
                    "episode_number": e.episode_number,
                    "title": e.chapter_title or e.title,
                    "status": "pending",
                }
                for e in episodes
            ],
            "failed": [],
        },
        created_at=now,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return {"job_id": job.id, "status": job.status, "episode_count": len(episodes)}


# ---------------------------------------------------------------- tool functions


def tool_continue_episode(
    db: Session,
    *,
    series_id: str,
    user_instruction: str = "继续写下一集",
    direction: str = "continue",
    target_episode_number: int | None = None,
    title: str | None = None,
) -> ToolResult:
    """创建/定位目标集并启动统一 Task/TaskStage 续写状态机（不审批）。"""
    try:
        payload = ContinueIn(
            user_instruction=(user_instruction or "").strip() or "继续写下一集",
            direction=direction or "continue",
            target_episode_number=target_episode_number,
            title=title,
        )
        series = series_service.get_active_series(db, series_id)
        target = payload.target_episode_number or episode_service.next_episode_number(db, series.id)
        episode = (
            db.query(SeriesEpisode)
            .filter(
                SeriesEpisode.series_id == series.id,
                SeriesEpisode.episode_number == target,
            )
            .first()
        )
        if episode is None:
            episode = episode_service.create_episode(
                db,
                series.id,
                EpisodeCreate(episode_number=target, title=payload.title),
            )
        task_id, job_id = continue_service.create_continue_task(
            db,
            series=series,
            episode=episode,
            user_instruction=payload.user_instruction,
            direction=payload.direction,
            constraints=payload.constraints.model_dump(),
        )
        return ToolResult(
            ok=True,
            data={
                "series_id": series.id,
                "series_name": series.name,
                "episode_id": episode.id,
                "episode_number": episode.episode_number,
                "task_id": task_id,
                "job_id": job_id,
                "status": "context_building",
            },
        )
    except HTTPException as exc:
        return _http_error_result(exc)


def tool_batch_analysis_series(
    db: Session,
    *,
    series_id: str,
    episode_ids: list[str] | None = None,
) -> ToolResult:
    """批量分析系列已确认剧本（只读分析异步 Job，不审批）。"""
    try:
        series = series_service.get_active_series(db, series_id)
        _ensure_series_assets_ready(db, series)
        episodes = _select_series_episodes(db, series, episode_ids)
        data = _create_episode_batch_job(db, series, episodes, "series_batch_analysis")
        return ToolResult(
            ok=True,
            data={
                **data,
                "series_id": series.id,
                "series_name": series.name,
                "episode_ids": [e.id for e in episodes],
            },
        )
    except HTTPException as exc:
        return _http_error_result(exc)


def _resolve_render_context(
    db: Session,
    *,
    series_id: str | None,
    series_asset_ids: list[str] | None,
    confirmation_id: str | None,
) -> tuple[str, list[str] | None]:
    """审批执行路径：只认已批准记录，并从审批 args 取真实入参。"""
    if confirmation_id:
        confirmation = db.get(AgentConfirmation, confirmation_id)
        if confirmation is None or confirmation.tool_name != "render_series_assets":
            raise errors.invalid_request("审批记录不存在或工具不匹配")
        if confirmation.status != "approved":
            raise errors.invalid_request(f"审批尚未通过（当前状态：{confirmation.status}）")
        args = dict(confirmation.args or {})
        series_id = args.get("series_id") or series_id
        if series_asset_ids is None:
            series_asset_ids = args.get("series_asset_ids")
    if not series_id:
        raise errors.invalid_request("缺少 series_id")
    return series_id, series_asset_ids


def tool_render_series_assets(
    db: Session,
    *,
    series_id: str | None = None,
    series_asset_ids: list[str] | None = None,
    confirmation_id: str | None = None,
) -> ToolResult:
    """批量渲染系列公共资产（需人工审批；已出图/在途目标幂等跳过）。"""
    try:
        series_id, series_asset_ids = _resolve_render_context(
            db,
            series_id=series_id,
            series_asset_ids=series_asset_ids,
            confirmation_id=confirmation_id,
        )
        series = series_service.get_active_series(db, series_id)
        requested = list(dict.fromkeys(series_asset_ids or []))
        if not requested:
            # 未显式指定：自动选取所有尚未出图且不在途的文字层实体
            inflight_now = entity_asset_service.inflight_render_targets(db, series.id)
            rows = (
                db.query(SeriesAsset)
                .filter(
                    SeriesAsset.series_id == series.id,
                    SeriesAsset.lifecycle_status == "active",
                )
                .order_by(SeriesAsset.created_at.asc())
                .all()
            )
            requested = [
                r.id
                for r in rows
                if not (r.canonical_asset_id or r.approved_asset_version or r.asset_id)
                and f"asset:{r.id}" not in inflight_now
            ]
            if not requested:
                return ToolResult(
                    ok=True,
                    data={
                        "series_id": series.id,
                        "job_id": None,
                        "status": "skipped",
                        "item_count": 0,
                        "skipped": 0,
                        "queued": False,
                    },
                )
        for aid in requested:
            row = db.get(SeriesAsset, aid)
            if row is None or row.series_id != series.id:
                raise errors.series_asset_not_found()
        inflight = entity_asset_service.inflight_render_targets(db, series.id)
        skipped = 0
        todo_asset_ids: list[str] = []
        for aid in requested:
            row = db.get(SeriesAsset, aid)
            if (
                row is not None
                and (row.canonical_asset_id or row.approved_asset_version or row.asset_id)
            ) or f"asset:{aid}" in inflight:
                skipped += 1
                continue
            todo_asset_ids.append(aid)
        if not todo_asset_ids:
            return ToolResult(
                ok=True,
                data={
                    "series_id": series.id,
                    "job_id": None,
                    "status": "skipped",
                    "item_count": 0,
                    "skipped": skipped,
                    "queued": False,
                },
            )
        anchor_episode = (
            db.query(SeriesEpisode)
            .filter(SeriesEpisode.series_id == series.id)
            .order_by(SeriesEpisode.episode_number.asc())
            .first()
        )
        if anchor_episode is None:
            raise errors.invalid_request("连续集还没有剧集")
        project = continue_service.ensure_project(db, series, anchor_episode)
        items = series_batch_job_service.build_series_items(
            job_type="series_render_entities",
            series_asset_ids=todo_asset_ids,
        )
        job = series_batch_job_service.create_batch_job(
            db,
            series=series,
            project_id=project.id,
            job_type="series_render_entities",
            params={"series_asset_ids": todo_asset_ids},
            items=items,
        )
        return ToolResult(
            ok=True,
            data={
                "series_id": series.id,
                "project_id": project.id,
                "job_id": job.id,
                "status": job.status,
                "item_count": len(items),
                "skipped": skipped,
                "queued": True,
            },
        )
    except HTTPException as exc:
        return _http_error_result(exc)


# ---------------------------------------------------------------- registry


SERIES_TOOL_REGISTRY: dict[str, dict[str, Any]] = {
    "continue_episode": {
        "description": "为系列续写下一集（或指定集）：走统一 Task/TaskStage 续写状态机，无需审批",
        "permission": "generate",
        "risk_level": "medium",
        "side_effect": "creates_episode_and_continue_task",
        "idempotent": False,
        "requires_approval": False,
        "timeout_seconds": 15,
        "max_retries": 0,
        "input_model": ContinueEpisodeInput,
        "params": ["series_id", "user_instruction", "direction", "target_episode_number", "title"],
        "fn": tool_continue_episode,
    },
    "batch_analysis_series": {
        "description": "批量分析系列已确认剧本（逐集三路分析，异步 Job，无需审批）",
        "permission": "write",
        "risk_level": "medium",
        "side_effect": "creates_series_batch_job",
        "idempotent": False,
        "requires_approval": False,
        "timeout_seconds": 15,
        "max_retries": 0,
        "input_model": BatchAnalysisSeriesInput,
        "params": ["series_id", "episode_ids"],
        "fn": tool_batch_analysis_series,
    },
    "render_series_assets": {
        "description": "批量渲染系列公共资产（需人工审批；已出图/在途实体自动跳过）",
        "permission": "generate",
        "risk_level": "high",
        "side_effect": "creates_series_render_job_and_consumes_gpu",
        "idempotent": False,
        "requires_approval": True,
        "timeout_seconds": 15,
        "max_retries": 0,
        "input_model": RenderSeriesAssetsInput,
        "params": ["series_id", "series_asset_ids"],
        "fn": tool_render_series_assets,
    },
}

SERIES_APPROVAL_TOOL_NAMES = ("render_series_assets",)


def execute_series_tool(
    db: Session,
    name: str,
    *,
    approved: bool = False,
    confirmation_id: str | None = None,
    **kwargs: Any,
) -> ToolResult:
    """统一执行入口：校验审批门禁 + 入参模型后调用工具函数。"""
    spec = SERIES_TOOL_REGISTRY.get(name)
    if spec is None:
        return ToolResult(ok=False, error_code="tool_not_found", error_message=f"未知系列工具：{name}")
    if spec.get("requires_approval") and not approved:
        return ToolResult(
            ok=False,
            error_code="approval_required",
            error_message=f"工具 {name} 需要人工审批后才能执行",
        )
    model_cls = spec.get("input_model")
    params: dict[str, Any] = {}
    if model_cls is not None:
        allowed = set(model_cls.model_fields.keys())
        unknown = set(kwargs) - allowed
        if unknown:
            return ToolResult(
                ok=False,
                error_code="tool_invalid_args",
                error_message=f"未知参数：{'、'.join(sorted(unknown))}",
            )
        try:
            params = model_cls(**kwargs).model_dump()
        except ValidationError as exc:
            return ToolResult(ok=False, error_code="tool_invalid_args", error_message=str(exc))
    else:
        params = dict(kwargs)
    if confirmation_id:
        params["confirmation_id"] = confirmation_id
    result = spec["fn"](db, **params)
    if not isinstance(result, ToolResult):
        return ToolResult(ok=True, data=result if isinstance(result, dict) else {"result": result})
    return result
