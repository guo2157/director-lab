"""剧集流程工作流服务：next-action 判定与顺序门禁。

纪律：
- 前后端唯一的判断来源；所有写接口在执行前都调用同一套判断，不能前端一套后端一套。
- 集号由后端计算，客户端只能校验不能指定。
- 系列里同时最多只有一个未确认集。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Job, Series, SeriesEpisode
from app.services import errors

from .bible_v2 import bible_ready

OPEN_SCRIPT_STATUSES: tuple[str, ...] = ("draft", "awaiting_review", "rejected")
ACTIVE_JOB_STATUSES: tuple[str, ...] = ("queued", "running", "pending")

ACTION_LABELS: dict[str, str] = {
    "incubate": "继续完善故事设定",
    "review_impact": "复核剧集",
    "wait": "生成中",
    "review": "审核剧集",
    "create_first": "创作第 1 集",
    "continue_next": "续写下一集",
    "archived": "已归档",
}


def episodes_ordered(db: Session, series_id: str) -> list[SeriesEpisode]:
    return (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series_id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )


def next_episode_number_strict(db: Session, series_id: str) -> int:
    current = (
        db.query(func.max(SeriesEpisode.episode_number))
        .filter(SeriesEpisode.series_id == series_id)
        .scalar()
    )
    return int(current or 0) + 1


def _active_generation(
    db: Session, series_id: str
) -> tuple[SeriesEpisode | None, str | None]:
    """返回正在生成中的剧集与任务 ID（优先 analyzing 状态，其次运行中的 Job）。"""
    analyzing = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series_id,
            SeriesEpisode.script_status == "analyzing",
        )
        .order_by(SeriesEpisode.episode_number.asc())
        .first()
    )
    if analyzing is not None:
        episode_id = analyzing.id
        job = (
            db.query(Job)
            .filter(Job.job_type == "series_agent", Job.status.in_(ACTIVE_JOB_STATUSES))
            .order_by(Job.created_at.desc())
            .all()
        )
        for row in job:
            params = row.params or {}
            if params.get("episode_id") == episode_id:
                return analyzing, params.get("task_id")
        return analyzing, None
    jobs = (
        db.query(Job)
        .filter(Job.job_type == "series_agent", Job.status.in_(ACTIVE_JOB_STATUSES))
        .order_by(Job.created_at.desc())
        .all()
    )
    for row in jobs:
        params = row.params or {}
        if params.get("series_id") != series_id:
            continue
        episode = db.get(SeriesEpisode, params.get("episode_id") or "")
        return episode, params.get("task_id")
    return None, None


def _risk_items(db: Session, series_id: str) -> list[dict[str, Any]]:
    """已知风险：只取最近的绕过记录，作为提示，不影响判定。"""
    from app.models import SeriesRiskOverride

    rows = (
        db.query(SeriesRiskOverride)
        .filter(SeriesRiskOverride.series_id == series_id)
        .order_by(SeriesRiskOverride.created_at.desc())
        .limit(3)
        .all()
    )
    risks: list[dict[str, Any]] = []
    for row in rows:
        issues = row.issues_json or []
        first = issues[0] if issues else {}
        risks.append(
            {
                "severity": "warning",
                "message": str(first.get("message") or "已确认的已知风险")[:300],
                "episode_id": row.episode_id,
                "override": True,
            }
        )
    return risks


def _action(
    action: str,
    *,
    episode: SeriesEpisode | None = None,
    episode_number: int | None = None,
    label: str | None = None,
    reason: str = "",
    blocked_by: list[dict] | None = None,
    risks: list[dict] | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    return {
        "action": action,
        "episode_number": episode_number if episode_number is not None else (episode.episode_number if episode else None),
        "episode_id": episode.id if episode else None,
        "label": label or ACTION_LABELS.get(action, ""),
        "reason": reason,
        "blocked_by": blocked_by or [],
        "risks": risks or [],
        "task_id": task_id,
    }


def next_action(db: Session, series: Series) -> dict[str, Any]:
    """按优先级返回下一步动作；命中第一条就返回。"""
    if series.status == "archived":
        return _action("archived", label="已归档", reason="系列已归档，恢复后才能继续创作")

    if series.setup_status != "ready":
        from .bible_service import current_draft_content

        _ready, missing = bible_ready(current_draft_content(db, series.id))
        return _action(
            "incubate",
            label=ACTION_LABELS["incubate"],
            reason="故事设定还没确认",
            blocked_by=[
                {
                    "code": "SERIES_NOT_READY",
                    "message": "还差：" + "、".join(missing) if missing else "故事设定还没确认",
                }
            ],
        )

    episodes = episodes_ordered(db, series.id)
    risks = _risk_items(db, series.id)

    needs_review = next((ep for ep in episodes if ep.script_status == "needs_review"), None)
    if needs_review is not None:
        return _action(
            "review_impact",
            episode=needs_review,
            label=f"复核第 {needs_review.episode_number} 集",
            reason="上游剧集被修订，需要复核本集",
            risks=risks,
        )

    running_episode, task_id = _active_generation(db, series.id)
    if running_episode is not None:
        return _action(
            "wait",
            episode=running_episode,
            label=f"第 {running_episode.episode_number} 集生成中",
            reason="后台任务正在生成剧本",
            task_id=task_id,
            risks=risks,
        )

    pending = next(
        (
            ep
            for ep in episodes
            if ep.script_current_version_id and ep.script_status in OPEN_SCRIPT_STATUSES
        ),
        None,
    )
    if pending is not None:
        return _action(
            "review",
            episode=pending,
            label=f"审核第 {pending.episode_number} 集",
            reason="剧本草稿已生成，等待确认",
            risks=risks,
        )

    if not episodes:
        return _action(
            "create_first", episode_number=1, label=ACTION_LABELS["create_first"], reason="还没有剧集"
        )

    empty = next((ep for ep in episodes if not ep.script_current_version_id), None)
    if empty is not None:
        if empty.episode_number == 1:
            return _action(
                "create_first",
                episode=empty,
                label=ACTION_LABELS["create_first"],
                reason="第 1 集还没写剧本",
                risks=risks,
            )
        return _action(
            "continue_next",
            episode=empty,
            label=f"续写第 {empty.episode_number} 集",
            reason=f"第 {empty.episode_number} 集还没写剧本",
            risks=risks,
        )

    latest = episodes[-1]
    if latest.script_status == "confirmed":
        number = latest.episode_number + 1
        return _action(
            "continue_next",
            episode_number=number,
            label=f"续写第 {number} 集",
            reason=f"第 {latest.episode_number} 集已确认",
            risks=risks,
        )
    return _action(
        "continue_next",
        episode_number=latest.episode_number,
        label=f"续写第 {latest.episode_number} 集",
        reason="上一集草稿还没确认",
        risks=risks,
    )


def assert_can_create_first(db: Session, series: Series) -> SeriesEpisode | None:
    """创作第 1 集门禁；返回可复用的空第 1 集（若有）。"""
    if series.status == "archived":
        raise errors.series_archived(next_action(db, series))
    if series.setup_status != "ready":
        from .bible_service import current_draft_content

        _, missing = bible_ready(current_draft_content(db, series.id))
        raise errors.series_not_ready(missing, next_action(db, series))
    episodes = episodes_ordered(db, series.id)
    if not episodes:
        return None
    running_episode, task_id = _active_generation(db, series.id)
    if running_episode is not None:
        raise errors.episode_already_running(task_id, next_action(db, series))
    first = episodes[0]
    if (
        len(episodes) == 1
        and first.episode_number == 1
        and not first.script_current_version_id
        and first.script_status in ("draft", "rejected")
    ):
        return first
    raise errors.first_episode_exists(next_action(db, series))


def assert_can_continue(
    db: Session,
    series: Series,
    *,
    target_episode_number: int | None = None,
) -> dict[str, Any]:
    """续写门禁；返回 {expected_number, reuse_episode}。"""
    if series.status == "archived":
        raise errors.series_archived(next_action(db, series))
    if series.setup_status != "ready":
        from .bible_service import current_draft_content

        _, missing = bible_ready(current_draft_content(db, series.id))
        raise errors.series_not_ready(missing, next_action(db, series))

    episodes = episodes_ordered(db, series.id)
    if not episodes:
        raise errors.first_episode_required(next_action(db, series))

    needs_review = next((ep for ep in episodes if ep.script_status == "needs_review"), None)
    if needs_review is not None:
        raise errors.impact_review_required(
            {
                "episode_number": needs_review.episode_number,
                "episode_id": needs_review.id,
                "review_reason": needs_review.review_reason or {},
            },
            next_action(db, series),
        )

    running_episode, task_id = _active_generation(db, series.id)
    if running_episode is not None:
        raise errors.episode_already_running(task_id, next_action(db, series))

    pending = next(
        (
            ep
            for ep in episodes
            if ep.script_current_version_id and ep.script_status in OPEN_SCRIPT_STATUSES
        ),
        None,
    )
    if pending is not None:
        raise errors.previous_episode_not_confirmed(pending.episode_number, next_action(db, series))

    latest = episodes[-1]
    reuse: SeriesEpisode | None = None
    if latest.script_status == "confirmed":
        expected = latest.episode_number + 1
    else:
        # 已存在的空剧集：允许在原集上重新生成，不新建集
        expected = latest.episode_number
        reuse = latest

    if target_episode_number is not None and target_episode_number != expected:
        raise errors.episode_sequence_invalid(expected, target_episode_number, next_action(db, series))

    return {"expected_number": expected, "reuse_episode": reuse}
