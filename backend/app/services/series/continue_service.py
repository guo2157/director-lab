"""剧本生成任务服务：只创建任务与阶段，不同步等待剧本生成。

纪律：
- 生产项目在剧本确认时创建（见 project_sync_service），这里不再提前建空项目。
- 任务阶段进度全部由真实执行写入，不伪造。
"""
from datetime import datetime

from sqlalchemy.orm import Session

from app.models import Job, Series, SeriesEpisode, ids
from app.services import errors, task_orchestrator

from .episode_service import get_episode

STAGE_SEQUENCE: tuple[tuple[str, str], ...] = (
    ("context_building", "构建创作上下文"),
    ("writing", "生成剧情大纲与剧本"),
    ("validating", "执行连续性检查"),
    ("awaiting_review", "等待剧本审核"),
)


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def create_generation_task(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    user_instruction: str,
    direction: str | None = None,
    constraints: dict | None = None,
    title: str | None = None,
    mode: str = "continue",
    is_outline: bool = False,
    direction_id: str | None = None,
    idempotency_key: str | None = None,
) -> tuple[str, str]:
    """返回 (task_id, job_id)。mode = first / continue，由执行器选择 Prompt。"""
    if series.status != "active":
        raise errors.series_archived()
    if episode.script_status == "confirmed":
        raise errors.series_script_status_conflict("该集剧本已确认，如需修改请创建新的草稿版本")

    default_title = (
        f"创作《{series.name}》第 1 集"
        if mode == "first"
        else f"续写《{series.name}》第 {episode.episode_number} 集"
    )
    task = task_orchestrator.create_task(
        db,
        session_id=None,
        task_type="series_continue",
        title=title or default_title,
        project_id=episode.project_id,
    )

    previous: str | None = None
    for stage_key, stage_name in STAGE_SEQUENCE:
        task_orchestrator.add_stage(
            db,
            task,
            stage_key=stage_key,
            stage_name=stage_name,
            depends_on=[previous] if previous else None,
            agent_name="episode_writing_agent",
        )
        previous = stage_key

    job = Job(
        id=ids.job_id(),
        project_id=episode.project_id,
        shot_id=None,
        job_type="series_agent",
        params={
            "series_id": series.id,
            "episode_id": episode.id,
            "task_id": task.id,
            "user_instruction": user_instruction,
            "direction": direction or "",
            "direction_id": direction_id,
            "constraints": constraints or {},
            "mode": mode,
            "is_outline": bool(is_outline),
            "idempotency_key": idempotency_key,
        },
        status="queued",
        created_at=_now(),
        input_snapshot={
            "series_id": series.id,
            "episode_id": episode.id,
            "episode_number": episode.episode_number,
            "series_state_version": series.state_version,
            "mode": mode,
            "is_outline": bool(is_outline),
            "direction": direction or "",
            "constraints": constraints or {},
        },
    )
    db.add(job)
    db.flush()

    episode.script_status = "draft"
    episode.updated_at = _now()
    db.commit()
    return task.id, job.id


def create_continue_task(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    user_instruction: str,
    direction: str,
    constraints: dict | None,
    title: str | None = None,
) -> tuple[str, str]:
    """兼容旧调用点：内部统一走 create_generation_task。"""
    return create_generation_task(
        db,
        series=series,
        episode=episode,
        user_instruction=user_instruction,
        direction=direction,
        constraints=constraints,
        title=title,
        mode="first" if episode.episode_number == 1 else "continue",
    )


def episode_for_continue(db: Session, episode_id: str) -> SeriesEpisode:
    return get_episode(db, episode_id)
