"""资产审核服务（Phase D D2）：页面、对话、批量三条入口的唯一写通道。

设计约束（见 docs/agent-runtime/plan/phase-d-agent-prompts.md）：
- 审核结论只能由人做出：本模块不对外提供"按规则自动通过"的能力；
- 审核字段挂在资产行上，一行就是一个版本：新版本行 review_status 天然为 NULL；
- 候选版本（validity == "candidate"）可以审核：approve 先走 regen_tools 的采纳逻辑，
  把候选变成 current 后再标记为 approved；reject / revise 只记录结论、不采纳；
- 全部写操作与调用方共享事务：本模块只 flush，不 commit。
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    Asset,
    AssetRef,
    AssetReviewLog,
    Character,
    Job,
    Project,
    Prop,
    Scene,
    Shot,
    ids,
)
from app.services import errors, regen_tools, review_policy
from app.services.assets_gate import media_file_exists
from app.services.workspace_event import write_workspace_event

# 只有这四类资产参与审核；其余类型（clip / audio / last_frame 等）审核字段恒为 NULL。
REVIEWABLE_TYPES = {"character", "scene", "prop", "keyframe"}

ACTION_TO_STATUS = {
    "approve": "approved",
    "reject": "rejected",
    "revise": "revision_required",
}
VALID_ACTIONS = set(ACTION_TO_STATUS)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def clear_review_fields(asset: Asset) -> None:
    """原地覆盖文件时调用：文件已变、审核结论失效，必须回到未审核状态。"""
    asset.review_status = None
    asset.reviewed_at = None
    asset.reviewer = None
    asset.review_comment = None
    asset.review_round = None
    asset.review_refs = None


def _validate_target(
    db: Session,
    *,
    project_id: str,
    asset_id: str,
    action: str,
    expected_version: int | None,
) -> Asset:
    asset = db.get(Asset, asset_id)
    if asset is None or asset.project_id != project_id:
        raise errors.AppError("asset_not_found", "资产不存在或不属于该项目", 404)
    if action not in VALID_ACTIONS:
        raise errors.AppError(
            "invalid_review_action",
            f"action 取值无效，允许值：{'、'.join(sorted(VALID_ACTIONS))}",
            422,
        )
    if asset.asset_type not in REVIEWABLE_TYPES:
        raise errors.AppError(
            "asset_type_not_reviewable",
            f"仅角色/场景/道具/分镜图参与人工审核，当前类型：{asset.asset_type}",
            422,
        )
    # 候选版本（validity == "candidate"，重新生成工作台产物）允许审核；
    # superseded / stale 是历史版本，审核它们没有意义。
    if asset.validity not in {"current", "candidate"}:
        raise errors.AppError(
            "review_target_not_current",
            f"只能审核当前生效版本或候选版本，当前状态：{asset.validity}",
            409,
        )
    if not media_file_exists(asset.file_path):
        raise errors.AppError("asset_file_missing", "资产文件不存在，无法审核", 409)
    if expected_version is not None and asset.version != expected_version:
        raise errors.AppError(
            "review_version_mismatch",
            f"资产版本已变化（提交 {expected_version}，当前 {asset.version}），请刷新后重试",
            409,
        )
    return asset


def _subject_ids(db: Session, asset: Asset) -> tuple[str | None, str | None]:
    """事件里的 entity_id / shot_id：优先用资产已记录的归属，历史行再反查。"""
    if asset.entity_id and asset.entity_type in REVIEWABLE_TYPES:
        return asset.entity_id, None
    if asset.asset_type == "character":
        row = (
            db.query(Character)
            .filter(Character.project_id == asset.project_id, Character.portrait_asset_id == asset.id)
            .first()
        )
        return (row.id if row else None), None
    if asset.asset_type == "scene":
        row = (
            db.query(Scene)
            .filter(Scene.project_id == asset.project_id, Scene.baseline_asset_id == asset.id)
            .first()
        )
        return (row.id if row else None), None
    if asset.asset_type == "prop":
        row = (
            db.query(Prop)
            .filter(Prop.project_id == asset.project_id, Prop.anchor_asset_id == asset.id)
            .first()
        )
        return (row.id if row else None), None
    job = db.get(Job, asset.source_job_id) if asset.source_job_id else None
    if job is not None and job.shot_id:
        return None, job.shot_id
    ref = db.query(AssetRef).filter(AssetRef.asset_id == asset.id).first()
    return None, (ref.shot_id if ref else None)


def _keyframe_shot_id(db: Session, asset: Asset) -> str | None:
    """分镜图所属镜头：优先按来源任务反查，其次按手动绑定引用兜底。"""
    if asset.source_job_id:
        job = db.get(Job, asset.source_job_id)
        if job is not None and job.shot_id:
            return job.shot_id
    ref = db.query(AssetRef).filter(AssetRef.asset_id == asset.id).first()
    return ref.shot_id if ref else None


def _keyframe_review_refs(db: Session, asset: Asset) -> dict:
    """分镜图审核通过时记录该镜头绑定的参考资产（D4）。

    引用资产若已被同项目同类型的当前版本替换（旧行 superseded），记录替换后的
    当前版本：用户在这种情况下重新审核通过，表示「接受现有分镜图」，
    过期状态应随之消除（见 Phase D D4 说明）。
    """
    shot_id = _keyframe_shot_id(db, asset)
    if not shot_id:
        return {"asset_ids": []}
    refs = db.query(AssetRef).filter(AssetRef.shot_id == shot_id).all()
    ref_ids = [r.asset_id for r in refs if r.asset_id]
    if not ref_ids:
        return {"asset_ids": []}
    # 批量预取引用资产与替换后的当前版本：一次 IN 查询替代逐条 db.get + 逐条
    # (project,type,name,current) 查询，审核分镜图时不再产生 N+1。
    rows = {a.id: a for a in db.query(Asset).filter(Asset.id.in_(ref_ids)).all()}
    stale = [a for a in rows.values() if (a.validity or "current") != "current"]
    current_by_key: dict[tuple[str, str, str], Asset] = {}
    if stale:
        candidates = (
            db.query(Asset)
            .filter(
                Asset.project_id.in_({a.project_id for a in stale}),
                Asset.asset_type.in_({a.asset_type for a in stale}),
                Asset.name.in_({a.name for a in stale}),
                Asset.validity == "current",
            )
            .all()
        )
        for row in candidates:
            key = (row.project_id, row.asset_type, row.name)
            prev = current_by_key.get(key)
            if prev is None or row.version > prev.version:
                current_by_key[key] = row
    asset_ids: set[str] = set()
    for ref_id in ref_ids:
        row = rows.get(ref_id)
        if row is None or (row.validity or "current") == "current":
            asset_ids.add(ref_id)
            continue
        replacement = current_by_key.get((row.project_id, row.asset_type, row.name))
        asset_ids.add(replacement.id if replacement is not None else ref_id)
    return {"asset_ids": sorted(asset_ids)}


def _next_review_round(db: Session, asset: Asset) -> int:
    current_max = (
        db.query(func.max(Asset.review_round))
        .filter(
            Asset.project_id == asset.project_id,
            Asset.asset_type == asset.asset_type,
            Asset.name == asset.name,
        )
        .scalar()
        or 0
    )
    return int(current_max) + 1


def _write_review_log(db: Session, asset: Asset, action: str) -> None:
    """追加一条审核历史（不 commit，与审核写入共享事务）。"""
    db.add(AssetReviewLog(
        id=ids.new_id("arl"),
        project_id=asset.project_id,
        asset_id=asset.id,
        asset_type=asset.asset_type,
        name=asset.name,
        version=asset.version,
        action=action,
        review_status=asset.review_status or "",
        reviewer=asset.reviewer,
        comment=asset.review_comment,
        review_round=asset.review_round,
        created_at=_now(),
    ))


def _snapshot(asset: Asset) -> dict:
    return {
        "asset_id": asset.id,
        "project_id": asset.project_id,
        "asset_type": asset.asset_type,
        "version": asset.version,
        "validity": asset.validity,
        "review_status": asset.review_status,
        "reviewed_at": asset.reviewed_at.isoformat() if asset.reviewed_at else None,
        "reviewer": asset.reviewer,
        "review_comment": asset.review_comment,
        "review_round": asset.review_round,
    }


def review_asset(
    db: Session,
    *,
    project_id: str,
    asset_id: str,
    action: str,
    comment: str | None = None,
    reviewer: str = "user",
    expected_version: int | None = None,
) -> Asset:
    """对单个资产行写入审核结论（不 commit）。失败抛业务错误。"""
    asset = _validate_target(
        db, project_id=project_id, asset_id=asset_id, action=action, expected_version=expected_version
    )
    new_status = ACTION_TO_STATUS[action]

    # 幂等：同一行重复提交同一结论，不改写时间、不重复发事件、不增加轮次。
    # 例外：分镜图重复通过时，若参考资产已被替换（review_refs 与当前引用不一致），
    # 必须刷新为新的参考列表，否则「保留现有分镜图并重新审核」无法消除过期状态。
    if asset.review_status == new_status and asset.reviewed_at is not None:
        if asset.asset_type == "keyframe" and new_status == "approved":
            refreshed = _keyframe_review_refs(db, asset)
            if refreshed != (asset.review_refs or {}):
                asset.review_refs = refreshed
                asset.reviewed_at = _now()
                asset.review_round = _next_review_round(db, asset)
                asset.reviewer = reviewer
                db.flush()
                _write_review_log(db, asset, action)
                db.flush()
        return asset

    if action == "approve" and asset.validity == "candidate":
        # 候选版本会被采纳为 current；不能自己改 validity，统一走采纳逻辑。
        regen_tools.adopt_candidate_in_session(db, project_id, asset.id)
        asset = db.get(Asset, asset_id)

    asset.review_status = new_status
    asset.reviewed_at = _now()
    asset.reviewer = reviewer
    asset.review_comment = comment
    asset.review_round = _next_review_round(db, asset)
    if asset.asset_type == "keyframe" and new_status == "approved":
        # 记录审核通过时该镜头绑定的参考资产，供 D4 判断"审核后参考资产被替换"。
        asset.review_refs = _keyframe_review_refs(db, asset)
    else:
        asset.review_refs = None

    # 审核历史只追加：先落日志，再发事件/推进步骤，保证审计轨迹与当前结论同事务
    _write_review_log(db, asset, action)

    entity_id, shot_id = _subject_ids(db, asset)
    write_workspace_event(
        db,
        "review.asset_updated",
        project_id=project_id,
        payload={
            "project_id": project_id,
            "asset_id": asset.id,
            "asset_type": asset.asset_type,
            "entity_id": entity_id,
            "shot_id": shot_id,
            "version": asset.version,
            "review_status": new_status,
            "reviewer": reviewer,
        },
    )
    mark_review_steps(db, project_id, [asset.id])
    db.flush()
    return asset


def review_assets(
    db: Session,
    *,
    project_id: str,
    items: list[dict],
    reviewer: str = "user",
) -> list[Asset]:
    """批量审核：先全部预校验，再逐条写入；任意一条失败则整批回滚（不产生部分结果）。"""
    if not items:
        raise errors.AppError("invalid_request", "items 不能为空", 422)
    # 预校验阶段不做任何写入，保证"要么全成、要么全不成"。
    # 收集全部失败项（asset_id + 原因）随错误返回，前端可逐项高亮，
    # 而不是只看到一句笼统的「整批已回滚」。
    failures: list[dict] = []
    for item in items:
        try:
            _validate_target(
                db,
                project_id=project_id,
                asset_id=item.get("asset_id", ""),
                action=item.get("action", ""),
                expected_version=item.get("expected_version"),
            )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            failures.append({
                "asset_id": item.get("asset_id"),
                "code": detail.get("code") or f"http_{exc.status_code}",
                "reason": detail.get("message") or str(exc.detail),
            })
    if failures:
        raise errors.AppError(
            "review_batch_failed",
            f"{len(failures)} 项资产预校验失败，整批已回滚",
            409,
            failures=failures,
        )
    results: list[Asset] = []
    try:
        for item in items:
            results.append(
                review_asset(
                    db,
                    project_id=project_id,
                    asset_id=item["asset_id"],
                    action=item["action"],
                    comment=item.get("comment"),
                    reviewer=reviewer,
                    expected_version=item.get("expected_version"),
                )
            )
    except Exception:
        db.rollback()
        raise
    return results


def _queue_item(db: Session, asset: Asset) -> dict:
    entity_id, shot_id = _subject_ids(db, asset)
    item = {
        "asset_id": asset.id,
        "asset_type": asset.asset_type,
        "name": asset.name,
        "version": asset.version,
        "file_path": asset.file_path,
        "thumb_path": asset.thumb_path,
        "review_status": asset.review_status,
        "review_comment": asset.review_comment,
        "review_round": asset.review_round,
        "entity_id": entity_id,
        "shot_id": shot_id,
    }
    if shot_id:
        shot = db.get(Shot, shot_id)
        if shot is not None:
            item["shot_number"] = getattr(shot, "shot_number", None) or getattr(shot, "seq", None)
            item["episode"] = getattr(shot, "episode", None)
    return item


def list_review_queue(db: Session, project_id: str, stage: str) -> dict:
    """待审核队列；对应开关关闭时返回空列表并标记 policy_off。"""
    if stage not in {"assets", "keyframes"}:
        raise errors.AppError("invalid_review_stage", "stage 取值必须是 assets 或 keyframes", 422)
    project = db.get(Project, project_id)
    if project is None:
        raise errors.AppError("project_not_found", "项目不存在", 404)
    policy = review_policy.get_review_policy(project)
    enabled = policy.asset_review if stage == "assets" else policy.keyframe_review
    if not enabled:
        return {"stage": stage, "policy_off": True, "items": []}

    q = db.query(Asset).filter(Asset.project_id == project_id, Asset.validity == "current")
    if stage == "assets":
        q = q.filter(Asset.asset_type.in_(sorted(REVIEWABLE_TYPES - {"keyframe"})))
    else:
        q = q.filter(Asset.asset_type == "keyframe")
    q = q.filter((Asset.review_status.is_(None)) | (Asset.review_status != "approved"))
    rows = q.order_by(Asset.id.desc()).all()
    return {"stage": stage, "policy_off": False, "items": [_queue_item(db, a) for a in rows]}


def mark_review_steps(
    db: Session, project_id: str, asset_ids: list[str] | None = None
) -> int:
    """D6：给该项目等待中的审核步骤打恢复标记（resume_reason="review_changed"）。

    只标记 status=waiting_approval、step_type=review_gate、且目标里包含本次审核
    资产的步骤；条件 UPDATE 保证幂等，不覆盖已有标记。返回标记数量。
    """
    from sqlalchemy import update

    from app.models.agent import AgentGoal, AgentPlan, AgentPlanStep

    goals = db.query(AgentGoal.id).filter(
        AgentGoal.project_id == project_id,
        AgentGoal.status == "active",
    )
    goal_ids = [g[0] for g in goals.all()]
    if not goal_ids:
        return 0
    plan_ids = [
        p[0]
        for p in db.query(AgentPlan.id).filter(AgentPlan.goal_id.in_(goal_ids)).all()
    ]
    if not plan_ids:
        return 0
    steps = (
        db.query(AgentPlanStep)
        .filter(
            AgentPlanStep.plan_id.in_(plan_ids),
            AgentPlanStep.step_type == "review_gate",
            AgentPlanStep.status == "waiting_approval",
            AgentPlanStep.resume_requested_at.is_(None),
        )
        .all()
    )
    _touched = {str(a) for a in (asset_ids or [])}
    marked = 0
    for step in steps:
        targets = (step.args or {}).get("review_targets") or []
        if not _touched:
            continue
        if not any(str(t.get("asset_id") or "") in _touched for t in targets):
            continue
        result = db.execute(
            update(AgentPlanStep)
            .where(
                AgentPlanStep.id == step.id,
                AgentPlanStep.resume_requested_at.is_(None),
            )
            .values(
                resume_requested_at=datetime.now(),
                resume_reason="review_changed",
            )
        )
        marked += int(result.rowcount or 0)
    db.flush()
    return marked
