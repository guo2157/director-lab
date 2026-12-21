"""短剧领域的对话处理器（媒体对话 MC1b：把 chat() 既有分支原样搬进注册表）。

三个处理器按 priority 升序，对应改造前的分支顺序：
1. VideoWorkflowHandler（原 1.35）：『生成XX视频』端到端工作流
2. QuickGenHandler（原 1.36）：随手生成草稿项目出图
3. DirectGenerateHandler（原 1.37）：批量 / 单实体直生成（Runtime 开启时让位）

处理器只产出 HandlerResult，助手消息的写入与事务提交由 chat() 统一负责。
为避免循环导入（agent.py 会 import 本模块），对 agent.py 的私有函数一律延迟导入。
"""
from __future__ import annotations

from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_DRAMA
from app.services.chat.handlers import registry


class VideoWorkflowHandler:
    """原 1.35：视频生成工作流（项目查重/创建 → 剧本来源 → 生成 → 确认循环）。"""

    name = "drama.video_workflow"
    domain = DOMAIN_DRAMA
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        # 有待确认事项时跳过，避免重复抛出同一个确认问题（原逻辑）
        return not ctx.has_pending

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.api.v1.agent import _handle_video_workflow

        async_out: list = []
        reply, wf_payload = _handle_video_workflow(
            ctx.db,
            ctx.session,
            ctx.content,
            deadline=ctx.deadline,
            defer_pending_hint=True,
            v2=bool(getattr(ctx, "v2", False)),
            async_out=async_out,
        )
        if reply is None:
            return None
        return HandlerResult(
            reply,
            {"route_action": "video_workflow", **(wf_payload or {})},
            async_spec=async_out[0] if async_out else None,
        )


class QuickGenHandler:
    """原 1.36：会话已绑定草稿项目「随手生成」时的出图请求。"""

    name = "drama.quick_image"
    domain = DOMAIN_DRAMA
    priority = 20

    def match(self, ctx: ChatContext) -> bool:
        if not ctx.project_id:
            return False
        from app.models import Project

        project = ctx.db.get(Project, ctx.project_id)
        return project is not None and (project.settings or {}).get("origin") == "quickgen"

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.services.quickgen import try_quick_image

        quick_reply, quick_payload = try_quick_image(ctx.db, ctx.session, ctx.content)
        if quick_reply is None:
            return None
        return HandlerResult(
            quick_reply,
            {"route_action": "quick_image", "approval": quick_payload},
        )


class DirectGenerateHandler:
    """原 1.37：对话内公共资产直生成（批量补齐 / 单实体生成）。"""

    name = "drama.direct_generate"
    domain = DOMAIN_DRAMA
    priority = 30

    def match(self, ctx: ChatContext) -> bool:
        return bool(ctx.project_id) and not ctx.has_pending

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.api.v1.agent import (
            _is_entity_generate_request,
            _task_cards_for,
            _try_batch_generate_assets,
            _try_batch_generate_shots,
            _try_create_generate_approval,
        )
        from app.core.config import get_settings

        # Agent Runtime 开启时，目标型请求统一由 Runtime 规划执行（Goal/Plan/审批）；
        # 对话直生成只在 Runtime 关闭时作为兜底通道，避免两套编排互相抢占。
        if bool(getattr(get_settings(), "agent_runtime_chat_enabled", False)):
            return None
        direct = _try_batch_generate_assets(ctx.db, ctx.session, ctx.session_id, ctx.content)
        if direct is None:
            direct = _try_batch_generate_shots(ctx.db, ctx.session, ctx.session_id, ctx.content)
        if direct is None and _is_entity_generate_request(ctx.content):
            candidate = _try_create_generate_approval(
                ctx.db, ctx.session, ctx.session_id, ctx.content
            )
            if candidate is not None and (candidate[1] or {}).get("auto_generate"):
                direct = candidate
        if direct is None:
            return None
        direct_reply, direct_payload = direct
        payload: dict = {"route_action": "generate_assets", "approval": direct_payload}
        task_cards = _task_cards_for(direct_payload.get("task_ids") or [], ctx.db)
        if task_cards:
            payload["task_cards"] = task_cards
        return HandlerResult(direct_reply, payload)


for _handler in (VideoWorkflowHandler(), QuickGenHandler(), DirectGenerateHandler()):
    registry.register(_handler)


__all__ = ["VideoWorkflowHandler", "QuickGenHandler", "DirectGenerateHandler"]
