"""前置对话处理器（L43）：按钮直达 / 待确认裁决 / 对话内审核。

这三段原本顺序内联在 chat() 里，位于领域路由之前，覆盖短剧、音乐与 MV
三个领域，不属于任何单一领域。按 L43 的要求搬成处理器：判定与产出留在
处理器内，写消息、提交与返回仍由 chat() 统一负责（与 MediaHandler 约定一致）。

顺序由 priority 保证（10 → 15 → 20 → 30），与改造前的 if 顺序等价：
- 10「下一步」直达：不看文本，按当前阶段执行确定性动作
- 15 通用取消（RS1）：挂起事项统一仲裁，单个直接取消、多个列清单
- 20 待确认裁决：能判定才接管，不猜测、不默认通过
- 30 对话内审核：Goal 停在 review_gate 时把本条消息当审核答复

注意：三段都会推进业务状态（裁决落库、审核后 tick），因此 handle() 内部
允许调用既有业务函数；具体实现仍是 agent.py 里的 _handle_pending_confirmation
与 _handle_chat_review，这里只做「能否接管」的判定与结果包装，避免每次搬迁
都复制上百行代码，也避免 services 层反向依赖 api 层成为编译期依赖。
"""
from __future__ import annotations

from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import (
    DOMAIN_DRAMA,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_SING,
    DOMAIN_TALKING,
)

# 裁决可覆盖的卡（与改造前 chat() 内的 _resolvable_domains 一致）。
# talking/sing 纳入：Phase 3/4 会在对话里创建口播（digital）/唱歌（sing）待确认卡，
# 需要能在这里被「确认 / 修改 / 取消」裁决；当前无此类卡，故对既有行为无影响。
RESOLVABLE_DOMAINS = (
    DOMAIN_DRAMA,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_TALKING,
    DOMAIN_SING,
)


def _is_navigation(ctx: ChatContext) -> bool:
    """导航请求（如「去分镜页」）不走裁决与审核，避免挂起审批把导航短路（坑 4）。"""
    return (ctx.fast_action or "") == "navigate_workspace"


class NextStepDirectHandler:
    """「下一步」按钮直达（原 1.25）。

    expected_stage 与当前阶段不一致时只刷新按钮、不执行，由 handle_next_step
    自身保证（防重复点击把同一步跑两次）。该分支原本就用
    _build_assistant_payload 包装 payload，故 wrap_payload=True。
    """

    name = "next_step_direct"
    domain = "pre"
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return (ctx.action or "").strip() == "next_step"

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        # 运行期导入，避免 services → api 的编译期依赖
        from app.services.chat.next_step import handle_next_step

        ns = handle_next_step(
            ctx.db,
            ctx.session,
            ctx.session_id,
            expected_stage=ctx.expected_stage,
            project_id=ctx.request_project_id,
        )
        return HandlerResult(
            reply=ns.reply,
            payload=dict(ns.payload or {}),
            wrap_payload=True,
        )


class PendingCancelHandler:
    """通用取消（RS1）：按 PendingRegistry 统一仲裁四类挂起事项。

    复用 vw.is_cancel_request（不新增词表），带对象锚点的说法（如
    「取消第3镜的生成」）不拦截。单个挂起项直接取消；多个挂起项按
    明确指代或「取消全部」处理，否则列清单让用户选。
    """

    name = "pending_cancel"
    domain = "pre"
    priority = 15

    def match(self, ctx: ChatContext) -> bool:
        if _is_navigation(ctx):
            return False
        from app.core.config import get_settings
        from app.services import video_workflow as vw
        from app.services.chat.pending import pending_registry

        if not bool(getattr(get_settings(), "agent_pending_unified", True)):
            return False
        content = (ctx.content or "").strip()
        if not content:
            return False
        if not vw.is_cancel_request(content):
            return False
        return bool(
            pending_registry.list(
                ctx.db, ctx.session_id, session=ctx.session, commit=False
            )
        )

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.services.chat.pending import (
            CANCEL_ALL_RE,
            PendingRegistry,
            pending_registry,
        )

        items = pending_registry.list(
            ctx.db, ctx.session_id, session=ctx.session, commit=False
        )
        if not items:
            return None
        content = (ctx.content or "").strip()
        if len(items) == 1:
            result = pending_registry.cancel(
                ctx.db, ctx.session, ctx.session_id, items[0]
            )
            if result is None:
                return None
            return HandlerResult(reply=result.reply, payload=dict(result.payload or {}))
        if CANCEL_ALL_RE.search(content):
            result = pending_registry.cancel_all(
                ctx.db, ctx.session, ctx.session_id, items
            )
            return HandlerResult(reply=result.reply, payload=dict(result.payload or {}))
        target = PendingRegistry.match_cancel_target(items, content)
        if target is not None:
            result = pending_registry.cancel(
                ctx.db, ctx.session, ctx.session_id, target
            )
            if result is None:
                return None
            return HandlerResult(reply=result.reply, payload=dict(result.payload or {}))
        lines = [f"{i}. {item.label}" for i, item in enumerate(items, 1)]
        reply = (
            "当前有多个挂起事项，请明确您要取消哪一项：\n"
            + "\n".join(lines)
            + "\n回复『取消全部』可一次全部取消，或指明要取消的对象。"
        )
        return HandlerResult(
            reply=reply,
            payload={
                "route_action": "pending_cancel_clarify",
                "pending_count": len(items),
                "pending_items": [
                    {
                        "id": item.id,
                        "kind": item.kind,
                        "domain": item.domain,
                        "label": item.label,
                        "question": item.question,
                    }
                    for item in items
                ],
            },
        )


class PendingConfirmationHandler:
    """待确认事项优先解析（原 1.30）。

    match 只做只读检查（三个领域是否有挂起卡），真正的解析在 handle 里调用
    _handle_pending_confirmation；返回 None 表示「不是可判定的答复」而回落。
    """

    name = "pending_confirmation"
    domain = "pre"
    priority = 20

    def match(self, ctx: ChatContext) -> bool:
        if _is_navigation(ctx):
            return False
        from app.services import review_confirmation as rc

        for card in rc.list_pending_all(ctx.db, ctx.session_id):
            if rc.domain_of(card) in RESOLVABLE_DOMAINS:
                return True
        return False

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.api.v1.agent import _handle_pending_confirmation

        async_out: list = []
        reply, payload = _handle_pending_confirmation(
            ctx.db,
            ctx.session,
            ctx.session_id,
            ctx.content,
            v2=bool(getattr(ctx, "v2", False)),
            async_out=async_out,
        )
        if reply is None:
            return None
        # 改造前该分支的 payload 未经 _build_assistant_payload 包装
        return HandlerResult(
            reply=reply,
            payload=dict(payload or {}),
            async_spec=async_out[0] if async_out else None,
        )


class ChatReviewHandler:
    """对话内审核（原 1.32）。

    不命中则返回 None，链路继续走领域路由与处理器分发（与原实现一致）。
    改造前该分支的 payload 同样未经包装。
    """

    name = "chat_review"
    domain = "pre"
    priority = 30

    def match(self, ctx: ChatContext) -> bool:
        return not _is_navigation(ctx)

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.api.v1.agent import _handle_chat_review

        reply, payload = _handle_chat_review(
            ctx.db,
            ctx.session,
            ctx.session_id,
            ctx.content,
            tick_fn=getattr(ctx, "v2_tick_fn", None),
        )
        if reply is None:
            return None
        return HandlerResult(reply=reply, payload=dict(payload or {}))


def register_pre_handlers(registry) -> None:
    """把三段前置处理器登记进注册表（幂等，按类名去重）。"""
    candidates = (
        NextStepDirectHandler(),
        PendingCancelHandler(),
        PendingConfirmationHandler(),
        ChatReviewHandler(),
    )
    existing = {type(h).__name__ for h in registry.handlers_for("pre")}
    for handler in candidates:
        if type(handler).__name__ not in existing:
            registry.register(handler)


__all__ = [
    "NextStepDirectHandler",
    "PendingCancelHandler",
    "PendingConfirmationHandler",
    "ChatReviewHandler",
    "register_pre_handlers",
    "RESOLVABLE_DOMAINS",
]
