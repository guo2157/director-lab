"""RS1 统一挂起事项登记与仲裁（适配层，不新建表）。

把会话内 4 类挂起事项统一成 `PendingItem`：
- confirmation：`AgentConfirmation`（短剧 / 音乐 / MV 的待确认卡，复用 `pending_resolver`）
- review_gate：Goal 停在 `waiting_approval` 的 review_gate 步骤
- video_workflow：`AgentSession.workflow_state` 中的视频制作阶段
- music_stage：`music_state` 中的音乐阶段，或进行中的 `music_lyrics` 任务

本模块只做只读枚举、去重与委托：resolve / cancel 全部交给既有处理器，
不在这里重写裁决规则，也不直接 `db.commit()`（枚举默认 `commit=False`）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.services.chat.domain_router import (
    DOMAIN_DRAMA,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_SING,
    DOMAIN_TALKING,
)

# 通用取消判定复用 `video_workflow.is_cancel_request`（与 CANCEL_RE 同口径，
# 并排除「取消第3镜的生成」这类带对象锚点的说法）。
# 这里只额外识别「取消全部 / 全部取消」这一种多挂起项批量确认。
CANCEL_ALL_RE = re.compile(
    r"(?:全部|全都|所有|都).{0,4}取消|取消.{0,4}(?:全部|全都|所有|都)|全取消"
)

_MUSIC_STAGE_LABELS = {
    "lyrics_review": "歌词确认阶段",
    "params": "歌曲参数确认阶段",
}

_PENDING_LABELS = {
    "script": "剧本",
    "music_lyrics": "歌词",
    "music_params": "歌曲参数",
    "music_overwrite": "歌曲覆盖",
    "mv_params": "MV 参数",
    "mv_overwrite": "MV 覆盖",
    "mv_keyframes": "MV 关键帧",
    "mv_chain_offer": "MV 串联",
    "voice_clone": "克隆音色",
    "voice_custom": "系统音色绑定",
    "talking_params": "口播参数",
    "talking_review": "口播母版",
    "sing_params": "唱歌视频参数",
    "sing_review": "唱歌关键帧",
}


def pending_ttl_hours(ttl_hours: float | None = None) -> float:
    """挂起事项有效期（小时），读 `agent_pending_ttl_hours`，默认 24。"""
    if ttl_hours is not None:
        value = ttl_hours
    else:
        from app.core.config import get_settings

        value = getattr(get_settings(), "agent_pending_ttl_hours", 24.0)
    try:
        hours = float(value)
    except (TypeError, ValueError):
        return 24.0
    return hours if hours > 0 else 24.0


def _parse_ts(value) -> datetime | None:
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, str) and value.strip():
        try:
            ts = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if ts.tzinfo is not None:
        ts = ts.replace(tzinfo=None)
    return ts


def state_is_stale(state: dict | None, *, now: datetime | None = None, ttl_hours: float | None = None) -> bool:
    """视频 / 音乐挂起状态是否已超过 TTL（无时间戳的历史数据视为未过期）。"""
    if not isinstance(state, dict):
        return False
    ts = _parse_ts(state.get("_updated_at"))
    if ts is None:
        return False
    current = now or datetime.now()
    if current.tzinfo is not None:
        current = current.replace(tzinfo=None)
    return (current - ts).total_seconds() > pending_ttl_hours(ttl_hours) * 3600


def confirmation_label(confirmation) -> str:
    """确认卡的人类可读标签（与 agent._pending_label 同口径）。"""
    target_type = getattr(confirmation, "target_type", None) or ""
    version = getattr(confirmation, "target_version", None)
    if target_type == "script":
        return "剧本草稿" if version is None else f"剧本第 {version} 版"
    base = _PENDING_LABELS.get(target_type, "对象")
    return f"{base}草稿" if version is None else f"{base}第 {version} 版"


@dataclass(frozen=True)
class PendingItem:
    id: str
    kind: str
    domain: str
    label: str
    question: str
    expects: tuple[str, ...]
    answerable: bool
    created_at: datetime
    expires_at: datetime | None = None
    priority: int = 100
    provider: str = ""
    ref: dict = field(default_factory=dict, compare=False)


class _ResolveResult:
    """轻量结果容器，字段与 pending_resolver.ResolveResult 保持一致。"""

    def __init__(self, reply: str, payload: dict | None = None):
        self.reply = reply
        self.payload = dict(payload or {})


class _Provider:
    name = ""
    kind = ""

    def list(self, db, session, session_id: str, *, now=None, ttl_hours=None, commit: bool = False) -> list[PendingItem]:
        raise NotImplementedError

    def resolve(self, db, session, item: PendingItem, text: str, *, parsed=None, action=None, comment=None, user_response=None, matched_by="pending_registry"):
        raise NotImplementedError

    def cancel(self, db, session, item: PendingItem):
        raise NotImplementedError


class ConfirmationProvider(_Provider):
    """待确认卡（drama / music / mv），裁决复用 pending_resolver.apply。"""

    name = "confirmation"
    kind = "confirmation"

    def list(self, db, session, session_id: str, *, now=None, ttl_hours=None, commit: bool = False) -> list[PendingItem]:
        from app.services import review_confirmation as rc

        cards = rc.list_pending_all(db, session_id, commit=commit)
        ttl = pending_ttl_hours(ttl_hours)
        items: list[PendingItem] = []
        for card in cards:
            domain = rc.domain_of(card)
            if domain not in (
                DOMAIN_DRAMA,
                DOMAIN_MUSIC,
                DOMAIN_MV,
                DOMAIN_TALKING,
                DOMAIN_SING,
            ):
                continue
            created = getattr(card, "created_at", None) or now or datetime.now()
            # 过期沿用 expire_stale_pending：只对短剧卡生效（音乐 / MV 卡不参与过期）
            expires_at = created + timedelta(hours=ttl) if domain == DOMAIN_DRAMA else None
            items.append(
                PendingItem(
                    id=f"conf:{card.id}",
                    kind=self.kind,
                    domain=domain,
                    label=confirmation_label(card),
                    question=getattr(card, "question", None) or "",
                    expects=("approve", "reject", "revise", "defer", "cancel"),
                    answerable=True,
                    created_at=created,
                    expires_at=expires_at,
                    priority=50,
                    provider=self.name,
                    ref={
                        "confirmation_id": card.id,
                        "target_type": getattr(card, "target_type", None),
                        "target_version": getattr(card, "target_version", None),
                    },
                )
            )
        return items

    def _card(self, db, item: PendingItem):
        from app.models import AgentConfirmation
        from app.services import review_confirmation as rc

        card = db.get(AgentConfirmation, item.ref.get("confirmation_id"))
        if card is None or card.status != rc.STATUS_PENDING:
            return None
        return card

    def resolve(self, db, session, item: PendingItem, text: str, *, parsed=None, action=None, comment=None, user_response=None, matched_by="pending_registry"):
        from app.services import review_confirmation as rc
        from app.services.chat.pending_resolver import pending_resolver, strip_target_reference

        card = self._card(db, item)
        if card is None:
            return None
        if action is None:
            effective = strip_target_reference(text or "", card)
            parsed = parsed or rc.parse_confirmation_response(effective)
            resolution = parsed.get("resolution")
            if resolution in (None, "unclear"):
                return None
            action = resolution
            comment = parsed.get("revision_request")
        return pending_resolver.apply(
            db,
            session,
            card,
            action=action,
            comment=comment,
            user_response=user_response if user_response is not None else text,
            matched_by=matched_by,
        )

    def cancel(self, db, session, item: PendingItem):
        from app.services import video_workflow as vw
        from app.services.chat.pending_resolver import pending_resolver

        card = self._card(db, item)
        if card is None:
            return None
        result = pending_resolver.apply(
            db,
            session,
            card,
            action="cancel",
            comment=None,
            user_response="取消",
            matched_by="pending_cancel",
        )
        # 剧本确认卡取消后同步收口剧本草稿阶段，避免旧阶段吞掉下一轮新请求
        if getattr(card, "target_type", None) == "script":
            state = vw.get_workflow_state(session)
            if state.get("stage") in (vw.STAGE_SCRIPT_DRAFT, vw.STAGE_WAIT_REVISION):
                vw.set_workflow_state(db, session, {})
        return result


class ReviewGateProvider(_Provider):
    """对话内审核门禁（Goal 停在 review_gate waiting_approval）。"""

    name = "review_gate"
    kind = "review_gate"

    def list(self, db, session, session_id: str, *, now=None, ttl_hours=None, commit: bool = False) -> list[PendingItem]:
        from app.services import chat_review, goal_manager

        goal = goal_manager.get_active_goal(db, session_id)
        if goal is None:
            return []
        step = chat_review.waiting_review_step(db, goal)
        if step is None:
            return []
        args = step.args if isinstance(step.args, dict) else {}
        stage = args.get("stage") or "资产审核"
        created = getattr(step, "created_at", None) or getattr(goal, "updated_at", None) or now or datetime.now()
        return [
            PendingItem(
                id=f"goal:{goal.goal_id}",
                kind=self.kind,
                domain=DOMAIN_DRAMA,
                label=f"资产审核（{stage}）",
                question="有等待审核的资产，请确认通过、驳回或修改。",
                expects=("approve", "reject", "revise", "defer", "cancel"),
                answerable=True,
                created_at=created,
                expires_at=None,
                priority=60,
                provider=self.name,
                ref={"goal_id": goal.goal_id, "step_id": step.id, "project_id": goal.project_id},
            )
        ]

    def resolve(self, db, session, item: PendingItem, text: str, *, parsed=None, action=None, comment=None, user_response=None, matched_by="pending_registry"):
        from app.api.v1 import agent as agent_mod

        reply, payload = agent_mod._handle_chat_review(db, session, session.id, text)
        if reply is None:
            return None
        return _ResolveResult(reply, payload or {})

    def cancel(self, db, session, item: PendingItem):
        from app.services import goal_manager

        goal_id = item.ref.get("goal_id")
        cancelled = goal_manager.cancel_goal(db, goal_id) if goal_id else False
        reply = (
            "好的，已取消当前审核目标，不会继续执行后续审核步骤。"
            if cancelled
            else "当前没有可取消的审核目标。"
        )
        return _ResolveResult(
            reply,
            {"route_action": "review_gate_cancelled", "domain": DOMAIN_DRAMA, "goal_id": goal_id, "cancelled": bool(cancelled)},
        )


class VideoWorkflowProvider(_Provider):
    """视频制作工作流挂起阶段（session.workflow_state）。"""

    name = "video_workflow"
    kind = "video_workflow"

    def list(self, db, session, session_id: str, *, now=None, ttl_hours=None, commit: bool = False) -> list[PendingItem]:
        from app.services import video_workflow as vw

        state = vw.get_workflow_state(session)
        stage = state.get("stage") or vw.STAGE_IDLE
        if stage not in vw.ACTIVE_STAGES:
            return []
        # 过期项不登记：交由 _handle_video_workflow 的过期分支清空状态并说明
        if state_is_stale(state, now=now, ttl_hours=ttl_hours):
            return []
        ttl = pending_ttl_hours(ttl_hours)
        created = vw.state_updated_at(state) or now or datetime.now()
        answerable = stage not in vw.UNANSWERABLE_STAGES
        questions = {
            vw.STAGE_ASK_STYLE: "请选择风格与画幅",
            vw.STAGE_ASK_SOURCE: "请选择剧本来源（自己输入或联网搜索）",
            vw.STAGE_WAIT_USER_SCRIPT: "等待输入剧本内容",
            vw.STAGE_SCRIPT_DRAFT: "请确认剧本草稿是否可以",
            vw.STAGE_WAIT_REVISION: "请补充剧本修改意见",
            vw.STAGE_SCRIPT_GENERATING: "剧本正在生成，完成后会给出确认卡",
        }
        return [
            PendingItem(
                id=f"vwf:{session_id}",
                kind=self.kind,
                domain=DOMAIN_DRAMA,
                label=state.get("project_name") or "视频制作流程",
                question=questions.get(stage, ""),
                expects=("cancel",) if not answerable else ("answer", "select", "cancel"),
                answerable=answerable,
                created_at=created,
                expires_at=created + timedelta(hours=ttl),
                priority=40,
                provider=self.name,
                ref={
                    "stage": stage,
                    "project_id": state.get("project_id"),
                    "project_name": state.get("project_name"),
                },
            )
        ]

    def resolve(self, db, session, item: PendingItem, text: str, *, parsed=None, action=None, comment=None, user_response=None, matched_by="pending_registry"):
        from app.api.v1 import agent as agent_mod

        reply, payload = agent_mod._handle_video_workflow(
            db, session, text, defer_pending_hint=True
        )
        if reply is None:
            return None
        return _ResolveResult(reply, payload or {})

    def cancel(self, db, session, item: PendingItem):
        from app.services import video_workflow as vw
        from app.services.chat.async_steps import (
            VIDEO_SCRIPT_JOB_TYPES,
            cancel_session_jobs,
        )

        name = item.ref.get("project_name") or "当前制作流程"
        stage = item.ref.get("stage")
        # RS5：取消挂起项时一并终止会话内异步剧本 Job（幂等）
        cancel_session_jobs(db, session, kinds=VIDEO_SCRIPT_JOB_TYPES)
        vw.set_workflow_state(db, session, {}, commit=False)
        return _ResolveResult(
            f"已退出『{name}』的制作流程，项目与已保存内容都保留。需要重新开始时，直接说『生成XX的视频』。",
            {"workflow": "cancelled", "former_stage": stage},
        )


class MusicStageProvider(_Provider):
    """音乐阶段挂起（music_state 或进行中的 music_lyrics 任务）。"""

    name = "music_stage"
    kind = "music_stage"

    @staticmethod
    def _running_task(db, session_id: str):
        from app.models import Task

        return (
            db.query(Task)
            .filter(
                Task.session_id == session_id,
                Task.task_type == "music_lyrics",
                Task.status.in_(("queued", "running")),
            )
            .order_by(Task.created_at.desc())
            .first()
        )

    def list(self, db, session, session_id: str, *, now=None, ttl_hours=None, commit: bool = False) -> list[PendingItem]:
        from app.services.chat import music_handler as mh

        running = self._running_task(db, session_id)
        if running is not None:
            created = getattr(running, "created_at", None) or now or datetime.now()
            return [
                PendingItem(
                    id=f"music:{session_id}",
                    kind=self.kind,
                    domain=DOMAIN_MUSIC,
                    label="歌词创作",
                    question="歌词正在创作中，完成后会把歌词发到对话里确认。",
                    expects=("cancel",),
                    answerable=False,
                    created_at=created,
                    expires_at=None,
                    priority=45,
                    provider=self.name,
                    ref={"running_task_id": running.id, "stage": mh.STAGE_IDLE},
                )
            ]

        state = mh.get_music_state(session)
        stage = state.get("stage") or mh.STAGE_IDLE
        if stage not in _MUSIC_STAGE_LABELS:
            return []
        # 过期项不登记：交由 MusicSongHandler 的过期分支清空状态并说明
        if state_is_stale(state, now=now, ttl_hours=ttl_hours):
            return []
        ttl = pending_ttl_hours(ttl_hours)
        ts = _parse_ts(state.get("_updated_at")) or now or datetime.now()
        return [
            PendingItem(
                id=f"music:{session_id}",
                kind=self.kind,
                domain=DOMAIN_MUSIC,
                label=_MUSIC_STAGE_LABELS[stage],
                question="等待用户确认当前音乐内容",
                expects=("approve", "reject", "revise", "defer", "cancel"),
                answerable=True,
                created_at=ts,
                expires_at=ts + timedelta(hours=ttl),
                priority=45,
                provider=self.name,
                ref={"stage": stage},
            )
        ]

    def resolve(self, db, session, item: PendingItem, text: str, *, parsed=None, action=None, comment=None, user_response=None, matched_by="pending_registry"):
        from app.services.chat.context import ChatContext
        from app.services.chat.music_handler import MusicSongHandler

        if item.ref.get("running_task_id"):
            return None
        ctx = ChatContext(
            db=db,
            session=session,
            session_id=session.id,
            content=text,
            user_msg=None,
        )
        result = MusicSongHandler().handle(ctx)
        if result is None:
            return None
        return _ResolveResult(result.reply or "", result.payload or {})

    def cancel(self, db, session, item: PendingItem):
        from app.services import task_orchestrator as orch
        from app.services.chat import music_handler as mh

        running = self._running_task(db, session.id)
        if running is not None:
            from app.services.chat.async_steps import cancel_session_jobs

            orch.cancel_task(db, running, reason="用户取消")
            # RS5：写歌词 Job 与统一 Task 一并取消
            cancel_session_jobs(db, session, kinds=("chat.music_lyrics",))
            mh.cancel_pending_lyrics_confirmations(db, session.id)
            mh.set_music_state(db, session, {"stage": mh.STAGE_IDLE})
            return _ResolveResult(
                "好的，已取消当前的写歌词任务。想写别的主题随时告诉我。",
                {"route_action": "music_lyrics_cancelled", "domain": DOMAIN_MUSIC},
            )
        mh.set_music_state(db, session, {"stage": mh.STAGE_IDLE})
        return _ResolveResult(
            "好的，已取消当前音乐阶段，不会继续提交生成。需要重新开始时告诉我主题或歌词即可。",
            {"route_action": "music_stage_cancelled", "domain": DOMAIN_MUSIC, "music_stage": mh.STAGE_IDLE},
        )


class PendingRegistry:
    """会话挂起事项统一登记与仲裁（只读枚举 + 委托既有处理器）。"""

    def __init__(self, providers: tuple[_Provider, ...] | None = None):
        self.providers = tuple(
            providers
            or (
                ConfirmationProvider(),
                ReviewGateProvider(),
                VideoWorkflowProvider(),
                MusicStageProvider(),
            )
        )
        self._by_name = {provider.name: provider for provider in self.providers}

    def list(
        self,
        db,
        session_id: str,
        *,
        session=None,
        domain: str | None = None,
        now=None,
        ttl_hours=None,
        commit: bool = False,
    ) -> list[PendingItem]:
        if session is None:
            from app.models import AgentSession

            session = db.get(AgentSession, session_id)
        if session is None:
            return []
        sid = session_id or session.id
        items: list[PendingItem] = []
        for provider in self.providers:
            try:
                found = provider.list(
                    db,
                    session,
                    sid,
                    now=now,
                    ttl_hours=ttl_hours,
                    commit=commit,
                )
            except Exception:
                # 适配层读取失败不得打断主对话
                found = []
            items.extend(found or [])
        if domain is not None:
            items = [item for item in items if item.domain == domain]
        return self._dedupe(items)

    # 兼容计划文档中的 `PendingRegistry.items(...)` 命名
    def items(self, db, session_id: str, **kwargs) -> list[PendingItem]:
        return self.list(db, session_id, **kwargs)

    @staticmethod
    def _dedupe(items: list[PendingItem]) -> list[PendingItem]:
        """同域 confirmation 卡与同域阶段 / 任务合并计数（避免同一件事算两项）。

        - 音乐域：有确认卡且无运行中的写歌词任务时，丢弃 music_stage 项（卡与阶段算 1 项）；
          有运行中的写歌词任务时，优先保留 music_stage（取消任务 + 清卡 + 回 idle）。
        - 短剧域：有剧本确认卡时，丢弃同域 video_workflow 项（script_draft 阶段与确认卡算 1 项）。
        """
        drama_conf = any(i.domain == DOMAIN_DRAMA and i.kind == "confirmation" for i in items)
        music_conf = any(i.domain == DOMAIN_MUSIC and i.kind == "confirmation" for i in items)
        music_has_task = any(
            i.domain == DOMAIN_MUSIC and i.kind == "music_stage" and i.ref.get("running_task_id")
            for i in items
        )
        kept: list[PendingItem] = []
        for item in items:
            if item.domain == DOMAIN_DRAMA and item.kind == "video_workflow" and drama_conf:
                continue
            if item.domain == DOMAIN_MUSIC and item.kind == "music_stage" and music_conf and not music_has_task:
                continue
            if item.domain == DOMAIN_MUSIC and item.kind == "confirmation" and music_has_task:
                continue
            kept.append(item)
        return kept

    def get(self, db, session_id: str, item_id: str, **kwargs) -> PendingItem | None:
        for item in self.list(db, session_id, **kwargs):
            if item.id == item_id:
                return item
        return None

    def resolve(self, db, session, session_id: str, item: PendingItem, text: str, *, parsed=None, action=None, comment=None, matched_by="pending_registry"):
        provider = self._by_name.get(item.provider)
        if provider is None:
            return None
        return provider.resolve(
            db,
            session,
            item,
            text,
            parsed=parsed,
            action=action,
            comment=comment,
            user_response=text,
            matched_by=matched_by,
        )

    def cancel(self, db, session, session_id: str, item: PendingItem, text: str = "取消"):
        provider = self._by_name.get(item.provider)
        if provider is None:
            return None
        return provider.cancel(db, session, item)

    def cancel_all(self, db, session, session_id: str, items: list[PendingItem]):
        results = []
        for item in items:
            result = self.cancel(db, session, session_id, item)
            if result is not None:
                results.append((item, result))
        lines = ["好的，已取消全部挂起事项："]
        cancelled_ids: list[str] = []
        payloads: list[dict] = []
        for item, result in results:
            lines.append(f"- {item.label}：{result.reply}")
            cancelled_ids.append(item.id)
            payloads.append(dict(result.payload or {}))
        if not results:
            lines = ["当前没有可取消的挂起事项。"]
        return _ResolveResult(
            "\n".join(lines),
            {
                "route_action": "pending_cancel_all",
                "pending_count": len(results),
                "cancelled": cancelled_ids,
                "results": payloads,
            },
        )

    @staticmethod
    def match_cancel_target(items: list[PendingItem], text: str) -> PendingItem | None:
        """多挂起项时按文本指代（标签 / 项目名）匹配唯一对象。"""
        compact = "".join((text or "").split()).lower()
        matched = [item for item in items if item.label and item.label.lower() in compact]
        if len(matched) == 1:
            return matched[0]
        return None


pending_registry = PendingRegistry()

__all__ = [
    "CANCEL_ALL_RE",
    "ConfirmationProvider",
    "MusicStageProvider",
    "PendingItem",
    "PendingRegistry",
    "ReviewGateProvider",
    "VideoWorkflowProvider",
    "confirmation_label",
    "pending_registry",
    "pending_ttl_hours",
    "state_is_stale",
]
