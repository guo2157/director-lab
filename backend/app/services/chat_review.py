"""对话内审核（Phase D D7）：Goal 停在 review_gate 等待时，允许用户直接在 /chat 答复。

设计约束（提示词 D7）：
1. 审核结论只能由人做出：本模块只把用户**明确的答复**应用到「上一条助手消息里
   展示给用户的那一版」资产行上，绝不推断、绝不批量默认通过；
2. 识别是确定性的：整体意图复用 review_confirmation.parse_confirmation_response，
   对象匹配只做名称 / 镜号的确定性匹配，不调用 LLM；
3. 任何不确定（整体意图不清、点名对象匹配不到或匹配到多个）→ 不写任何审核结论，
   只返回澄清问题；
4. 版本绑定：应用时逐条传 expected_version；展示之后该实体又产生了新版本的，
   跳过并提示，不把「通过第 3 版」扩大成「通过第 4 版」；
5. 不在等待审核时返回 None，调用方按原有 /chat 链路处理。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models import Asset, Scene, Shot
from app.models.agent import AgentMessage, AgentPlan, AgentPlanStep
from app.services import asset_review
from app.services.review_confirmation import parse_confirmation_response

# 用户明确表示「所有对象都通过」的表述（只作用于本步骤快照）
_ALL_RE = re.compile(r"都(?:可以|通过|行|没问题|同意)|全部(?:通过|可以|同意)|全通过|都过|全过")
# 用户点名要求重做的动作词
_REDO_RE = re.compile(r"重做|重画|重新生成|重新画|再来一版|换一版|换掉|重来")
REVIEWER_CHAT = "user:chat"


@dataclass
class ReviewApplyResult:
    """一次对话审核的结果（供 /chat 生成确定性回复）。"""

    applied: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    clarification: str | None = None
    # 本步骤是否还有未处理的待审核目标（用于回复措辞）
    remaining: int = 0

    @property
    def ok(self) -> bool:
        return not self.clarification and bool(self.applied)


def _latest_assistant_message(db: Session, session_id: str) -> AgentMessage | None:
    return db.query(AgentMessage).filter(
        AgentMessage.session_id == session_id,
        AgentMessage.role == "assistant",
    ).order_by(AgentMessage.seq.desc()).first()


def waiting_review_step(db: Session, goal_or_id: Any) -> AgentPlanStep | None:
    """当前 Goal 里处于 waiting_approval 的 review_gate 步骤（取最新计划里的那个）。

    参数可以是 Goal 对象或 goal_id 字符串（/chat 回复构造时只有 id）。
    """
    goal_id = (
        goal_or_id if isinstance(goal_or_id, str) else getattr(goal_or_id, "goal_id", None)
    )
    if not goal_id:
        return None
    plan = db.query(AgentPlan).filter(
        AgentPlan.goal_id == goal_id
    ).order_by(AgentPlan.revision.desc()).first()
    if plan is None:
        return None
    return db.query(AgentPlanStep).filter(
        AgentPlanStep.plan_id == plan.id,
        AgentPlanStep.step_type == "review_gate",
        AgentPlanStep.status == "waiting_approval",
    ).order_by(AgentPlanStep.step_index).first()


def _shown_versions(db: Session, session_id: str, step: AgentPlanStep) -> list[dict[str, Any]] | None:
    """上一条助手消息里展示给用户的审核目标（asset_id + version）。

    找不到展示记录时返回 None：调用方不得据此应用任何审核结论。
    """
    message = _latest_assistant_message(db, session_id)
    if message is None:
        return None
    payload = message.payload if isinstance(message.payload, dict) else {}
    review = payload.get("review") if isinstance(payload.get("review"), dict) else None
    if not review:
        return None
    if review.get("step_id") and review.get("step_id") != step.id:
        return None
    targets = review.get("targets")
    if not isinstance(targets, list) or not targets:
        return None
    return [t for t in targets if isinstance(t, dict) and t.get("asset_id")]


def build_review_payload(db: Session, step: AgentPlanStep) -> dict[str, Any]:
    """构造助手消息里展示的审核目标（asset_id + version 快照）。"""
    from app.models.agent import AgentPlan as _Plan

    plan = db.get(_Plan, step.plan_id) if step.plan_id else None
    args = step.args if isinstance(step.args, dict) else {}
    targets: list[dict[str, Any]] = []
    for target in args.get("review_targets") or []:
        asset_id = target.get("asset_id")
        if not asset_id:
            continue
        row = db.get(Asset, asset_id)
        targets.append(
            {
                "asset_id": asset_id,
                "version": row.version if row is not None else target.get("version"),
                "name": target.get("name") or (row.name if row is not None else None),
                "asset_type": target.get("asset_type") or (row.asset_type if row is not None else None),
                "entity_id": target.get("entity_id"),
                "shot_id": target.get("shot_id"),
                "review_status": row.review_status if row is not None else None,
            }
        )
    return {
        "step_id": step.id,
        "plan_id": plan.id if plan is not None else None,
        "stage": args.get("stage"),
        "targets": targets,
    }


def render_review_reply(payload: dict[str, Any]) -> str:
    """等待审核时给用户的确定性说明（列出待审对象与审核入口）。"""
    targets = payload.get("targets") or []
    names = "、".join(
        f"{t.get('name') or t.get('asset_id')}（v{t.get('version')}）" for t in targets[:10]
    )
    stage = payload.get("stage") or ""
    where = "资产库" if stage == "assets" else "分镜看板"
    tail = " 等" if len(targets) > 10 else ""
    return (
        f"已生成 {len(targets)} 项待审核对象：{names}{tail}。"
        f"请在{where}逐条审核，或直接在这里告诉我（例如「都通过」「角色A 重做，其他可以」）。"
    )


def _shot_aliases(db: Session, project_id: str, shot: Shot) -> set[str]:
    """镜头的确定性别名：「第 3 镜」「3 镜」「第 1 集第 3 镜」等。"""
    aliases = {shot.id, f"第 {shot.seq} 镜", f"第{shot.seq}镜", f"{shot.seq} 镜", f"{shot.seq}镜"}
    scene = db.get(Scene, shot.scene_id)
    if scene is not None:
        aliases |= {
            f"第 {shot.episode} 集第 {shot.seq} 镜",
            f"第{shot.episode}集第{shot.seq}镜",
        }
    return {a for a in aliases if a}


def _match_targets(db: Session, project_id: str, text: str, targets: list[dict[str, Any]]) -> tuple[list[dict], str | None]:
    """把用户点名的对象映射到展示过的审核目标（确定性匹配）。

    返回 (matched, None) 或 ([], 澄清文案)。匹配到多个对象（名称重叠 / 镜号歧义）视为不确定。
    """
    matched: list[dict] = []
    ambiguous: list[str] = []
    for target in targets:
        aliases: set[str] = set()
        name = str(target.get("name") or "")
        if name:
            aliases.add(name)
        if target.get("shot_id"):
            shot = db.get(Shot, target["shot_id"])
            if shot is not None:
                aliases |= _shot_aliases(db, project_id, shot)
        hit = any(alias and alias in text for alias in aliases)
        if hit:
            matched.append(target)
    if not matched:
        return [], "我没有在刚才展示的审核项里认出你点名的对象，请说清楚是哪一个（可以直接说名称或「第 N 镜」）。"
    if len(matched) > 1 and len({t.get("name") for t in matched}) == 1:
        ambiguous.append(str(matched[0].get("name")))
    if ambiguous:
        return [], f"「{ambiguous[0]}」在展示的审核项里对应多条，无法确定要处理哪一条，请说明具体版本。"
    return matched, None


def _apply(
    db: Session,
    *,
    project_id: str,
    targets: list[dict[str, Any]],
    action: str,
    comment: str | None,
    result: ReviewApplyResult,
) -> None:
    """逐条写入审核结论；版本不一致的跳过并记录。"""
    for target in targets:
        asset_id = target.get("asset_id")
        expected = target.get("version")
        try:
            asset_review.review_asset(
                db,
                project_id=project_id,
                asset_id=asset_id,
                action=action,
                comment=comment,
                reviewer=REVIEWER_CHAT,
                expected_version=expected,
            )
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            result.skipped.append(
                {
                    "asset_id": asset_id,
                    "name": target.get("name"),
                    "version": expected,
                    "reason": detail.get("code") or "review_failed",
                    "message": detail.get("message") or str(exc.detail),
                }
            )
            continue
        result.applied.append(
            {
                "asset_id": asset_id,
                "name": target.get("name"),
                "version": expected,
                "action": action,
            }
        )


def handle_review_reply(
    db: Session,
    *,
    session_id: str,
    goal: Any,
    content: str,
) -> ReviewApplyResult | None:
    """尝试把用户消息当作对当前审核步骤的答复。

    返回 None 表示「不是审核答复 / 当前不在等待审核」，调用方按原链路处理。
    """
    if goal is None or not getattr(goal, "project_id", None):
        return None
    step = waiting_review_step(db, goal)
    if step is None:
        return None
    shown = _shown_versions(db, session_id, step)
    if not shown:
        # 没有展示记录就不能确定用户看到的是哪一版 → 只澄清，不写任何结论
        return ReviewApplyResult(
            clarification="我这边没有找到刚才展示给你的审核版本，请在资产库或分镜看板里直接审核，避免审错版本。",
            remaining=len((step.args or {}).get("review_targets") or []),
        )

    text = (content or "").strip()
    parsed = parse_confirmation_response(text)
    resolution = parsed.get("resolution")
    result = ReviewApplyResult(remaining=len(shown))

    # 明确的重做诉求优先：「第 3 镜和第 5 镜重画」即使是肯定句式也要按重做处理
    redo_requested = bool(_REDO_RE.search(text))
    all_requested = bool(_ALL_RE.search(text))

    if redo_requested:
        named, problem = _match_targets(db, goal.project_id, text, shown)
        if problem:
            result.clarification = problem
            return result
        if all_requested:
            # 「都重做」：作用于全部展示项
            named = shown
        comment = parsed.get("revision_request") or text
        _apply(
            db,
            project_id=goal.project_id,
            targets=named,
            action="revise",
            comment=comment,
            result=result,
        )
        return result

    if all_requested:
        _apply(
            db,
            project_id=goal.project_id,
            targets=shown,
            action="approve",
            comment=None,
            result=result,
        )
        return result

    if resolution == "unclear":
        # 整体意图不清：不写任何结论（避免把「可以」误当审核通过）
        return None

    named, problem = _match_targets(db, goal.project_id, text, shown)
    if problem:
        result.clarification = problem
        return result

    action = {"approve": "approve", "reject": "reject", "revise": "revise"}.get(resolution)
    if action is None:
        # defer：只记录「暂缓」，不改审核结论
        result.clarification = "好的，先不审核。需要时再告诉我「都通过」或点名某个对象重做。"
        return result
    comment = parsed.get("revision_request") if action != "approve" else None
    if action != "approve" and not comment:
        comment = text
    _apply(
        db,
        project_id=goal.project_id,
        targets=named,
        action=action,
        comment=comment,
        result=result,
    )
    return result


def render_apply_reply(result: ReviewApplyResult) -> str:
    """把应用结果渲染成确定性回复。"""
    if result.clarification:
        return result.clarification
    parts: list[str] = []
    approved = [a for a in result.applied if a["action"] == "approve"]
    rejected = [a for a in result.applied if a["action"] != "approve"]
    if approved:
        parts.append(
            "已通过：" + "、".join(f"{a['name']}（v{a['version']}）" for a in approved[:10])
        )
    if rejected:
        parts.append(
            "已标记需重做："
            + "、".join(f"{a['name']}（v{a['version']}）" for a in rejected[:10])
        )
    if result.skipped:
        parts.append(
            "以下项已产生新版本，未按旧版本审核（请重新确认）："
            + "、".join(
                f"{s['name']}（展示 v{s['version']}）" for s in result.skipped[:10]
            )
        )
    if not parts:
        return "没有可应用的审核结论。"
    tail = "。"
    if result.remaining > len(result.applied) + len(result.skipped):
        tail = "；其余项仍在等待审核。"
    return "；".join(parts) + tail