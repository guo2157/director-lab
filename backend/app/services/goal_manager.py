"""Goal Manager：Agent 用户目标生命周期管理（Agent Runtime Phase 1）。

设计约束：
- 目标结构化：用户请求 → Goal（goal_id/project_id/session_id/constraints/
  success_criteria/status），不每次消息孤立创建
- 目标追踪：维护 Goal 生命周期，支持 active/paused/completed/failed/cancelled
- 目标复用：同一 session 下的活跃目标复用以避免碎片化
- 目标判定：检查 project/script/asset/review 状态判断 Goal 完成度
- 与 parent_agent.py 的 create_task_from_intent 衔接：Goal 创建后才建 Task
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.models.ids import agent_goal_id
from app.services.goal_spec import (
    GoalSpec,
    attach_goal_spec,
    compute_fingerprint,
    derive_target_stage,
    success_criteria_for,
)

# ── 常量 ──────────────────────────────────────────────────────────────

GOAL_STATUSES = {"active", "paused", "completed", "failed", "cancelled", "superseded"}
GOAL_TYPES = {"user_request", "system_continuation", "recovery"}

GOAL_TRANSITIONS: dict[str, set[str]] = {
    "active": {"paused", "completed", "failed", "cancelled", "superseded"},
    "paused": {"active", "completed", "failed", "cancelled"},
    # completed → superseded：同一会话里用户换了新目标时，旧的已完成目标标记为被取代
    # completed → active：同一会话同一意图再次请求时复用已完成目标（A8），
    # 完成事实记录在 constraints["completion_history"]。
    "completed": {"superseded", "active"},
    "failed": {"active"},
    "cancelled": set(),
    "superseded": set(),
}


# ── 数据类 ────────────────────────────────────────────────────────────

class Goal:
    """运行时目标对象（轻量容器，对齐 agent_goal 表结构）。"""

    def __init__(
        self,
        goal_id: str,
        session_id: str,
        description: str,
        *,
        project_id: str | None = None,
        goal_type: str = "user_request",
        constraints: dict | None = None,
        success_criteria: list | None = None,
        status: str = "active",
        fingerprint: str | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        agent_task_id: str | None = None,
        task_id: str | None = None,
        lifecycle_state: str | None = None,
        last_tick_at: datetime | None = None,
    ):
        self.goal_id = goal_id
        self.session_id = session_id
        self.project_id = project_id
        self.description = description
        self.goal_type = goal_type
        self.constraints = constraints or {}
        self.success_criteria = success_criteria or []
        self.status = status
        self.fingerprint = fingerprint
        self.created_at = created_at or datetime.now()
        self.updated_at = updated_at or datetime.now()
        self.agent_task_id = agent_task_id
        self.task_id = task_id
        self.lifecycle_state = lifecycle_state
        self.last_tick_at = last_tick_at

    def to_dict(self) -> dict:
        return {
            "goal_id": self.goal_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "description": self.description,
            "goal_type": self.goal_type,
            "constraints": self.constraints,
            "success_criteria": self.success_criteria,
            "status": self.status,
            "fingerprint": self.fingerprint,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "agent_task_id": self.agent_task_id,
            "task_id": self.task_id,
            "lifecycle_state": self.lifecycle_state,
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
        }


# ── Goal Manager ───────────────────────────────────────────────────────


def goal_id() -> str:
    """生成 Goal ID。"""
    return agent_goal_id()


def _row_to_goal(row) -> Goal:
    """SQLAlchemy 行对象 → Goal 数据类。"""
    return Goal(
        goal_id=row.id,
        session_id=row.session_id,
        project_id=row.project_id,
        description=row.description,
        goal_type=row.goal_type,
        constraints=row.constraints,
        success_criteria=row.success_criteria,
        status=row.status,
        fingerprint=getattr(row, "fingerprint", None),
        created_at=row.created_at,
        updated_at=row.updated_at,
        agent_task_id=getattr(row, "agent_task_id", None),
        task_id=getattr(row, "task_id", None),
        lifecycle_state=getattr(row, "lifecycle_state", None),
        last_tick_at=getattr(row, "last_tick_at", None),
    )


def _append_history(existing, description: str) -> dict:
    """把最新描述追加到 constraints["history"]，最多保留 10 条。"""
    constraints = dict(existing.constraints or {})
    history = list(constraints.get("history") or [])
    if not history or history[-1] != description:
        history.append(description)
    constraints["history"] = history[-10:]
    return constraints


def get_or_create_goal(
    db: Session,
    *,
    session_id: str,
    description: str,
    project_id: str | None = None,
    goal_type: str = "user_request",
    constraints: dict | None = None,
    success_criteria: list | None = None,
    target_stage: str | None = None,
    spec: GoalSpec | None = None,
) -> Goal:
    """获取或创建当前会话的活跃目标（A8 / P0-10：按指纹判定是否同一目标）。

    规则：
    - 同 session 存在 active 目标，且指纹（project_id + goal_type + target_stage + scope）相同
      → 复用：只更新 updated_at；**不覆盖 description**，最新描述追加到 constraints["history"]（最多 10 条）
    - 指纹不同 → 旧目标 status=superseded（终态），新建目标
    - project_id 不同自然导致指纹不同 → 新建目标

    Phase C C2：传入 spec 时指纹按规范化 GoalSpec 计算，并把 spec 写入
    constraints["goal_spec"]，success_criteria 由 spec 推导。
    """
    from app.models.agent import AgentGoal

    if spec is not None:
        constraints = attach_goal_spec(constraints, spec)
        if success_criteria is None:
            success_criteria = success_criteria_for(spec)
        stage = spec.target_stage
        fingerprint = compute_fingerprint(
            project_id=project_id,
            goal_type=goal_type or "user_request",
            spec=spec,
        )
    else:
        scope = ""
        if constraints:
            scope = str(constraints.get("scope") or "")
        stage = target_stage or derive_target_stage(description)
        fingerprint = compute_fingerprint(
            project_id=project_id,
            goal_type=goal_type or "user_request",
            target_stage=stage,
            scope=scope,
        )

    existing = db.scalars(
        select(AgentGoal).where(
            and_(AgentGoal.session_id == session_id, AgentGoal.status == "active")
        )
    ).first()

    if existing is None:
        # A10 与 A8 的衔接：目标全部完成后 status=completed（终态），
        # 但同一会话的同一意图再次请求时应当复用该目标并生成新的 Plan revision，
        # 而不是新开一个碎片化目标。因此把「最近一个 completed 且指纹相同」的目标重新激活。
        # 这是 Agent 自主决定（待用户复核），记录在 docs/DECISIONS.md。
        recent = db.scalars(
            select(AgentGoal)
            .where(
                and_(
                    AgentGoal.session_id == session_id,
                    AgentGoal.status == "completed",
                    AgentGoal.fingerprint == fingerprint,
                )
            )
            .order_by(AgentGoal.updated_at.desc())
            .limit(1)
        ).first()
        if recent is not None:
            # 同一意图再次请求：复用该目标并生成新的 Plan revision（A8）。
            # 目标需要回到 active 才能继续推进；完成事实先写入 completion_history，
            # 不会丢失（Phase F 指标按它统计完成次数）。
            constraints_history = dict(recent.constraints or {})
            completions = list(constraints_history.get("completion_history") or [])
            completions.append((recent.updated_at or datetime.now()).isoformat())
            constraints_history["completion_history"] = completions[-20:]
            recent.constraints = constraints_history
            if transition_goal_status(db, recent.id, "active"):
                existing = recent

    if existing is not None:
        existing_fp = getattr(existing, "fingerprint", None)
        if existing_fp is None:
            # 历史目标没有指纹：按当前描述推导一次并写入，避免把所有旧目标都判成「不同意图」
            existing_fp = compute_fingerprint(
                project_id=existing.project_id,
                goal_type=existing.goal_type or "user_request",
                target_stage=derive_target_stage(existing.description or ""),
                scope=str((existing.constraints or {}).get("scope") or ""),
            )
            existing.fingerprint = existing_fp

        if existing_fp == fingerprint:
            merged = _append_history(existing, description)
            if constraints:
                for key, value in constraints.items():
                    if key != "history":
                        merged[key] = value
            existing.constraints = merged
            if success_criteria is not None:
                existing.success_criteria = success_criteria
            existing.updated_at = datetime.now()
            db.flush()
            return _row_to_goal(existing)

        # 不同意图：旧目标 superseded（终态，不可再回到 active）
        existing.status = "superseded"
        existing.updated_at = datetime.now()
        db.flush()
    else:
        # 没有可复用的目标：把同会话里仍在进行（active/paused）的旧目标标记为 superseded，
        # 保证同一会话同时只有一个「当前目标」，避免碎片化。
        stale = db.scalars(
            select(AgentGoal).where(
                and_(
                    AgentGoal.session_id == session_id,
                    AgentGoal.status.in_(("active", "paused")),
                )
            )
        ).all()
        # 已完成但意图不同的目标也被新目标取代（A8：新目标替代旧目标 → superseded），
        # 但先把「曾经完成」的事实写入 completion_history，避免 Phase F 指标丢数据。
        completed_old = db.scalars(
            select(AgentGoal).where(
                and_(
                    AgentGoal.session_id == session_id,
                    AgentGoal.status == "completed",
                    AgentGoal.fingerprint.is_not(None),
                    AgentGoal.fingerprint != fingerprint,
                )
            )
        ).all()
        for row in list(stale) + list(completed_old):
            if row.status == "completed":
                row_constraints = dict(row.constraints or {})
                completions = list(row_constraints.get("completion_history") or [])
                completions.append((row.updated_at or datetime.now()).isoformat())
                row_constraints["completion_history"] = completions[-20:]
                row.constraints = row_constraints
            row.status = "superseded"
            row.updated_at = datetime.now()
        if stale or completed_old:
            db.flush()

    new_constraints = dict(constraints or {})
    new_constraints.setdefault("history", [description])
    g = AgentGoal(
        id=goal_id(),
        session_id=session_id,
        project_id=project_id,
        description=description,
        goal_type=goal_type,
        constraints=new_constraints,
        success_criteria=success_criteria or [],
        status="active",
        fingerprint=fingerprint,
    )
    db.add(g)
    db.flush()
    if spec is not None and spec.source == "llm":
        # C7：目标解析本身消耗一次 LLM 调用，计入目标预算账本
        from app.services.goal_budget import record_llm_call

        record_llm_call(db, g.id)
    return _row_to_goal(g)


def get_active_goal(db: Session, session_id: str) -> Goal | None:
    """获取指定会话的活跃目标。"""
    from app.models.agent import AgentGoal

    row = db.scalars(
        select(AgentGoal).where(
            and_(AgentGoal.session_id == session_id, AgentGoal.status == "active")
        )
    ).first()
    return _row_to_goal(row) if row else None


def get_goal_by_id(db: Session, goal_id_str: str) -> Goal | None:
    """按 ID 获取目标。"""
    from app.models.agent import AgentGoal

    row = db.get(AgentGoal, goal_id_str)
    return _row_to_goal(row) if row else None


def transition_goal_status(
    db: Session, goal_id_str: str, new_status: str, *, reason: str | None = None
) -> bool:
    """目标状态流转（状态机门禁）。返回是否流转成功。"""
    from app.models.agent import AgentGoal

    if new_status not in GOAL_STATUSES:
        return False

    row = db.get(AgentGoal, goal_id_str)
    if row is None:
        return False

    allowed = GOAL_TRANSITIONS.get(row.status, set())
    if new_status not in allowed:
        return False

    row.status = new_status
    row.updated_at = datetime.now()
    db.flush()
    return True


def complete_goal(db: Session, goal_id_str: str) -> bool:
    """标记目标为已完成。"""
    return transition_goal_status(db, goal_id_str, "completed")


def fail_goal(db: Session, goal_id_str: str) -> bool:
    """标记目标为失败。"""
    return transition_goal_status(db, goal_id_str, "failed")


def cancel_goal(db: Session, goal_id_str: str) -> bool:
    """取消目标。"""
    return transition_goal_status(db, goal_id_str, "cancelled")


def pause_goal(db: Session, goal_id_str: str) -> bool:
    """暂停目标（等待外部事件恢复）。"""
    return transition_goal_status(db, goal_id_str, "paused")


def resume_goal(db: Session, goal_id_str: str) -> bool:
    """恢复暂停的目标。"""
    return transition_goal_status(db, goal_id_str, "active")


def check_goal_completion(
    db: Session, goal_id_str: str
) -> dict:
    """检查目标完成度（基于关联 Plan/Task 状态）。

    返回 {"is_complete": bool, "progress": str, "blockers": [...]}
    """
    from app.models.agent import AgentGoal, AgentPlan

    row = db.get(AgentGoal, goal_id_str)
    if row is None:
        return {"is_complete": False, "progress": "unknown", "blockers": ["goal_not_found"]}

    # 查询关联 Plan（A10：按 revision 取最新，与 status 接口口径一致）
    plans = db.scalars(
        select(AgentPlan).where(AgentPlan.goal_id == goal_id_str).order_by(AgentPlan.revision.desc())
    ).all()

    if not plans:
        return {"is_complete": False, "progress": "no_plan", "blockers": []}

    latest_plan = plans[0]

    # A10：完成判定以步骤真实状态为准（不再只读 plan.status，那个字段以前从未被置位）
    from app.models.agent import AgentPlanStep
    from app.services.agent_runtime import _derive_loop_status

    steps = db.scalars(
        select(AgentPlanStep).where(AgentPlanStep.plan_id == latest_plan.id)
    ).all()
    if not steps:
        return {
            "is_complete": False,
            "progress": latest_plan.status,
            "blockers": [],
            "loop_status": "unknown",
        }

    step_dicts = [{"status": s.status} for s in steps]
    loop_status = _derive_loop_status(step_dicts)
    blockers: list[str] = []
    if loop_status == "failed":
        blockers.append("plan_execution_failed")
    elif loop_status == "partially_completed":
        blockers.append("partial_failure")

    is_complete = loop_status == "completed"
    progress = loop_status
    pending_stage = None
    # C8：目标级验证 —— 步骤全完成不等于目标完成，还需要整条阶段链路就绪
    if is_complete:
        from app.models.agent import AgentGoal
        from app.services.goal_spec import goal_spec_of
        from app.services.production_dag import stage_state

        row = db.get(AgentGoal, goal_id_str)
        project_id = getattr(row, "project_id", None) if row is not None else None
        spec = goal_spec_of(row) if row is not None else None
        # GoalSpec 只有一个目标阶段（complete_as_target 口径），就绪即目标达成
        stages = [spec.target_stage] if spec is not None else []
        if project_id and stages:
            for stage in stages:
                state = stage_state(db, project_id, stage)
                if state.done:
                    continue
                is_complete = False
                pending_stage = pending_stage or stage
                blockers.append(f"stage_not_ready:{stage}")
            if not is_complete:
                progress = "waiting_stage"

    return {
        "is_complete": is_complete,
        "progress": progress,
        "loop_status": loop_status,
        "blockers": blockers,
        "pending_stage": pending_stage,
        "plan_id": latest_plan.id,
        "revision": latest_plan.revision,
    }


def list_goals_by_project(db: Session, project_id: str) -> list[Goal]:
    """列出项目的所有目标（按时间倒序）。"""
    from app.models.agent import AgentGoal

    rows = db.scalars(
        select(AgentGoal)
        .where(AgentGoal.project_id == project_id)
        .order_by(AgentGoal.created_at.desc())
    ).all()
    return [_row_to_goal(r) for r in rows]


# ── C8/C9：完成回复的产物统计与版本复核提示 ─────────────────────────

_STAGE_SEQUENCE = (
    "script",
    "script_review",
    "parse",
    "parse_confirm",
    "assets",
    "keyframes",
    "clips",
    "audio",
    "compose",
    "export",
)


def artifact_counts(
    db: Session, project_id: str, target_stage: str | None = None
) -> list[dict]:
    """按目标阶段列出实际产物数量（完成回复用，只陈述数据库事实）。"""
    from app.services.assets_gate import evaluate_assets_gate
    from app.services.production_dag import stage_state

    limit = (
        _STAGE_SEQUENCE.index(target_stage)
        if target_stage in _STAGE_SEQUENCE
        else len(_STAGE_SEQUENCE) - 1
    )
    counts: list[dict] = []

    if limit >= _STAGE_SEQUENCE.index("assets"):
        gate = evaluate_assets_gate(db, project_id)
        for key, label in (("character", "角色"), ("scene", "场景"), ("prop", "道具")):
            item = gate.summary.get(key) or {}
            total = int(item.get("total") or 0)
            if total:
                counts.append(
                    {"label": label, "done": int(item.get("done") or 0), "total": total}
                )

    for stage, label in (("keyframes", "分镜图"), ("clips", "分镜视频")):
        if limit >= _STAGE_SEQUENCE.index(stage):
            state = stage_state(db, project_id, stage)
            if state.total:
                counts.append(
                    {"label": label, "done": state.done, "total": state.total}
                )

    for stage, label in (("compose", "成片"), ("export", "导出")):
        if limit >= _STAGE_SEQUENCE.index(stage):
            state = stage_state(db, project_id, stage)
            if state.total:
                counts.append(
                    {"label": label, "done": state.done, "total": state.total}
                )

    return counts


def review_notes(db: Session, project_id: str) -> list[str]:
    """已生成分镜图早于最新角色资产时，提示用户可能需要复核。"""
    from sqlalchemy import func

    from app.models import Asset

    latest = db.scalar(
        select(func.max(Asset.updated_at)).where(
            Asset.project_id == project_id,
            Asset.asset_type == "character",
            Asset.validity == "current",
        )
    )
    if latest is None:
        return []
    stale = db.scalar(
        select(func.count(Asset.id)).where(
            Asset.project_id == project_id,
            Asset.asset_type == "keyframe",
            Asset.validity == "current",
            Asset.updated_at < latest,
        )
    )
    if not stale:
        return []
    return [f"{int(stale)} 张已生成的分镜图早于最新角色资产，可能需要复核"]
