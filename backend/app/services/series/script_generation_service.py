"""逐章剧本生成循环（P4，计划 §6.4）。

流程（mode=generate）：
  上下文预算组装 → 大纲先扩写 → 章节改写（write_script adapt）
  → normalize_script（捕获 LLMError 计入轮次）→ run_code_checks
  → 不通过且轮次 < 3：只把 error 级问题清单 + 标准名表回灌，要求只改列出的问题
  → 回灌前比较内容哈希，没有变化直接判失败，不空转
  → 通过：generation_status=passed；3 次仍不通过：failed 并保留最后一稿与问题。

mode=check 只跑代码检查，不调用 LLM；mode=upload 先检查，不通过才进入优化循环。
确认保存通过现有 submit_user_script 写 SeriesScriptVersion + 项目 ScriptVersion。
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models import (
    Series,
    SeriesAsset,
    SeriesEpisode,
    SeriesScriptDraft,
    ids,
)
from app.services import errors, script_writing
from app.services.series import context_budget, script_checks, script_submission_service

MAX_CHECK_ROUNDS = 3


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _series_targets(series: Series) -> dict[str, Any]:
    return {
        "target_episode_seconds": int(getattr(series, "target_episode_seconds", 120) or 120),
        "target_shots_min": int(getattr(series, "target_shots_min", 20) or 20),
        "target_shots_max": int(getattr(series, "target_shots_max", 30) or 30),
    }


def _writer_config(series: Series) -> dict[str, Any]:
    targets = _series_targets(series)
    return {
        "genre": series.genre,
        "visual_style": series.style,
        "language": series.language,
        "episode_duration_target": targets["target_episode_seconds"],
        **targets,
    }


def entities_for_checks(db: Session, series_id: str) -> list[dict[str, Any]]:
    rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series_id,
            SeriesAsset.asset_id.is_(None),
            SeriesAsset.lifecycle_status == "active",
            SeriesAsset.entity_status.notin_(("merged", "archived")),
        )
        .order_by(SeriesAsset.asset_type.asc(), SeriesAsset.canonical_name.asc())
        .all()
    )
    return [
        {
            "id": r.id,
            "canonical_name": r.canonical_name,
            "aliases": list(r.aliases or []),
            "asset_type": r.asset_type,
            "appearance": r.appearance,
        }
        for r in rows
    ]


def series_entities_confirmed(db: Session, series_id: str) -> bool:
    rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series_id,
            SeriesAsset.asset_id.is_(None),
            SeriesAsset.lifecycle_status == "active",
            SeriesAsset.entity_status.notin_(("merged", "archived")),
        )
        .all()
    )
    if not rows:
        return False
    return all(r.entity_status == "confirmed" for r in rows)


def _format_feedback(report: dict[str, Any], entities: list[dict[str, Any]]) -> str:
    lines = []
    for issue in report.get("issues") or []:
        if issue.get("severity") != "error":
            continue
        lines.append(
            f"- [{issue.get('rule') or issue.get('id')}] {issue.get('evidence')}；"
            f"应：{issue.get('expected')}；修正：{issue.get('fix_hint')}"
        )
    standard_names = "、".join(
        f"{e['canonical_name']}（{'/'.join(e.get('aliases') or [])}）"
        if e.get("aliases")
        else e["canonical_name"]
        for e in entities
    )
    return "只修改以下列出的 error 级问题，其余人物、台词与剧情保持不变：\n" + "\n".join(lines) + (
        f"\n实体表标准名（人名一律用标准名，不加括号）：{standard_names}"
        if standard_names
        else ""
    )


def _llm_error_report(round_no: int, message: str, budget_report: dict | None) -> dict[str, Any]:
    return {
        "passed": False,
        "round": round_no,
        "issues": [
            {
                "id": "E0",
                "rule": "llm_error",
                "severity": "error",
                "scene": "",
                "evidence": message[:300],
                "expected": "LLM 返回有效的规范化结果",
                "fix_hint": "重新生成本轮",
            }
        ],
        "warnings": [],
        "stats": {},
        "new_entity_candidates": [],
        "evaluate_ref": None,
        "budget_report": budget_report,
    }


def _save_draft(
    db: Session,
    *,
    episode_id: str,
    round_no: int,
    kind: str,
    content: str | None,
    report: dict | None,
) -> SeriesScriptDraft:
    row = SeriesScriptDraft(
        id=ids.series_script_draft_id(),
        episode_id=episode_id,
        round=round_no,
        kind=kind,
        content=content,
        content_hash=_hash(content) if content is not None else None,
        check_report=report,
        created_at=_now(),
    )
    db.add(row)
    db.flush()
    return row


def _latest_draft(
    db: Session, episode_id: str, *, kind: str | None = None, with_content: bool = False
) -> SeriesScriptDraft | None:
    query = db.query(SeriesScriptDraft).filter(SeriesScriptDraft.episode_id == episode_id)
    if kind is not None:
        query = query.filter(SeriesScriptDraft.kind == kind)
    if with_content:
        query = query.filter(
            SeriesScriptDraft.content.isnot(None), SeriesScriptDraft.content != ""
        )
    return query.order_by(
        SeriesScriptDraft.round.desc(), SeriesScriptDraft.created_at.desc()
    ).first()


def _draft_payload(row: SeriesScriptDraft) -> dict[str, Any]:
    return {
        "id": row.id,
        "round": row.round,
        "kind": row.kind,
        "content": row.content,
        "content_hash": row.content_hash,
        "check_report": row.check_report,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def generation_payload(db: Session, episode: SeriesEpisode) -> dict[str, Any]:
    drafts = (
        db.query(SeriesScriptDraft)
        .filter(SeriesScriptDraft.episode_id == episode.id)
        .order_by(SeriesScriptDraft.round.asc(), SeriesScriptDraft.created_at.asc())
        .all()
    )
    report = episode.generation_report or {}
    return {
        "episode_id": episode.id,
        "episode_number": episode.episode_number,
        "chapter_title": episode.chapter_title,
        "content_kind": episode.content_kind,
        "generation_status": episode.generation_status,
        "generation_round": episode.generation_round,
        "is_stale": bool(episode.is_stale),
        "stale_reason": episode.stale_reason,
        "report": report,
        "budget_report": report.get("budget_report") if isinstance(report, dict) else None,
        "drafts": [_draft_payload(d) for d in drafts],
    }


def _finish_episode(
    db: Session,
    episode: SeriesEpisode,
    *,
    status: str,
    round_no: int,
    report: dict[str, Any],
) -> dict[str, Any]:
    episode.generation_status = status
    episode.generation_round = round_no
    episode.generation_report = report
    if status == "passed":
        episode.is_stale = False
        episode.stale_reason = None
    episode.updated_at = _now()
    db.commit()
    db.refresh(episode)
    return generation_payload(db, episode)


def _check_with_entities(
    db: Session,
    episode: SeriesEpisode,
    text: str,
    *,
    baseline_text: str,
    targets: dict[str, Any],
    round_no: int,
) -> dict[str, Any]:
    entities = entities_for_checks(db, episode.series_id)
    return script_checks.run_code_checks(
        text,
        baseline_text=baseline_text,
        entities=entities,
        targets=targets,
        round=round_no,
        evaluate_ref=None,
    )


def _normalize_loop(
    db: Session,
    episode: SeriesEpisode,
    *,
    starting_text: str,
    baseline_text: str,
    config: dict[str, Any],
    targets: dict[str, Any],
    budget_report: dict[str, Any] | None,
    start_round: int,
    initial_feedback: str | None = None,
) -> tuple[str, SeriesScriptDraft | None, dict[str, Any] | None]:
    """执行最多 MAX_CHECK_ROUNDS 次检查与回灌；返回 (status, final_draft, last_report)。"""
    current = starting_text
    prev_hash = _hash(current)
    feedback: str | None = initial_feedback
    last_report: dict[str, Any] | None = None
    last_draft: SeriesScriptDraft | None = None
    entities = entities_for_checks(db, episode.series_id)

    attempts = start_round
    while attempts <= MAX_CHECK_ROUNDS:
        episode.generation_status = "checking"
        episode.updated_at = _now()
        norm_config = dict(config)
        if feedback:
            norm_config["feedback"] = feedback
        try:
            normalized = script_writing.normalize_script(current, norm_config)
            norm_text = (
                normalized.get("normalized_text")
                if isinstance(normalized, dict)
                else str(normalized or "")
            )
            norm_text = (norm_text or "").strip()
            if not norm_text:
                raise ValueError("规范化结果为空")
        except Exception as exc:  # noqa: BLE001 - LLMError / ValueError 均计入轮次
            report = _llm_error_report(attempts, f"{type(exc).__name__}: {exc}", budget_report)
            last_report = report
            last_draft = _save_draft(
                db, episode_id=episode.id, round_no=attempts, kind="normalize",
                content=None, report=report,
            )
            db.flush()
            if attempts >= MAX_CHECK_ROUNDS:
                break
            feedback = (
                "上一轮规范化未返回有效结果，请重新输出完整规范剧本；"
                "保持人物与台词不变，只按既有格式要求输出。"
            )
            attempts += 1
            continue

        new_hash = _hash(norm_text)
        report = _check_with_entities(
            db, episode, norm_text,
            baseline_text=baseline_text, targets=targets, round_no=attempts,
        )
        report["budget_report"] = budget_report
        last_report = report
        draft = _save_draft(
            db, episode_id=episode.id, round_no=attempts, kind="normalize",
            content=norm_text, report=report,
        )
        last_draft = draft
        if report["passed"]:
            db.flush()
            return "passed", draft, report
        # 回灌前哈希比对：输出与输入一致说明模型没改，继续回灌只会空转
        if new_hash == prev_hash:
            report["stop_reason"] = "content_hash_unchanged"
            report["issues"].append(
                {
                    "id": "E5",
                    "rule": "no_progress",
                    "severity": "error",
                    "scene": "",
                    "evidence": "规范化输出与输入内容哈希一致，检查仍未通过",
                    "expected": "按问题清单修改后哈希应发生变化",
                    "fix_hint": "停止自动回灌，请人工修改或重新生成",
                }
            )
            report["passed"] = False
            draft.check_report = report
            db.flush()
            return "failed", draft, report
        if attempts >= MAX_CHECK_ROUNDS:
            return "failed", draft, report
        prev_hash = new_hash
        current = norm_text
        feedback = _format_feedback(report, entities)
        attempts += 1
    return "failed", last_draft, last_report


def episode_needs_generation(episode: SeriesEpisode) -> bool:
    """批量生成幂等判定：已确认不重生成；已通过检查且未过期的也不重复生成。"""
    if episode.generation_status == "confirmed":
        return False
    if episode.generation_status == "passed" and not episode.is_stale:
        return False
    return True


def generate_episode_script(
    db: Session,
    episode_id: str,
    *,
    mode: str = "generate",
    content: str | None = None,
    settings: Any = None,
) -> dict[str, Any]:
    """生成 / 检查 / 上传检查一集剧本，返回 generation payload。"""
    episode = db.get(SeriesEpisode, episode_id)
    if episode is None:
        raise errors.series_episode_not_found()
    series = db.get(Series, episode.series_id)
    if series is None:
        raise errors.series_not_found()
    if series.status != "active":
        raise errors.series_archived()
    config = _writer_config(series)
    targets = _series_targets(series)

    if mode == "generate":
        if series_entities_confirmed(db, series.id) is False:
            # 实体表未确认时拒绝生成（计划 §8 04 剧本门禁）
            rows = entities_for_checks(db, series.id)
            if not rows:
                raise errors.biz_error(
                    code="series_entities_not_confirmed", http=409,
                    message="请先提取并确认系列实体表，再生成剧本",
                )
            raise errors.biz_error(
                code="series_entities_not_confirmed", http=409,
                message="实体表尚未确认，请先在实体表页点击「确认实体表」",
            )
        episode.generation_status = "generating"
        episode.updated_at = _now()
        db.commit()

        parts, budget_report = context_budget.assemble_chapter_context(
            db, episode, settings=settings
        )
        adapt_source = context_budget.render_context_prompt(parts)
        if episode.content_kind == "outline":
            expanded = script_writing.write_script("outline_expand", adapt_source, config).strip()
            if not expanded:
                raise errors.biz_error(
                    code="llm_invalid_output", http=502, message="大纲扩写结果为空"
                )
            expanded_parts = dict(parts)
            expanded_parts["chapter_text"] = expanded
            adapt_source = context_budget.render_context_prompt(expanded_parts)

        adapt_text = script_writing.write_script("adapt", adapt_source, config).strip()
        if not adapt_text:
            raise errors.biz_error(
                code="llm_invalid_output", http=502, message="章节改写结果为空"
            )
        _save_draft(
            db, episode_id=episode.id, round_no=0, kind="adapt",
            content=adapt_text, report=None,
        )
        db.flush()
        status, _draft, report = _normalize_loop(
            db,
            episode,
            starting_text=adapt_text,
            baseline_text=adapt_text,
            config=config,
            targets=targets,
            budget_report=budget_report,
            start_round=1,
        )
        return _finish_episode(
            db, episode, status=status,
            round_no=(report or {}).get("round") or episode.generation_round or 1,
            report=report or _llm_error_report(1, "未生成的检查报告", budget_report),
        )

    if mode == "check":
        latest = _latest_draft(db, episode.id, with_content=True)
        if content is not None:
            text = content.strip()
            if not text:
                raise errors.invalid_request("剧本正文不能为空")
            round_no = max(1, episode.generation_round or 1)
            adapt_row = _latest_draft(db, episode.id, kind="adapt", with_content=True)
            baseline = adapt_row.content if adapt_row is not None else text
            draft = _save_draft(
                db, episode_id=episode.id, round_no=round_no, kind="manual",
                content=text, report=None,
            )
        else:
            if latest is None:
                raise errors.invalid_request("该集还没有可检查的剧本稿，请先生成或手写")
            draft = latest
            text = (latest.content or "").strip()
            round_no = max(1, latest.round or episode.generation_round or 1)
            adapt_row = _latest_draft(db, episode.id, kind="adapt", with_content=True)
            baseline = adapt_row.content if adapt_row is not None else text
        report = _check_with_entities(
            db, episode, text, baseline_text=baseline, targets=targets, round_no=round_no
        )
        try:
            _parts, budget_report = context_budget.assemble_chapter_context(
                db, episode, settings=settings
            )
        except Exception:  # noqa: BLE001
            budget_report = None
        report["budget_report"] = budget_report
        draft.check_report = report
        db.flush()
        status = "passed" if report["passed"] else "failed"
        return _finish_episode(db, episode, status=status, round_no=round_no, report=report)

    if mode == "upload":
        text = (content or "").strip()
        if not text:
            raise errors.invalid_request("上传的剧本正文不能为空")
        episode.generation_status = "checking"
        episode.updated_at = _now()
        db.commit()
        report = _check_with_entities(
            db, episode, text, baseline_text=text, targets=targets, round_no=1
        )
        try:
            _parts, budget_report = context_budget.assemble_chapter_context(
                db, episode, settings=settings
            )
        except Exception:  # noqa: BLE001
            budget_report = None
        report["budget_report"] = budget_report
        draft = _save_draft(
            db, episode_id=episode.id, round_no=1, kind="upload",
            content=text, report=report,
        )
        db.flush()
        if report["passed"]:
            return _finish_episode(
                db, episode, status="passed", round_no=1, report=report
            )
        status, _draft, last_report = _normalize_loop(
            db,
            episode,
            starting_text=text,
            baseline_text=text,
            config=config,
            targets=targets,
            budget_report=budget_report,
            start_round=2,
            initial_feedback=_format_feedback(report, entities_for_checks(db, series.id)),
        )
        return _finish_episode(
            db, episode, status=status,
            round_no=(last_report or {}).get("round") or 2,
            report=last_report or report,
        )

    raise errors.invalid_request(f"未知生成模式：{mode}")


def confirm_episode_script(db: Session, episode_id: str) -> dict[str, Any]:
    """确认保存：仅 generation_status=passed 可确认；调用 submit_user_script 落版本。"""
    episode = db.get(SeriesEpisode, episode_id)
    if episode is None:
        raise errors.series_episode_not_found()
    series = db.get(Series, episode.series_id)
    if series is None:
        raise errors.series_not_found()
    if episode.generation_status == "confirmed":
        return {
            "episode_id": episode.id,
            "status": "skipped",
            "reason": "already_confirmed",
        }
    if episode.generation_status != "passed":
        raise errors.biz_error(
            code="series_script_not_checked",
            http=409,
            message=f"第 {episode.episode_number} 集剧本尚未通过代码检查，不能确认保存",
        )
    candidates = (
        db.query(SeriesScriptDraft)
        .filter(
            SeriesScriptDraft.episode_id == episode.id,
            SeriesScriptDraft.content.isnot(None),
            SeriesScriptDraft.content != "",
        )
        .order_by(SeriesScriptDraft.round.desc(), SeriesScriptDraft.created_at.desc())
        .all()
    )
    final_draft = next(
        (
            d for d in candidates
            if isinstance(d.check_report, dict) and d.check_report.get("passed")
        ),
        candidates[0] if candidates else None,
    )
    if final_draft is None or not (final_draft.content or "").strip():
        raise errors.invalid_request("找不到可确认的最终稿，请重新生成或手写检查")
    submission = script_submission_service.submit_user_script(
        db,
        series=series,
        episode=episode,
        content=final_draft.content or "",
        title=episode.chapter_title or episode.title,
        client_request_id=f"novel-{episode.id}-{final_draft.content_hash[:12]}"
        if final_draft.content_hash
        else None,
    )
    episode = db.get(SeriesEpisode, episode_id)
    episode.generation_status = "confirmed"
    episode.is_stale = False
    episode.stale_reason = None
    report = dict(episode.generation_report or {})
    report["final_draft_id"] = final_draft.id
    episode.generation_report = report
    episode.updated_at = _now()
    db.commit()
    return {
        "episode_id": episode.id,
        "status": "updated",
        "final_draft_id": final_draft.id,
        "series_script_version_id": submission.get("series_script_version_id"),
        "content_hash": submission.get("content_hash"),
        "submission": submission,
    }
