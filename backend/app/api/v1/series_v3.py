"""系列 V3 接口：逐集用户剧本提交、三路分析、系列知识提案。

路径约定（与既有 `/api/series` 风格一致）：
- `GET  /api/series/{series_id}/workspace-summary`  工作台摘要（含 recommended_action）
- `POST /api/series/{series_id}/episodes/{episode_id}/script-versions`  提交用户剧本
- `POST /api/series/{series_id}/scripts/precheck`    保存前输入预算预检（只读）
- `POST /api/series/{series_id}/scripts/split-submit` 超预算剧本拆成多集并保存
- `GET  /api/series/{series_id}/scripts/splits/{split_id}` 拆分溯源（原文 + 对应集）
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
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import stored_path
from app.core.database import get_db
from app.models import (
    Job,
    Series,
    SeriesAsset,
    SeriesAssetProposal,
    SeriesEpisode,
    SeriesImportBatch,
    SeriesKnowledgeProposal,
    SeriesScriptVersion,
    ids,
)
from app.schemas.series import EpisodeOut, SeriesOut
from app.services import errors
from app.services.series import (
    analysis_orchestrator,
    asset_library_service,
    asset_mapping_service,
    asset_matching_service,
    bible_service,
    chapter_import_service,
    continue_service,
    entity_asset_service,
    entity_extraction_service,
    episode_analysis_service,
    final_video_service,
    knowledge_commit_service,
    knowledge_schema,
    library_service,
    script_generation_service,
    script_submission_service,
    series_batch_job_service,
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


class ScriptPrecheckIn(BaseModel):
    """保存前输入预算预检：只读，不落库。"""

    content: str = Field(min_length=1)
    episode_number: int | None = Field(default=None, ge=1)
    # 给已存在的空剧集补剧本时传，拆分起点即该集，不算集号占用冲突
    episode_id: str | None = Field(default=None, max_length=32)
    # 用户手动指定拆分集数时传；为空则按预算给出最少集数的方案
    segment_count: int | None = Field(default=None, ge=2, le=30)


class ScriptSplitSubmitIn(BaseModel):
    """超预算剧本按用户确认自动拆成多集并保存原文。"""

    content: str = Field(min_length=1)
    episode_number: int | None = Field(default=None, ge=1)
    episode_id: str | None = Field(default=None, max_length=32)
    segment_count: int | None = Field(default=None, ge=2, le=30)
    title: str | None = Field(default=None, max_length=200)
    production_note: str | None = Field(default=None, max_length=4000)
    client_request_id: str | None = Field(default=None, max_length=64)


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


# ---------------------------------------------------------------- 小说导入 / 切章 / 手写（P2）


class ChapterEditIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    text: str = Field(min_length=1)
    content_kind: str | None = Field(default=None, max_length=16)
    source_kind: str | None = Field(default=None, max_length=16)


class ChaptersImportIn(BaseModel):
    chapters: list[ChapterEditIn] = Field(min_length=1)
    filename: str | None = Field(default=None, max_length=255)
    encoding: str | None = Field(default=None, max_length=32)
    split_rule: str | None = Field(default=None, max_length=32)
    raw_text: str | None = None


class ManualChapterIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    text: str = Field(min_length=1)
    content_kind: str | None = Field(default=None, max_length=16)


class ChapterPatchIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    text: str | None = None


@router.get("/series/{series_id}/chapters/batches")
def list_import_batches(series_id: str, db: Session = Depends(get_db)) -> dict:
    """导入批次列表（原文存文件，这里只返回元数据）。"""
    series_service.get_series(db, series_id)
    rows = (
        db.query(SeriesImportBatch)
        .filter(SeriesImportBatch.series_id == series_id)
        .order_by(SeriesImportBatch.created_at.desc())
        .limit(50)
        .all()
    )
    return {
        "items": [
            {
                "id": r.id,
                "series_id": r.series_id,
                "filename": r.filename,
                "raw_text_path": r.raw_text_path,
                "encoding": r.encoding,
                "split_rule": r.split_rule,
                "chapter_count": r.chapter_count,
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
    }


@router.post("/series/{series_id}/chapters/preview")
async def preview_chapters(
    series_id: str,
    file: UploadFile | None = File(default=None),
    text: str | None = Form(default=None),
    split_rule: str = Form(default="auto"),
    db: Session = Depends(get_db),
) -> dict:
    """上传小说文件或粘贴文本，返回切章预览（只读，不落库）。"""
    series_service.get_series(db, series_id)
    encoding = None
    filename = None
    cleaning_log: dict = {}
    if file is not None:
        data = await file.read()
        try:
            decoded = chapter_import_service.decode_upload(data, file.filename)
        except Exception:
            raise
        source = decoded["text"]
        encoding = decoded["encoding"]
        filename = file.filename
        cleaning_log = decoded["cleaning_log"]
    elif text is not None:
        source = text
    else:
        raise errors.invalid_request("请上传文件或提供 text")
    result = chapter_import_service.split_chapters(source, split_rule or "auto")
    result["encoding"] = encoding
    result["filename"] = filename
    result["cleaning_log"] = cleaning_log or result.get("cleaning_log") or {}
    return result


@router.post("/series/{series_id}/chapters/import", status_code=status.HTTP_201_CREATED)
def import_chapters(
    series_id: str,
    payload: ChaptersImportIn,
    db: Session = Depends(get_db),
) -> dict:
    """按预览确认后的章节建集（追加到末尾）。"""
    series = series_service.get_active_series(db, series_id)
    result = chapter_import_service.import_chapters(
        db,
        series,
        [c.model_dump() for c in payload.chapters],
        {
            "filename": payload.filename,
            "encoding": payload.encoding,
            "split_rule": payload.split_rule,
            "raw_text": payload.raw_text,
        },
    )
    return {
        "batch_id": result["batch_id"],
        "episodes": [
            EpisodeOut.model_validate(ep).model_dump(mode="json")
            for ep in result["episodes"]
        ],
    }


@router.post("/series/{series_id}/chapters", status_code=status.HTTP_201_CREATED)
def create_manual_chapter(
    series_id: str,
    payload: ManualChapterIn,
    db: Session = Depends(get_db),
) -> dict:
    """手写一集（正文或大纲自动识别），追加到系列末尾。"""
    series = series_service.get_active_series(db, series_id)
    ep = chapter_import_service.create_manual_chapter(
        db,
        series,
        payload.title or "",
        payload.text,
        content_kind=payload.content_kind,
    )
    return EpisodeOut.model_validate(ep).model_dump(mode="json")


@router.patch("/episodes/{episode_id}/chapter")
def patch_episode_chapter(
    episode_id: str,
    payload: ChapterPatchIn,
    db: Session = Depends(get_db),
) -> dict:
    """修改章节标题或原文；返回剧集与受影响（需重新生成）的集 id。"""
    ep = _episode(db, episode_id)
    ep, affected = chapter_import_service.update_chapter(
        db, ep, title=payload.title, text=payload.text
    )
    data = EpisodeOut.model_validate(ep).model_dump(mode="json")
    data["stale_affected"] = affected
    return data


# ---------------------------------------------------------------- 实体表（P3）


class EntityExtractIn(BaseModel):
    episode_ids: list[str] | None = None


class MergeDecisionIn(BaseModel):
    pair: list[str] = Field(min_length=2, max_length=2)
    decision: str = Field(min_length=1, max_length=24)


class MergeDecisionsIn(BaseModel):
    decisions: list[MergeDecisionIn]


class TargetsPatchIn(BaseModel):
    target_episode_seconds: int | None = Field(default=None, ge=15, le=1200)
    target_shots_min: int | None = Field(default=None, ge=1, le=500)
    target_shots_max: int | None = Field(default=None, ge=1, le=500)
    gen_concurrency: int | None = Field(default=None, ge=1, le=10)


@router.post("/series/{series_id}/entities/extract", status_code=status.HTTP_202_ACCEPTED)
def extract_series_entities(
    series_id: str,
    payload: EntityExtractIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """逐章提取实体（异步 job，返回 job_id）。"""
    series = series_service.get_active_series(db, series_id)
    body = payload or EntityExtractIn()
    query = db.query(SeriesEpisode).filter(
        SeriesEpisode.series_id == series.id,
        SeriesEpisode.chapter_text.isnot(None),
        SeriesEpisode.chapter_text != "",
    )
    if body.episode_ids:
        wanted = list(dict.fromkeys(body.episode_ids))
        episodes = db.query(SeriesEpisode).filter(SeriesEpisode.id.in_(wanted)).all()
        for ep in episodes:
            if ep.series_id != series.id:
                raise errors.series_episode_not_found()
        by_id = {ep.id: ep for ep in episodes}
        episodes = [by_id[i] for i in wanted if i in by_id]
        missing = [i for i in wanted if i not in by_id]
        if missing:
            raise errors.series_episode_not_found()
    else:
        episodes = query.order_by(SeriesEpisode.episode_number.asc()).all()
    episodes = [ep for ep in episodes if (ep.chapter_text or "").strip()]
    if not episodes:
        raise errors.invalid_request("没有可提取实体的章节（请先导入或手写章节）")
    return entity_extraction_service.enqueue_entity_extraction(db, series, episodes)


@router.get("/series/{series_id}/entities")
def get_series_entities(
    series_id: str,
    type: str | None = Query(default=None, max_length=16),
    status_filter: str | None = Query(default=None, alias="status", max_length=16),
    db: Session = Depends(get_db),
) -> dict:
    """实体表 + 待确认合并候选。"""
    series_service.get_series(db, series_id)
    return entity_extraction_service.list_series_entities(
        db, series_id, entity_type=type, status=status_filter
    )


@router.post("/series/{series_id}/entities/merge-decisions")
def decide_entity_merges(
    series_id: str,
    payload: list[MergeDecisionIn] | MergeDecisionsIn,
    db: Session = Depends(get_db),
) -> dict:
    """用户确认合并候选：merge/same 合并，different 拒绝。"""
    series = series_service.get_active_series(db, series_id)
    items = payload.decisions if isinstance(payload, MergeDecisionsIn) else payload
    return entity_extraction_service.decide_merges(
        db, series, [i.model_dump() for i in items]
    )


@router.post("/series/{series_id}/entities/merges/{merge_id}/undo")
def undo_entity_merge(
    series_id: str,
    merge_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """撤销一次实体合并（按快照恢复两侧实体）。"""
    series = series_service.get_active_series(db, series_id)
    return entity_extraction_service.undo_merge(db, series, merge_id)


class EntityUpdateIn(BaseModel):
    canonical_name: str | None = Field(default=None, max_length=200)
    aliases: list[str] | None = None
    appearance: str | None = Field(default=None, max_length=2000)
    description: str | None = None


@router.patch("/series/{series_id}/entities/{entity_id}")
def patch_text_entity(
    series_id: str,
    entity_id: str,
    payload: EntityUpdateIn,
    db: Session = Depends(get_db),
) -> dict:
    """编辑文字实体标准名/别名/外形；改标准名或外形才让相关集过期。"""
    series = series_service.get_active_series(db, series_id)
    return entity_extraction_service.update_text_entity(
        db,
        series,
        entity_id,
        canonical_name=payload.canonical_name,
        aliases=payload.aliases,
        appearance=payload.appearance,
        description=payload.description,
    )


@router.post("/series/{series_id}/entities/confirm")
def confirm_entities(
    series_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """确认整表（draft → confirmed）并生成全书梗概。"""
    series = series_service.get_active_series(db, series_id)
    return entity_extraction_service.confirm_series_entities(db, series)


@router.patch("/series/{series_id}/settings/targets")
def patch_series_targets(
    series_id: str,
    payload: TargetsPatchIn,
    db: Session = Depends(get_db),
) -> dict:
    """修改系列级目标值（时长 / 镜头数 / 文本并发）。"""
    series = series_service.get_active_series(db, series_id)
    data = payload.model_dump(exclude_unset=True)
    new_min = data.get("target_shots_min", series.target_shots_min)
    new_max = data.get("target_shots_max", series.target_shots_max)
    if new_min > new_max:
        raise errors.invalid_request("最少镜头数不能大于最多镜头数")
    for key, value in data.items():
        if value is not None:
            setattr(series, key, value)
    series.updated_at = datetime.now().replace(microsecond=0)
    # 同步更新已建项目 settings，避免系列改目标后旧项目仍按 90 秒解析
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id, SeriesEpisode.project_id.isnot(None))
        .all()
    )
    from app.models import Project

    for ep in episodes:
        project = db.get(Project, ep.project_id)
        if project is None:
            continue
        settings_map = dict(project.settings or {})
        settings_map["episode_duration_target"] = int(series.target_episode_seconds or 120)
        settings_map["target_shots_min"] = int(series.target_shots_min or 20)
        settings_map["target_shots_max"] = int(series.target_shots_max or 30)
        project.settings = settings_map
    db.commit()
    db.refresh(series)
    return SeriesOut.model_validate(series).model_dump(mode="json")


# ---------------------------------------------------------------- 剧本生成 / 检查 / 确认（P4）


class ScriptGenerateIn(BaseModel):
    episode_ids: list[str] | None = None


class ScriptCheckIn(BaseModel):
    episode_ids: list[str] | None = None


class ScriptDraftIn(BaseModel):
    content: str = Field(min_length=1)


class ScriptConfirmIn(BaseModel):
    episode_ids: list[str] | None = None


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
    db: Session,
    series: Series,
    episodes: list[SeriesEpisode],
    job_type: str,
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


class AnalysisBatchIn(BaseModel):
    episode_ids: list[str] | None = None


class AssetsRenderIn(BaseModel):
    series_asset_ids: list[str] | None = None


class ApproveIn(BaseModel):
    version: int | None = Field(default=None, ge=1)


class SyncRefsIn(BaseModel):
    episode_ids: list[str] | None = None


def _ensure_series_assets_ready(db: Session, series: Series) -> None:
    """基线资产门通过后永久放行（增量实体不阻塞分析与制作）。"""
    from app.services.series.entity_asset_service import asset_readiness

    readiness = asset_readiness(db, series.id)
    if (
        not readiness["gate_passed"]
        and readiness["baseline_total"] > 0
        and not readiness["ready"]
    ):
        raise errors.series_assets_not_ready(
            "请先在「资产出图」完成全部基线角色/场景/道具出图并存入公共资产库"
            f"（已入库 {readiness['baseline_approved']}/{readiness['baseline_total']}）"
        )


@router.post("/series/{series_id}/analysis/batch", status_code=status.HTTP_202_ACCEPTED)
def batch_analysis(
    series_id: str,
    payload: AnalysisBatchIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """批量分析（异步 job）：只接受已确认剧本的集，其余直接 skipped 并说明原因。"""
    series = series_service.get_active_series(db, series_id)
    _ensure_series_assets_ready(db, series)
    body = payload or AnalysisBatchIn()
    episodes = _select_series_episodes(db, series, body.episode_ids)
    return _create_episode_batch_job(db, series, episodes, "series_batch_analysis")


@router.post("/series/{series_id}/assets/render", status_code=status.HTTP_202_ACCEPTED)
def render_series_assets(
    series_id: str,
    payload: AssetsRenderIn,
    db: Session = Depends(get_db),
) -> dict:
    """按系列实体出图（排队，每个实体只出一次，结果待审核）。"""
    series = series_service.get_active_series(db, series_id)
    asset_ids = list(dict.fromkeys(payload.series_asset_ids or []))
    if not asset_ids:
        raise errors.invalid_request("请选择要出图的实体")
    anchor_episode = None
    for aid in asset_ids:
        row = db.get(SeriesAsset, aid)
        if row is None or row.series_id != series.id:
            raise errors.series_asset_not_found()
    # 幂等：已有图片（候选/审核/旧资产）或已在排队/出图中的目标跳过，不重复生成
    from app.services.series import entity_asset_service as _eas

    inflight = _eas.inflight_render_targets(db, series.id)
    skipped = 0
    todo_asset_ids: list[str] = []
    for aid in asset_ids:
        row = db.get(SeriesAsset, aid)
        if (
            row is not None
            and (row.canonical_asset_id or row.approved_asset_version or row.asset_id)
        ) or f"asset:{aid}" in inflight:
            skipped += 1
            continue
        todo_asset_ids.append(aid)
    if not todo_asset_ids:
        return {
            "job_id": None,
            "status": "skipped",
            "item_count": 0,
            "skipped": skipped,
            "queued": False,
        }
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
    return {
        "job_id": job.id,
        "status": job.status,
        "item_count": len(items),
        "skipped": skipped,
        "queued": True,
    }


@router.get("/series/{series_id}/final-videos")
def get_series_final_videos(series_id: str, db: Session = Depends(get_db)) -> dict:
    """连续集最终成片总览：各集最新已完成导出、在途/失败角标与未生成占位。"""
    series = series_service.get_series(db, series_id)
    return final_video_service.series_final_videos(db, series)


@router.get("/series/{series_id}/final-videos/batch-plan")
def get_series_final_videos_batch_plan(
    series_id: str, db: Session = Depends(get_db)
) -> dict:
    """批量合成并导出预检：返回将处理的集与跳过的集及原因。"""
    series = series_service.get_active_series(db, series_id)
    return final_video_service.batch_plan(db, series)


@router.post(
    "/series/{series_id}/final-videos/batch-compose",
    status_code=status.HTTP_202_ACCEPTED,
)
def batch_compose_series_final_videos(
    series_id: str, db: Session = Depends(get_db)
) -> dict:
    """批量合成并导出：逐集串行执行合成→导出，已有成片/未就绪的集跳过。"""
    series = series_service.get_active_series(db, series_id)
    return final_video_service.create_batch_compose_job(db, series)


@router.get("/series/{series_id}/final-videos/download-all")
def download_series_final_videos(series_id: str, db: Session = Depends(get_db)):
    """把已有成片的集打包为 zip 流式下载。"""
    series = series_service.get_series(db, series_id)
    buf, zip_name = final_video_service.build_final_videos_zip(db, series)
    headers = {
        "Content-Disposition": (
            'attachment; filename="final_videos.zip"; '
            f"filename*=UTF-8''{quote(zip_name)}"
        )
    }
    return StreamingResponse(buf, media_type="application/zip", headers=headers)


@router.post("/series/{series_id}/asset-library/{asset_id}/approve")
def approve_asset_identity(
    series_id: str,
    asset_id: str,
    payload: ApproveIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """审核通过：写 approved_asset_version、更新公共库、给引用集写 EpisodeAssetRef。"""
    series = series_service.get_active_series(db, series_id)
    body = payload or ApproveIn()
    res = entity_asset_service.approve_asset(
        db, series, target_id=asset_id, version=body.version
    )
    identity = res.get("entity")
    return {
        "approved_version": res.get("approved_version"),
        "library_item_id": res.get("library_item_id"),
        "affected_episodes": res.get("affected_episodes") or [],
        "entity": (
            entity_extraction_service.entity_payload(db, identity) if identity is not None else None
        ),
    }


@router.post("/series/{series_id}/episodes/sync-refs", status_code=status.HTTP_202_ACCEPTED)
def sync_episodes_refs(
    series_id: str,
    payload: SyncRefsIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """批量同步公共库新版本快照到各集（异步 job）。"""
    series = series_service.get_active_series(db, series_id)
    body = payload or SyncRefsIn()
    episodes = _select_series_episodes(db, series, body.episode_ids)
    if not body.episode_ids:
        episodes = [e for e in episodes if e.source_kind != "legacy_script"]
    return _create_episode_batch_job(db, series, episodes, "series_sync_refs")


@router.get("/series/{series_id}/jobs/{job_id}")
def get_series_batch_job(
    series_id: str,
    job_id: str,
    db: Session = Depends(get_db),
) -> dict:
    series_service.get_series(db, series_id)
    job = series_batch_job_service.get_series_job(db, series_id, job_id)
    return series_batch_job_service.job_payload(db, job)


@router.post("/series/{series_id}/jobs/{job_id}/retry-failed", status_code=status.HTTP_201_CREATED)
def retry_series_job_failed(
    series_id: str,
    job_id: str,
    db: Session = Depends(get_db),
) -> dict:
    series_service.get_active_series(db, series_id)
    return series_batch_job_service.retry_failed_job(db, series_id, job_id)


@router.post("/series/{series_id}/jobs/{job_id}/cancel")
def cancel_series_job(
    series_id: str,
    job_id: str,
    db: Session = Depends(get_db),
) -> dict:
    series_service.get_active_series(db, series_id)
    return series_batch_job_service.cancel_job(db, series_id, job_id)


@router.post("/series/{series_id}/scripts/generate", status_code=status.HTTP_202_ACCEPTED)
def generate_series_scripts(
    series_id: str,
    payload: ScriptGenerateIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """批量生成剧本（异步 job）：章节改写 → normalize → 代码检查 → 最多 2 轮回灌。"""
    series = series_service.get_active_series(db, series_id)
    body = payload or ScriptGenerateIn()
    episodes = _select_series_episodes(db, series, body.episode_ids)
    if not body.episode_ids:
        episodes = [e for e in episodes if (e.chapter_text or "").strip()]
    episodes = [e for e in episodes if (e.chapter_text or "").strip()]
    pending = [e for e in episodes if script_generation_service.episode_needs_generation(e)]
    skipped = len(episodes) - len(pending)
    if not pending:
        return {
            "job_id": None,
            "status": "skipped",
            "episode_count": 0,
            "skipped": skipped,
        }
    res = _create_episode_batch_job(db, series, pending, "series_generate_scripts")
    res["skipped"] = skipped
    return res


@router.post("/series/{series_id}/scripts/check", status_code=status.HTTP_202_ACCEPTED)
def check_series_scripts(
    series_id: str,
    payload: ScriptCheckIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """批量检查剧本（异步 job，只跑代码检查不调用 LLM）。"""
    series = series_service.get_active_series(db, series_id)
    body = payload or ScriptCheckIn()
    episodes = _select_series_episodes(db, series, body.episode_ids)
    if not body.episode_ids:
        episodes = [e for e in episodes if (e.chapter_text or "").strip()]
    return _create_episode_batch_job(db, series, episodes, "series_check_scripts")


@router.put("/episodes/{episode_id}/script-draft")
def put_episode_script_draft(
    episode_id: str,
    payload: ScriptDraftIn,
    db: Session = Depends(get_db),
) -> dict:
    """保存手改稿并自动只检查（不调用 LLM）。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    if series.status != "active":
        raise errors.series_archived()
    data = script_generation_service.generate_episode_script(
        db, episode_id, mode="check", content=payload.content
    )
    latest = (
        data.get("drafts") or [{}]
    )[-1] if data.get("drafts") else {}
    # 返回最新一条手改稿（按 round/created 排序的 drafts 中筛选 kind=manual）
    manual_drafts = [d for d in data.get("drafts") or [] if d.get("kind") == "manual"]
    if manual_drafts:
        latest = manual_drafts[-1]
    return {
        "episode_id": episode_id,
        "generation_status": data.get("generation_status"),
        "generation_round": data.get("generation_round"),
        "report": data.get("report"),
        "draft": latest,
        "generation": data,
    }


@router.get("/episodes/{episode_id}/generation")
def get_episode_generation(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """剧集生成状态、轮次、各轮稿与检查报告、预算报告。"""
    ep = _episode(db, episode_id)
    return script_generation_service.generation_payload(db, ep)


@router.post("/series/{series_id}/scripts/confirm")
def confirm_series_scripts(
    series_id: str,
    payload: ScriptConfirmIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """批量确认保存已通过的集：逐集返回 updated / skipped。"""
    series = series_service.get_active_series(db, series_id)
    body = payload or ScriptConfirmIn()
    episodes = _select_series_episodes(db, series, body.episode_ids)
    if not body.episode_ids:
        episodes = [e for e in episodes if e.source_kind != "legacy_script"]
    updated: list[dict] = []
    skipped: list[dict] = []
    for ep in episodes:
        try:
            res = script_generation_service.confirm_episode_script(db, ep.id)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
            skipped.append(
                {
                    "episode_id": ep.id,
                    "reason": detail.get("code") or "error",
                    "message": detail.get("message") or "",
                }
            )
            continue
        if res.get("status") == "updated":
            updated.append(res)
        else:
            skipped.append(
                {
                    "episode_id": ep.id,
                    "reason": res.get("reason") or "skipped",
                    "message": "已确认或不符合确认条件",
                }
            )
    return {"series_id": series.id, "updated": updated, "skipped": skipped}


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


@router.post("/series/{series_id}/scripts/precheck")
def precheck_script(
    series_id: str,
    payload: ScriptPrecheckIn,
    db: Session = Depends(get_db),
) -> dict:
    """保存前预检本集正文是否超出模型输入预算，并给出可执行的拆分方案。

    只读：不建剧集、不建版本、不排任务。前端在「保存」前调用，超限时据此弹窗。
    """
    series = series_service.get_series(db, series_id)
    return script_submission_service.precheck_submission(
        db,
        series=series,
        content=payload.content,
        episode_number=payload.episode_number,
        segment_count=payload.segment_count,
        episode_id=payload.episode_id,
    )


@router.post(
    "/series/{series_id}/scripts/split-submit",
    status_code=status.HTTP_201_CREATED,
)
def split_submit_script(
    series_id: str,
    payload: ScriptSplitSubmitIn,
    db: Session = Depends(get_db),
) -> dict:
    """把超预算的一集按用户确认拆成多集（同事务写入，全成或全不成）。"""
    series = series_service.get_series(db, series_id)
    return script_submission_service.split_and_submit(
        db,
        series=series,
        content=payload.content,
        episode_number=payload.episode_number,
        segment_count=payload.segment_count,
        title=payload.title,
        production_note=payload.production_note,
        client_request_id=payload.client_request_id,
        episode_id=payload.episode_id,
    )


@router.get("/series/{series_id}/scripts/splits/{split_id}")
def get_script_split(
    series_id: str,
    split_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """拆分溯源：该批次的整段原文与各集对应关系（只读）。"""
    series = series_service.get_series(db, series_id)
    return script_submission_service.split_detail(db, series, split_id)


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
    _ensure_series_assets_ready(db, series)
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
    view = workspace_summary_service.episode_view(
        db, ep, series_service.project_cover_urls(db, [ep.project_id or ""])
    )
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


# ------------------------------------------------- V5：公共资产库与匹配提案


class AssetProposalConfirmIn(BaseModel):
    """确认一条资产匹配提案（可改判动作/目标/变体）。"""

    expected_asset_library_version: int | None = None
    content_hash: str | None = Field(default=None, max_length=64)
    action: str | None = Field(default=None, max_length=24)
    series_asset_id: str | None = Field(default=None, max_length=32)
    variant_type: str | None = Field(default=None, max_length=16)
    variant_name: str | None = Field(default=None, max_length=120)
    variant_description: str | None = Field(default=None, max_length=400)
    canonical_name: str | None = Field(default=None, max_length=200)
    aliases: list[str] | None = None
    entity_id: str | None = Field(default=None, max_length=32)
    force_new_identity: bool = False


class AssetProposalBatchIn(BaseModel):
    proposal_ids: list[str] | None = None
    expected_asset_library_version: int | None = None
    content_hash: str | None = Field(default=None, max_length=64)


class AssetProposalRejectIn(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


class AssetIdentityUpdateIn(BaseModel):
    canonical_name: str | None = Field(default=None, max_length=200)
    aliases: list[str] | None = None
    description: str | None = Field(default=None, max_length=2000)
    expected_asset_library_version: int | None = None


class AssetVariantIn(BaseModel):
    variant_type: str = Field(min_length=1, max_length=16)
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=400)
    source_episode_id: str | None = Field(default=None, max_length=32)
    is_default: bool = False


class AssetMergeIn(BaseModel):
    source_id: str = Field(min_length=1, max_length=32)
    target_id: str = Field(min_length=1, max_length=32)
    expected_asset_library_version: int | None = None


@router.get("/series/{series_id}/asset-library")
def get_asset_library(
    series_id: str,
    asset_type: str | None = Query(default=None, max_length=16),
    keyword: str | None = Query(default=None, max_length=120),
    lifecycle: str | None = Query(default="active", max_length=16),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict:
    """系列公共资产库：只返回已确认身份，提案不计入资产数量。"""
    series = series_service.get_series(db, series_id)
    rows, total = asset_library_service.list_identities(
        db,
        series_id,
        asset_type=asset_type,
        keyword=keyword,
        lifecycle=lifecycle,
        page=page,
        page_size=page_size,
    )
    stats = asset_library_service.batch_usage_stats(db, series_id, [r.id for r in rows])
    return {
        "series_id": series.id,
        "series_name": series.name,
        "asset_library_version": int(series.asset_library_version or 1),
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            asset_library_service.identity_payload(
                db, series, row, stats=stats.get(row.id)
            )
            for row in rows
        ],
    }


@router.get("/series/{series_id}/asset-library/review-summary")
def get_asset_review_summary(series_id: str, db: Session = Depends(get_db)) -> dict:
    """待审核资产提案数量与分类（只统计待决策提案）。"""
    series = series_service.get_series(db, series_id)
    return asset_matching_service.review_summary(db, series)


@router.get("/series/{series_id}/asset-library/merge-preview")
def preview_asset_merge(
    series_id: str,
    source_id: str = Query(min_length=1, max_length=32),
    target_id: str = Query(min_length=1, max_length=32),
    db: Session = Depends(get_db),
) -> dict:
    """合并影响预览：受影响集数与引用数（执行前必须先看到影响）。"""
    series = series_service.get_series(db, series_id)
    return asset_library_service.merge_preview(
        db, series=series, source_id=source_id, target_id=target_id
    )


@router.post("/series/{series_id}/asset-library/merge")
def merge_assets(
    series_id: str, payload: AssetMergeIn, db: Session = Depends(get_db)
) -> dict:
    """用户显式合并两个系列身份：旧 ID 永久重定向，历史引用不删除。"""
    series = series_service.get_series(db, series_id)
    return asset_library_service.merge_identities(
        db,
        series=series,
        source_id=payload.source_id,
        target_id=payload.target_id,
        expected_asset_library_version=payload.expected_asset_library_version,
    )


@router.get("/series/{series_id}/asset-library/{asset_id}")
def get_asset_identity(
    series_id: str, asset_id: str, db: Session = Depends(get_db)
) -> dict:
    """资产详情：稳定身份 + 视觉变体 + 出场记录 + 关联 Project 资产。"""
    series = series_service.get_series(db, series_id)
    row = asset_library_service.get_identity(db, series_id, asset_id)
    payload = asset_library_service.identity_payload(db, series, row)
    payload["usages"] = asset_library_service.usages(db, series, row.id)
    payload["asset_library_version"] = int(series.asset_library_version or 1)
    return payload


@router.patch("/series/{series_id}/asset-library/{asset_id}")
def update_asset_identity(
    series_id: str,
    asset_id: str,
    payload: AssetIdentityUpdateIn,
    db: Session = Depends(get_db),
) -> dict:
    """编辑系列说明/别名/规范名（不改本集 Project 资产，不追溯替换历史引用）。"""
    series = series_service.get_series(db, series_id)
    row = asset_library_service.update_identity(
        db,
        series=series,
        series_asset_id=asset_id,
        canonical_name=payload.canonical_name,
        aliases=payload.aliases,
        description=payload.description,
        expected_asset_library_version=payload.expected_asset_library_version,
    )
    return asset_library_service.identity_payload(db, series, row)


@router.post("/series/{series_id}/asset-library/{asset_id}/replace")
async def replace_asset_identity_image(
    series_id: str,
    asset_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict:
    """上传替换公共资产的默认图：原地覆盖，并同步到各集对应的本地引用资产。"""
    series = series_service.get_series(db, series_id)
    row = asset_library_service.get_identity(db, series_id, asset_id)
    canonical_id = row.canonical_asset_id or row.asset_id
    if not canonical_id:
        raise errors.invalid_request("该实体尚未生成图片，无法替换")
    from app.api.v1.assets import replace_asset

    await replace_asset(canonical_id, file, db)
    row = asset_library_service.get_identity(db, series_id, asset_id)
    payload = asset_library_service.identity_payload(db, series, row)
    payload["asset_library_version"] = int(series.asset_library_version or 1)
    return payload


@router.get("/series/{series_id}/asset-library/{asset_id}/usages")
def get_asset_usages(
    series_id: str, asset_id: str, db: Session = Depends(get_db)
) -> dict:
    series = series_service.get_series(db, series_id)
    return {
        "series_id": series_id,
        "series_asset_id": asset_id,
        "usages": asset_library_service.usages(db, series, asset_id),
    }


@router.post("/series/{series_id}/asset-library/{asset_id}/archive")
def archive_asset_identity(
    series_id: str,
    asset_id: str,
    payload: AssetIdentityUpdateIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """归档：不再参与新集匹配，历史引用与媒体文件保留。"""
    series = series_service.get_series(db, series_id)
    row = asset_library_service.archive_identity(
        db,
        series=series,
        series_asset_id=asset_id,
        expected_asset_library_version=(
            payload.expected_asset_library_version if payload else None
        ),
    )
    return asset_library_service.identity_payload(db, series, row)


@router.post("/series/{series_id}/asset-library/{asset_id}/variants")
def create_asset_variant(
    series_id: str,
    asset_id: str,
    payload: AssetVariantIn,
    db: Session = Depends(get_db),
) -> dict:
    """登记造型文字记录（服装/年龄/形态/环境/状态），不生成造型图片。"""
    series = series_service.get_series(db, series_id)
    identity = asset_library_service.get_identity(db, series_id, asset_id)
    row = asset_library_service.create_variant(
        db,
        series=series,
        series_asset=identity,
        variant_type=payload.variant_type,
        name=payload.name,
        description=payload.description,
        source_episode_id=payload.source_episode_id,
        is_default=payload.is_default,
        commit=True,
    )
    return asset_library_service.variant_payload(row)


@router.post("/series/{series_id}/asset-library/{asset_id}/variants/{variant_id}/default")
def set_default_asset_variant(
    series_id: str,
    asset_id: str,
    variant_id: str,
    payload: AssetIdentityUpdateIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    series = series_service.get_series(db, series_id)
    row = asset_library_service.set_default_variant(
        db,
        series=series,
        series_asset_id=asset_id,
        variant_id=variant_id,
        expected_asset_library_version=(
            payload.expected_asset_library_version if payload else None
        ),
    )
    return asset_library_service.variant_payload(row)


@router.post("/series/{series_id}/asset-library/{asset_id}/variants/{variant_id}/archive")
def archive_asset_variant(
    series_id: str, asset_id: str, variant_id: str, db: Session = Depends(get_db)
) -> dict:
    series = series_service.get_series(db, series_id)
    row = asset_library_service.archive_variant(
        db, series=series, series_asset_id=asset_id, variant_id=variant_id
    )
    return asset_library_service.variant_payload(row)


# ---- 本集资产匹配提案 ----


@router.get("/series/{series_id}/asset-proposals")
def list_series_asset_proposals(
    series_id: str,
    status: str = Query(default="pending", max_length=16),
    db: Session = Depends(get_db),
) -> dict:
    """系列级待审核提案（跨集汇总，用于资产库「待审核」视图）。"""
    series = series_service.get_series(db, series_id)
    statuses = (
        ("proposed", "stale")
        if status == "pending"
        else tuple(s for s in status.split(",") if s)
    )
    rows = (
        db.query(SeriesAssetProposal)
        .filter(
            SeriesAssetProposal.series_id == series_id,
            SeriesAssetProposal.status.in_(statuses or ("proposed",)),
        )
        .order_by(SeriesAssetProposal.created_at.asc())
        .all()
    )
    episode_numbers = {
        ep.id: ep.episode_number
        for ep in db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series_id)
        .all()
    }
    return {
        "series_id": series.id,
        "asset_library_version": int(series.asset_library_version or 1),
        "total": len(rows),
        "items": [
            {
                **asset_matching_service.proposal_payload(db, row),
                "episode_number": episode_numbers.get(row.episode_id),
                "base_asset_library_version": row.base_asset_library_version,
            }
            for row in rows
        ],
    }


@router.get("/episodes/{episode_id}/asset-proposals")
def list_asset_proposals(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """本集角色/场景/道具候选与系列身份的匹配提案（只建议，不自动合并）。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    rows = asset_matching_service.list_proposals(db, episode_id)
    return {
        "episode_id": ep.id,
        "series_id": ep.series_id,
        "matching": asset_matching_service.episode_matching_state(db, series, ep),
        "proposals": [
            asset_matching_service.proposal_payload(db, r) for r in rows
        ],
    }


@router.post("/episodes/{episode_id}/asset-proposals/generate")
def generate_asset_proposals(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """按当前分析结果生成/刷新资产匹配提案（幂等，不重跑制作解析）。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    script = _script_of_episode(db, ep, None)
    out = asset_matching_service.generate_proposals(
        db, series=series, episode=ep, script_version=script
    )
    out["matching"] = asset_matching_service.episode_matching_state(db, series, ep)
    return out


@router.post("/episodes/{episode_id}/asset-proposals/recheck")
def recheck_asset_proposals(episode_id: str, db: Session = Depends(get_db)) -> dict:
    """资产库版本变化后只重算提案，不重跑解析/分镜。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    return asset_matching_service.recheck_episode(db, series=series, episode=ep)


@router.post("/episodes/{episode_id}/asset-proposals/confirm-batch")
def confirm_asset_proposals_batch(
    episode_id: str,
    payload: AssetProposalBatchIn,
    db: Session = Depends(get_db),
) -> dict:
    """批量确认安全项：只覆盖高置信无歧义的复用/单集临时，返回逐项明细。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    return asset_matching_service.confirm_batch(
        db,
        series=series,
        episode=ep,
        proposal_ids=payload.proposal_ids,
        expected_asset_library_version=payload.expected_asset_library_version,
        content_hash=payload.content_hash,
    )


@router.post("/episodes/{episode_id}/asset-proposals/{proposal_id}/confirm")
def confirm_asset_proposal(
    episode_id: str,
    proposal_id: str,
    payload: AssetProposalConfirmIn,
    db: Session = Depends(get_db),
) -> dict:
    """确认单条提案：按动作创建身份/变体/使用关系（乐观锁 + 幂等）。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    proposal = asset_matching_service.get_proposal(db, episode_id, proposal_id)
    decision = {
        "action": payload.action,
        "series_asset_id": payload.series_asset_id,
        "variant_type": payload.variant_type,
        "variant_name": payload.variant_name,
        "variant_description": payload.variant_description,
        "canonical_name": payload.canonical_name,
        "aliases": payload.aliases,
        "entity_id": payload.entity_id,
        "force_new_identity": payload.force_new_identity,
    }
    out = asset_matching_service.confirm_proposal(
        db,
        series=series,
        episode=ep,
        proposal=proposal,
        expected_asset_library_version=payload.expected_asset_library_version,
        content_hash=payload.content_hash,
        decision={k: v for k, v in decision.items() if v is not None},
    )
    out["matching"] = asset_matching_service.episode_matching_state(db, series, ep)
    return out


@router.post("/episodes/{episode_id}/asset-proposals/{proposal_id}/reject")
def reject_asset_proposal(
    episode_id: str,
    proposal_id: str,
    payload: AssetProposalRejectIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """拒绝候选：保留审计记录，不建立任何关联。"""
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    proposal = asset_matching_service.get_proposal(db, episode_id, proposal_id)
    row = asset_matching_service.reject_proposal(
        db,
        series=series,
        episode=ep,
        proposal=proposal,
        reason=(payload.reason if payload else None),
    )
    return asset_matching_service.proposal_payload(db, row)


@router.delete("/episodes/{episode_id}/asset-usages/{ref_id}")
def remove_episode_asset_usage(
    episode_id: str, ref_id: str, db: Session = Depends(get_db)
) -> dict:
    """解除本集资产使用关系：把公共资产改回单集临时资源时使用。

    只删使用记录，保留 Project 资产与媒体文件；不影响其他集的引用。
    """
    ep = _episode(db, episode_id)
    series = _series_of_episode(db, ep)
    return asset_library_service.remove_episode_usage(
        db, series=series, episode=ep, ref_id=ref_id
    )


# ---------------------------------------------------------------- 系列公共素材库（快照）


class LibraryPromoteIn(BaseModel):
    """把某一集资产收录为公共素材。"""

    asset_id: str = Field(min_length=1, max_length=32)
    name: str | None = Field(default=None, max_length=200)


class LibraryRenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class LibraryVoiceIn(BaseModel):
    """系列公共角色音色：系统预设 / 参考音频克隆 / 提示词生成。"""

    mode: Literal["preset", "clone", "design"] | None = None
    voice_library_id: str | None = Field(default=None, max_length=64)
    voice_name: str | None = Field(default=None, max_length=100)
    language: str | None = Field(default=None, max_length=32)
    design_prompt: str | None = Field(default=None, max_length=500)
    seed: int | None = Field(default=None, ge=0)
    reference_audio_token: str | None = Field(default=None, max_length=64)
    reference_text: str | None = Field(default=None, max_length=500)


class LibraryVoicePreviewIn(BaseModel):
    mode: Literal["clone", "design"]
    text: str | None = Field(default=None, max_length=500)
    language: str | None = Field(default=None, max_length=32)
    design_prompt: str | None = Field(default=None, max_length=500)
    seed: int | None = Field(default=None, ge=0)
    reference_audio_token: str | None = Field(default=None, max_length=64)
    reference_text: str | None = Field(default=None, max_length=500)


class LibraryImportIn(BaseModel):
    episode_id: str = Field(min_length=1, max_length=32)


class LibraryVoiceMatchIn(BaseModel):
    """一键自动匹配公共库角色音色（可选仅匹配指定条目）。"""

    item_ids: list[str] | None = None


class SeriesScriptNormalizeIn(BaseModel):
    """保存前剧本规范化校验（只读，不落库）。"""

    source_text: str = Field(min_length=1, max_length=50000)


@router.post("/series/{series_id}/script-normalize")
def normalize_series_script(
    series_id: str,
    payload: SeriesScriptNormalizeIn,
    db: Session = Depends(get_db),
) -> dict:
    """连续集剧本校验优化：返回优化稿与变更清单，用户采纳后再保存。"""
    from app.integrations.llm import LLMError
    from app.services.script_writing import normalize_script

    series = series_service.get_series(db, series_id)
    try:
        return normalize_script(
            payload.source_text.strip(),
            {
                "genre": series.genre,
                "visual_style": series.style,
                "language": series.language,
            },
        )
    except LLMError as exc:
        raise errors.AppError(exc.code, exc.message, 502)


@router.get("/series/{series_id}/library")
def list_series_library(
    series_id: str,
    asset_type: str | None = Query(default=None, max_length=16),
    keyword: str | None = Query(default=None, max_length=100),
    db: Session = Depends(get_db),
) -> dict:
    """公共素材库列表：人工收录的角色/场景/道具图片快照。"""
    series_service.get_series(db, series_id)
    items = library_service.list_items(
        db, series_id, asset_type=asset_type, keyword=keyword
    )
    return {
        "series_id": series_id,
        "items": library_service.items_payload(db, items),
        "total": len(items),
        "voice_match_batch": library_service.voice_match_batch_state(db, series_id),
    }


@router.post("/series/{series_id}/library", status_code=status.HTTP_201_CREATED)
def promote_series_library_asset(
    series_id: str,
    payload: LibraryPromoteIn,
    db: Session = Depends(get_db),
) -> dict:
    """收录：复制该集资产图片为系列公共素材（同名同类型拒绝，需改名）。"""
    series = series_service.get_series(db, series_id)
    row = library_service.promote_asset(
        db, series=series, asset_id=payload.asset_id, name=payload.name
    )
    return library_service.item_payload(db, row)


@router.patch("/series/{series_id}/library/{item_id}")
def rename_series_library_asset(
    series_id: str,
    item_id: str,
    payload: LibraryRenameIn,
    db: Session = Depends(get_db),
) -> dict:
    series_service.get_series(db, series_id)
    row = library_service.rename_item(
        db, series_id=series_id, item_id=item_id, name=payload.name
    )
    return library_service.item_payload(db, row)


@router.patch("/series/{series_id}/library/{item_id}/voice")
def set_series_library_asset_voice(
    series_id: str,
    item_id: str,
    payload: LibraryVoiceIn,
    db: Session = Depends(get_db),
) -> dict:
    """设置公共角色音色快照：只影响之后新引入的角色，不覆盖已引入的集。"""
    series_service.get_series(db, series_id)
    row = library_service.set_item_voice(
        db,
        series_id=series_id,
        item_id=item_id,
        voice_library_id=payload.voice_library_id,
        mode=payload.mode,
        voice_name=payload.voice_name,
        language=payload.language,
        design_prompt=payload.design_prompt,
        seed=payload.seed,
        reference_audio_token=payload.reference_audio_token,
        reference_text=payload.reference_text,
    )
    return library_service.item_payload(db, row)


@router.post("/series/{series_id}/library/voices/match")
def match_series_library_voices(
    series_id: str,
    payload: LibraryVoiceMatchIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """一键自动生成公共库角色音色：LLM 生成提示词音色并入队试听音频任务。

    仅处理尚未设置音色的角色，已设置角色跳过不覆盖。
    """
    series_service.get_series(db, series_id)
    return library_service.match_library_voices(
        db,
        series_id=series_id,
        item_ids=payload.item_ids if payload else None,
    )


@router.post("/series/{series_id}/library/{item_id}/voice/reference")
async def upload_series_library_voice_reference(
    series_id: str,
    item_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict:
    """上传参考音频草稿（mp3/wav/flac/m4a，3–30 秒，≤20MB）；保存音色时才转正。"""
    series_service.get_series(db, series_id)
    data = await file.read()
    return library_service.save_voice_reference_draft(
        db,
        series_id=series_id,
        item_id=item_id,
        data=data,
        filename=file.filename,
    )


@router.post("/series/{series_id}/library/{item_id}/voice/preview")
def preview_series_library_voice(
    series_id: str,
    item_id: str,
    payload: LibraryVoicePreviewIn,
    db: Session = Depends(get_db),
) -> dict:
    """试听克隆/提示词生成音色：提交 generate_audio 任务，由前端轮询任务结果。"""
    series_service.get_series(db, series_id)
    return library_service.preview_library_voice(
        db,
        series_id=series_id,
        item_id=item_id,
        mode=payload.mode,
        text=payload.text,
        language=payload.language,
        design_prompt=payload.design_prompt,
        seed=payload.seed,
        reference_audio_token=payload.reference_audio_token,
        reference_text=payload.reference_text,
    )


@router.get("/series/{series_id}/library/{item_id}/voice/reference")
def serve_series_library_voice_reference(
    series_id: str,
    item_id: str,
    v: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> FileResponse:
    """播放已保存的角色参考音频。"""
    path = library_service.voice_reference_file(db, series_id=series_id, item_id=item_id)
    import mimetypes

    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    headers = {"Cache-Control": "public, max-age=31536000, immutable"} if v else None
    return FileResponse(path, media_type=media_type, headers=headers)


@router.get("/series/{series_id}/library/{item_id}/voice/audition")
def serve_series_library_voice_audition(
    series_id: str,
    item_id: str,
    v: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> FileResponse:
    """播放公共库角色已保存的自动生成试听音频。"""
    path = library_service.voice_audition_file(db, series_id=series_id, item_id=item_id)
    import mimetypes

    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    headers = {"Cache-Control": "public, max-age=31536000, immutable"} if v else None
    return FileResponse(path, media_type=media_type, headers=headers)


@router.delete("/series/{series_id}/library/{item_id}")
def delete_series_library_asset(
    series_id: str,
    item_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """删除公共素材条目：不影响任何已引入的集与本集媒体文件。"""
    series_service.get_series(db, series_id)
    library_service.delete_item(db, series_id=series_id, item_id=item_id)
    return {"series_id": series_id, "item_id": item_id, "deleted": True}


@router.post("/series/{series_id}/library/{item_id}/replace")
async def replace_series_library_image(
    series_id: str,
    item_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict:
    """上传替换公共素材图片：只改公共副本，不追溯已引入的集。"""
    series_service.get_series(db, series_id)
    data = await file.read()
    if not data:
        raise errors.invalid_request("上传文件为空")
    row = library_service.replace_item_image(
        db,
        series_id=series_id,
        item_id=item_id,
        data=data,
        filename=file.filename,
    )
    return library_service.item_payload(db, row)


@router.get("/series/{series_id}/library/{item_id}/file")
def serve_series_library_file(
    series_id: str,
    item_id: str,
    thumb: bool = False,
    v: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> FileResponse:
    row = library_service.get_item(db, series_id, item_id)
    rel = row.thumb_path if thumb and row.thumb_path else row.file_path
    path = stored_path(rel)
    # is_file()：file_path 为空/目录时 exists() 可能为真（Path/'' == media_dir），
    # 交给 FileResponse 会抛 RuntimeError 变成 500，这里统一按「不存在」处理。
    if not path.is_file():
        raise errors.AppError("series_library_file_missing", "公共素材图片不存在", 404)
    import mimetypes

    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    headers = {"Cache-Control": "public, max-age=31536000, immutable"} if v else None
    return FileResponse(path, media_type=media_type, headers=headers)


@router.post("/series/{series_id}/library/import")
def import_series_library_matches(
    series_id: str,
    payload: LibraryImportIn,
    db: Session = Depends(get_db),
) -> dict:
    """手动重跑某集的同名引入（幂等）；解析完成时也会自动执行一次。"""
    series_service.get_series(db, series_id)
    ep = _episode(db, payload.episode_id)
    if ep.series_id != series_id:
        raise errors.invalid_request("剧集不属于该连续集")
    if not ep.project_id:
        return {
            "episode_id": ep.id,
            "imported": 0,
            "skipped": 0,
            "note": "该集尚未建立生产项目",
        }
    return library_service.import_matches_for_project(db, ep.project_id)


@router.get("/projects/{project_id}/series-context")
def project_series_context(project_id: str, db: Session = Depends(get_db)) -> dict | None:
    """项目对应的连续集信息；普通项目返回 null（前端据此决定是否显示收录入口）。"""
    ep = db.query(SeriesEpisode).filter(SeriesEpisode.project_id == project_id).first()
    if ep is None:
        return None
    series = db.get(Series, ep.series_id)
    siblings = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == ep.series_id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    index = next((i for i, item in enumerate(siblings) if item.id == ep.id), -1)

    def episode_link(item: SeriesEpisode | None) -> dict | None:
        if item is None:
            return None
        return {
            "episode_id": item.id,
            "episode_number": item.episode_number,
            "episode_title": item.title,
            "project_id": item.project_id,
        }

    return {
        "series_id": ep.series_id,
        "series_name": series.name if series is not None else None,
        "episode_id": ep.id,
        "episode_number": ep.episode_number,
        "episode_title": ep.title,
        "total_episodes": len(siblings),
        "prev_episode": episode_link(siblings[index - 1] if index > 0 else None),
        "next_episode": episode_link(
            siblings[index + 1] if 0 <= index < len(siblings) - 1 else None
        ),
    }
