"""单集三路分析编排（V3）：一次点击，三个可独立重试的子任务。

用户只点一次「分析本集」，后端协调三个相互关联但可独立失败的子任务：
  A. `project_parse`  → Job(script_agent)             既有制作解析执行器
  B. `narrative`      → Job(series_narrative_agent)   剧情分析（不写剧本）
  C. `knowledge`      → Job(series_knowledge_agent)   世界观/人物提案

纪律：
1. 三个 Job 都绑定该集**真实 Project**（`Job.project_id` 非空），不造假 Project。
2. 统一 Task + 三 TaskStage，Job 终态经既有 `bridge_job_event` 闭环，
   不在前端轮询三个互不关联的任务拼假进度。
3. 输入版本 hash 变化 → 受影响产物标 stale，不重复跑已成功且输入未变的子任务。
4. 任何子任务都不写正式剧情状态或正式 Bible。
"""
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Job, Series, SeriesEpisode, SeriesScriptVersion
from app.models import ids
from app.services import errors, task_orchestrator

from . import script_submission_service

STAGE_PROJECT_PARSE = "project_parse"
STAGE_NARRATIVE = "narrative"
STAGE_KNOWLEDGE = "knowledge"

STAGE_LABELS: dict[str, str] = {
    STAGE_PROJECT_PARSE: "解析本集制作数据（角色/场景/道具/镜头）",
    STAGE_NARRATIVE: "分析本集剧情与连续性",
    STAGE_KNOWLEDGE: "提取世界观与人物档案候选",
}

JOB_TYPE_BY_STAGE: dict[str, str] = {
    STAGE_PROJECT_PARSE: "script_agent",
    STAGE_NARRATIVE: "series_narrative_agent",
    STAGE_KNOWLEDGE: "series_knowledge_agent",
}

ALL_STAGES: tuple[str, ...] = (STAGE_PROJECT_PARSE, STAGE_NARRATIVE, STAGE_KNOWLEDGE)


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _outline_mode(text: str) -> str:
    """输入预算门禁：整段原文必须能一次读下，否则拒绝并让用户先拆分。

    为什么按整段而不是「最大集片段」判断：系列单集的剧情分析 / 知识提取都是
    **整段原文一次请求**（`analyze_user_script` / `extract_candidates` 不做内部分段）。
    用户把两集粘进一集时，按「第X集」切片看每段都放得下，实际请求却是整段，
    供应商会直接拒绝且报错不可读；这里提前拦下，口径与保存前预检一致。
    """
    from app.integrations.token_estimate import estimate_input_tokens, input_budget

    settings = get_settings()
    budget = input_budget(settings)
    if budget <= 0:
        return "full"
    tokens = estimate_input_tokens(text, settings=settings)
    if tokens > budget:
        raise errors.AppError(
            "llm_input_too_long",
            f"本集正文约 {len(text)} 字 / 估算 {tokens} token，超过当前模型输入预算 "
            f"{budget}，请拆分该集或调大 llm_context_window_tokens",
            400,
        )
    return "full"


def active_task_for_script(db: Session, episode_id: str, script_version_id: str) -> Job | None:
    """同剧本版本已有在途分析任务时，禁止重复排（允许查看进度）。"""
    return (
        db.query(Job)
        .filter(
            Job.project_id.in_(
                db.query(SeriesEpisode.project_id).filter(SeriesEpisode.id == episode_id)
            ),
            Job.status.in_(("queued", "running")),
            Job.job_type.in_(tuple(JOB_TYPE_BY_STAGE.values())),
        )
        .first()
    )


def _existing_succeeded_job(
    db: Session, project_id: str, job_type: str, script_version_id: str, stage: str
) -> Job | None:
    """同输入已成功的子任务：直接复用，不重复烧 LLM。"""
    rows = (
        db.query(Job)
        .filter(
            Job.project_id == project_id,
            Job.job_type == job_type,
            Job.status == "succeeded",
        )
        .order_by(Job.created_at.desc())
        .all()
    )
    for job in rows:
        params = dict(job.params or {})
        if params.get("series_script_version_id") != script_version_id:
            continue
        if stage == STAGE_PROJECT_PARSE and params.get("script_version_id"):
            return job
        if stage in (STAGE_NARRATIVE, STAGE_KNOWLEDGE):
            return job
    return None


def _make_job(
    db: Session,
    *,
    project_id: str,
    job_type: str,
    params: dict[str, Any],
    input_snapshot: dict[str, Any],
) -> Job:
    job = Job(
        id=ids.job_id(),
        project_id=project_id,
        shot_id=None,
        job_type=job_type,
        params=params,
        status="queued",
        created_at=_now(),
        input_snapshot=input_snapshot,
    )
    db.add(job)
    db.flush()
    return job


def start_analysis(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    script_version: SeriesScriptVersion,
    stages: tuple[str, ...] = ALL_STAGES,
    force: bool = False,
) -> dict[str, Any]:
    """启动（或补齐）本集分析：返回 task_id 与各子任务 Job。"""
    if series.status != "active":
        raise errors.series_archived()

    # 前置门禁：系列版本必须映射到同文同 hash 的项目版本
    project_version = script_submission_service.assert_mapping_consistent(db, script_version)
    project_id = episode.project_id
    if not project_id:
        raise errors.series_script_hash_mismatch("该集尚未建立生产项目，请先提交剧本")
    if project_version.project_id != project_id:
        raise errors.series_script_hash_mismatch("映射的项目剧本版本不属于该集项目")

    running = active_task_for_script(db, episode.id, script_version.id)
    if running is not None and not force:
        raise errors.series_analysis_in_progress(
            "本集已有分析任务在执行中，请等待完成或查看进度"
        )

    task = task_orchestrator.create_task(
        db,
        session_id=None,
        task_type="series_episode_analysis",
        title=f"分析《{series.name}》第 {episode.episode_number} 集",
        project_id=project_id,
        series_id=series.id,
        episode_id=episode.id,
    )
    task_orchestrator.start_task(db, task)

    text = script_version.content or ""
    outline_mode = _outline_mode(text)
    jobs: dict[str, str] = {}
    reused: dict[str, bool] = {}

    for stage in stages:
        job_type = JOB_TYPE_BY_STAGE[stage]
        if not force:
            existing = _existing_succeeded_job(
                db, project_id, job_type, script_version.id, stage
            )
            if existing is not None:
                task_orchestrator.add_stage(
                    db,
                    task,
                    stage_key=stage,
                    stage_name=STAGE_LABELS[stage],
                    job_id=existing.id,
                )
                jobs[stage] = existing.id
                reused[stage] = True
                continue

        if stage == STAGE_PROJECT_PARSE:
            params: dict[str, Any] = {
                "script_version_id": project_version.id,
                "episode_start": 1,
                "outline_mode": outline_mode,
                "force": bool(force),
                # 系列单集口径：固定单集范围，不让模型把本集误拆成多集
                "episode_count": 1,
                "series_id": series.id,
                "episode_id": episode.id,
                "series_script_version_id": script_version.id,
            }
        else:
            params = {
                "task_id": task.id,
                "series_id": series.id,
                "episode_id": episode.id,
                "series_script_version_id": script_version.id,
                "content_hash": script_version.content_hash,
            }

        job = _make_job(
            db,
            project_id=project_id,
            job_type=job_type,
            params=params,
            input_snapshot={
                "series_id": series.id,
                "episode_id": episode.id,
                "series_script_version_id": script_version.id,
                "content_hash": script_version.content_hash,
                "stage": stage,
                "series_state_version": series.state_version,
            },
        )
        task_orchestrator.add_stage(
            db,
            task,
            stage_key=stage,
            stage_name=STAGE_LABELS[stage],
            job_id=job.id,
        )
        jobs[stage] = job.id
        reused[stage] = False

    script_version.analysis_status = "analyzing"
    episode.narrative_status = "analyzing"
    episode.updated_at = _now()
    if episode.knowledge_status in ("knowledge_not_started", "knowledge_stale"):
        episode.knowledge_status = "knowledge_extracting"

    db.commit()
    return {
        "episode_id": episode.id,
        "series_id": series.id,
        "task_id": task.id,
        "series_script_version_id": script_version.id,
        "content_hash": script_version.content_hash,
        "project_script_version_id": project_version.id,
        "jobs": jobs,
        "reused": reused,
        "stages": list(stages),
        "status": "queued",
    }


def retry_stage(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    script_version: SeriesScriptVersion,
    stage: str,
) -> dict[str, Any]:
    """只重试失败/过期的一个子任务，其余成功结果保留。"""
    if stage not in ALL_STAGES:
        raise errors.invalid_request(f"stage 须为 {ALL_STAGES} 之一")
    return start_analysis(
        db,
        series=series,
        episode=episode,
        script_version=script_version,
        stages=(stage,),
        force=True,
    )
