"""RS4 内置执行器：按 intent_key 一一对应注册。

每个执行器只负责「本轮意图对应的执行动作」，返回 ExecutorResult：
- turn_result 非空：交回 v2 主体第 ⑥ 步通过 ChatTurn.commit 统一提交；
- turn_result 为空且给了 fallback_to：仲裁层改派到指定 intent_key；
- 兼容旧同步辅助函数（其自身完成持久化）时把最终响应写入 shared["response"]。

本模块与 services/chat/** 约束一致：不直接提交事务，不起线程。
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.services.chat.context import ChatContext
from app.services.chat.executors.registry import (
    ExecutorContext,
    ExecutorResult,
    ExecutorRegistry,
)
from app.services.chat.turn import TurnResult

_KEY_TO_INTENT = {
    "chat.answer": "query",
    "chat.clarify": "ambiguous",
    "chat.reject": "unsafe",
    "drama.generate": "generate_request",
    "drama.pipeline": "pipeline_action",
    "drama.next_step": "query",
    "drama.video_workflow": "generate_request",
    "drama.goal_control": "query",
    "music.song": "generate_request",
    "mv.make": "generate_request",
    "general.search": "query",
}

_PIPELINE_ACTION_ALIASES = {
    "parse_script": "analyze_script",
    "compose": "compose_video",
    "export": "export_video",
}

# RS5：各 intent_key 声明的同步预算（秒）；超预算步骤必须返回 AsyncSpec 异步执行。
_SYNC_BUDGETS = {
    "drama.generate": 8.0,
    "drama.pipeline": 8.0,
    "drama.next_step": 8.0,
    "drama.video_workflow": 5.0,
    "drama.goal_control": 5.0,
    "music.song": 5.0,
    "mv.make": 5.0,
    "general.search": 8.0,
    "chat.answer": 8.0,
    "chat.clarify": 5.0,
    "chat.reject": 5.0,
}


def _agent():
    from app.api.v1 import agent as A

    return A


def ensure_legacy_intent(ec: ExecutorContext) -> Any:
    """把 v2 Understanding 归一为旧路由器消费的 IntentResult。"""
    if ec.intent is not None:
        return ec.intent
    from app.services.intent_router import IntentResult

    u = ec.understanding
    key = (u.intent_key if u is not None else "") or "chat.answer"
    base = _KEY_TO_INTENT.get(key, "query")
    entities: dict[str, Any] = {}
    action = (u.action if u is not None else None) or None
    if action:
        entities["pipeline_action"] = _PIPELINE_ACTION_ALIASES.get(action, action)
    source = (u.source if u is not None else "fallback") or "fallback"
    try:
        conf = float(u.confidence if u is not None else 0.5)
    except (TypeError, ValueError):
        conf = 0.5
    it = IntentResult(
        intent=base,
        reason=f"v2:{source}:{key}",
        goal=ec.turn.content,
        entities=entities,
        missing_information=list(getattr(u, "missing", None) or []),
        risk_level="low" if base != "generate_request" else "medium",
        confidence=conf,
        classified=source == "llm",
        source=f"v2:{source}",
    )
    ec.intent = it
    return it


def ensure_legacy_resolved(ec: ExecutorContext) -> Any:
    if ec.resolved is not None:
        return ec.resolved
    it = ensure_legacy_intent(ec)
    u = ec.understanding
    key = (u.intent_key if u is not None else "") or "chat.answer"
    source = (u.source if u is not None else "fallback") or "fallback"
    # 与 v1 对齐：走真正的 Intent Resolver 做目标定位（显式 ID/焦点/澄清），不自行伪造解析结果
    try:
        from app.services.intent_resolver import resolve_intent

        _user_seq = int(getattr(ec.shared.get("user_msg"), "seq", 0) or 0)
        resolved = resolve_intent(
            ec.turn.db,
            ec.turn.session,
            ec.turn.content,
            it,
            current_seq=_user_seq + 1,
        )
        ec.resolved = resolved
        return resolved
    except Exception:  # noqa: BLE001 解析器异常时退回最小解析结果，保证可用性
        pass
    ns = SimpleNamespace(
        intent=it.intent,
        subcategory=getattr(it, "subcategory", "") or "",
        confidence=it.confidence,
        confidence_tier=getattr(it, "confidence_tier", "low") or "low",
        target=None,
        requires_clarification=key == "chat.clarify",
        clarification_question=None,
        clarification_code=None,
        resolution_path="v2_llm" if source == "llm" else "v2_rule",
        risk_level=it.risk_level,
        source=it,
        focus_updated=False,
    )
    ec.resolved = ns
    return ns


def _task_pair(ec: ExecutorContext):
    shared = ec.shared
    if "task_pair" in shared:
        return shared["task_pair"]
    A = _agent()
    intent = ensure_legacy_intent(ec)
    resolved = ensure_legacy_resolved(ec)
    from app.services import parent_agent, task_orchestrator

    if intent.intent not in parent_agent.TASK_INTENTS:
        shared["task_pair"] = (None, None)
        return shared["task_pair"]
    if shared.get("task_maybe_skipped"):
        shared["task_pair"] = (None, None)
        return shared["task_pair"]
    task_goal = getattr(getattr(resolved, "source", None), "goal", None) or intent.goal
    task, unified = ec.turn.declare_task(
        session_id=ec.turn.session_id,
        message_id=ec.shared["user_msg"].id,
        intent=resolved.intent,
        intent_goal=str(task_goal or ec.turn.content),
        risk_level=resolved.risk_level,
        confidence=resolved.confidence,
        success_criteria={
            "target": resolved.target,
            "resolution_path": resolved.resolution_path,
        },
        task_type=resolved.intent,
        title=str(task_goal or ec.turn.content),
        project_id=ec.turn.session.project_id,
    )
    shared["task_pair"] = (task, unified)
    return shared["task_pair"]


def _mark(ec: ExecutorContext, name: str, *, domain: str, intent_label: str) -> None:
    fn = ec.shared.get("mark")
    if callable(fn):
        fn(name, domain=domain, intent=intent_label)


def _trace_block(ec: ExecutorContext) -> dict:
    fn = ec.shared.get("trace_block")
    return fn() if callable(fn) else {}


def _append_hint(ec: ExecutorContext, reply: str | None) -> str:
    fn = ec.shared.get("append_hint")
    return fn(reply) if callable(fn) else (reply or "")


def _handler_result(
    ec: ExecutorContext,
    handled,
    *,
    handled_by: str,
    domain: str,
    intent_label: str | None = None,
) -> ExecutorResult:
    A = _agent()
    raw_payload = dict(handled.payload or {})
    payload = A._build_assistant_payload(raw_payload)
    payload = dict(payload)
    payload["turn_trace"] = _trace_block(ec)
    if ec.shared.get("user_msg") is not None:
        payload.setdefault("reply_to", ec.shared["user_msg"].id)
    _mark(ec, handled_by, domain=domain, intent_label=intent_label or str(payload.get("route_action") or "query"))
    payload["turn_trace"] = _trace_block(ec)
    tr = TurnResult(
        reply=_append_hint(ec, handled.reply or ""),
        payload=payload,
        reply_to=ec.shared["user_msg"].id,
        async_spec=getattr(handled, "async_spec", None),
        post_commit=list(getattr(handled, "post_commit", None) or []),
        emit_event=True,
    )
    # RS5：超预算慢步骤转异步时同步挂统一任务卡（任务声明移交 ChatTurn.commit 幂等落库）
    if tr.async_spec is not None:
        try:
            task_pair = _task_pair(ec)
            task, _unified = task_pair if task_pair else (None, None)
            if task is not None:
                tr.task = ec.turn.declared_task
                _db = ec.turn.db
                _base_payload = dict(payload)
                _reply = str(handled.reply or "")
                _trace_fn = _trace_block

                def _payload_with_card(task_obj=None, unified_obj=None):
                    data = A._build_assistant_payload(
                        dict(_base_payload),
                        unified_task=unified_obj,
                        db=_db,
                    )
                    data["turn_trace"] = _trace_fn(ec)
                    data.setdefault("reply_to", ec.shared["user_msg"].id)
                    return data

                tr.payload = _payload_with_card

                def _apply_async_task(_task, _unified, _db=_db, _reply=_reply):
                    if _task is not None and _task.status == "pending":
                        from app.services import parent_agent

                        parent_agent.transition_task(
                            _db,
                            _task,
                            "running",
                            result_summary=_reply[:2000],
                        )

                tr.pre_write = _apply_async_task
        except Exception:  # noqa: BLE001  任务卡声明失败不阻断异步声明
            pass
    return ExecutorResult(turn_result=tr, handler_name=handled_by)


def _sync_branch_result(
    ec: ExecutorContext,
    action: str,
    reply: str,
    approval_info: dict | None,
    *,
    domain: str,
    quick_generation: bool = False,
    quick_meta: dict | None = None,
    rt_clarification: str | None = None,
) -> ExecutorResult:
    """复刻 v1 同步分支（GUIDE / PIPELINE / CLARIFY / REJECT）的提交载荷。"""
    A = _agent()
    from app.services import parent_agent, task_orchestrator
    from app.services.agent_governance import NextAction
    from app.models import AgentSession

    turn = ec.turn
    db = turn.db
    s = turn.session
    session_id = turn.session_id
    user_msg = ec.shared["user_msg"]
    payload_req = ec.shared.get("payload") or {}
    intent = ensure_legacy_intent(ec)
    resolved = ensure_legacy_resolved(ec)
    nav_request = None

    if isinstance(approval_info, dict) and approval_info.get("route_action") == "navigate_workspace":
        nav_request = approval_info
        approval_info = None

    task, unified = _task_pair(ec)
    task_maybe = ec.shared.get("task_maybe")

    def _apply_task_flow(_task, _unified) -> None:
        if _unified is not None and quick_generation and quick_meta:
            if quick_meta.get("title"):
                _unified.task_type = "generate"
                _unified.title = str(quick_meta["title"])[:200]
            if quick_meta.get("project_id"):
                _unified.project_id = quick_meta["project_id"]
        if (
            _unified is not None
            and action == NextAction.PIPELINE
            and isinstance(approval_info, dict)
            and approval_info.get("tool") == "analyze_script"
        ):
            _unified.task_type = "parse"
            _unified.title = "剧本解析"
        if (
            action == NextAction.PIPELINE
            and isinstance(approval_info, dict)
            and approval_info.get("created_project_id")
        ):
            _s = db.get(AgentSession, session_id)
            if _s is not None and not _s.project_id:
                _s.project_id = approval_info["created_project_id"]
        if _task is not None:
            if quick_generation:
                parent_agent.complete_task(db, _task, "已提交生成任务，等待出图")
            elif action == NextAction.GUIDE and approval_info:
                if approval_info.get("quick") or approval_info.get("auto_generate"):
                    parent_agent.complete_task(db, _task, "已提交生成任务")
                    if _unified is not None:
                        task_orchestrator.attach_job_stage(
                            db,
                            _unified,
                            job_id=approval_info.get("job_id"),
                            stage_key="generate",
                            stage_name="生成图片" if approval_info.get("quick") else "生成资产",
                        )
                elif approval_info.get("ok"):
                    parent_agent.transition_task(
                        db, _task, "waiting_approval", result_summary="已创建生成审批申请，等待人工审批"
                    )
                    if _unified is not None:
                        task_orchestrator.set_task_step(
                            db,
                            _unified,
                            step="waiting_approval",
                            message="已创建生成审批申请，等待人工审批",
                        )
                else:
                    parent_agent.fail_task(db, _task, str(reply)[:2000])
                    if _unified is not None:
                        task_orchestrator.fail_task(
                            db,
                            _unified,
                            error_code="approval_submit_failed",
                            error_msg=str(reply)[:2000],
                        )
            elif action == NextAction.PIPELINE:
                parent_agent.complete_task(db, _task, str(reply)[:2000])
                _pipeline_result = approval_info if isinstance(approval_info, dict) else {}
                if _pipeline_result.get("async") and _pipeline_result.get("job_id"):
                    pass
                elif _pipeline_result.get("ok") is False and _unified is not None:
                    task_orchestrator.fail_task(
                        db,
                        _unified,
                        error_code=_pipeline_result.get("error_code") or "pipeline_action_failed",
                        error_msg=str(reply)[:2000],
                    )
                elif _unified is not None:
                    task_orchestrator.complete_task(db, _unified, summary=str(reply)[:2000])
            else:
                parent_agent.cancel_task(db, _task, f"route={action}")
                if _unified is not None:
                    task_orchestrator.cancel_task(db, _unified, reason=f"route={action}")

    def _make_payload(_task, _unified) -> dict:
        return A._build_assistant_payload(
            {
                "intent": intent.intent,
                "intent_reason": intent.reason,
                "intent_classified": intent.classified,
                "route_action": action,
                "intent_goal": intent.goal,
                "risk_level": intent.risk_level,
                "confidence": intent.confidence,
                "intent_subcategory": intent.subcategory,
                "confidence_tier": intent.confidence_tier,
                "route_exit": intent.route_exit,
                "approval": approval_info,
                "intent_resolution": {
                    "resolution_path": resolved.resolution_path,
                    "target": resolved.target,
                    "requires_clarification": resolved.requires_clarification,
                    "clarification_code": resolved.clarification_code,
                    "subcategory": resolved.subcategory,
                    "confidence_tier": resolved.confidence_tier,
                },
                "task_id": _task.id if _task is not None else None,
                "task_status": _task.status if _task is not None else None,
                "reply_to": user_msg.id,
                "turn_trace": _trace_block(ec),
            },
            unified_task=_unified,
            db=db,
            nav_request=nav_request,
        )

    _mark(ec, str(action), domain=domain, intent_label=intent.intent)
    return ExecutorResult(
        turn_result=TurnResult(
            reply=A._append_pending_hint(reply, s),
            payload=_make_payload,
            task=turn.declared_task,
            nav_request=nav_request,
            pre_write=_apply_task_flow,
            reply_to=user_msg.id,
            emit_event=True,
        ),
        handler_name=str(action),
    )


def _exec_chat_answer(ec: ExecutorContext) -> ExecutorResult:
    A = _agent()
    from app.services.chat.handlers import registry as chat_registry

    ctx: ChatContext = ec.ctx
    # 与 v1 一致：领域处理器（音色 / 系列 / 联网兜底等）先于主模型接管，
    # 避免这些确定性分支落到主对话产生额外 LLM 调用。
    handled = chat_registry.dispatch(ctx)
    if handled is None and ctx.domain != "general":
        handled = chat_registry.dispatch(ctx, domain="general")
    if handled is not None:
        return _handler_result(
            ec,
            handled,
            handled_by=handled.handler_name or "handler",
            domain=ec.shared.get("domain") or ctx.domain,
            intent_label=str((handled.payload or {}).get("route_action") or "query"),
        )
    A._v2_run_main_answer(ec)
    return ExecutorResult(turn_result=None, handler_name="chat.main")


def _exec_chat_clarify(ec: ExecutorContext) -> ExecutorResult:
    from app.services.agent_governance import NextAction
    from app.services.intent_router import build_clarification_question

    intent = ensure_legacy_intent(ec)
    resolved = ensure_legacy_resolved(ec)
    u = ec.understanding
    missing = list(getattr(u, "missing", None) or getattr(intent, "missing_information", None) or [])
    reply = (
        getattr(resolved, "clarification_question", None)
        if getattr(resolved, "requires_clarification", False)
        and getattr(resolved, "clarification_question", None)
        else build_clarification_question(missing)
    )
    return _sync_branch_result(
        ec,
        NextAction.CLARIFY,
        reply,
        None,
        domain=ec.shared.get("domain") or "drama",
        rt_clarification=reply,
    )


def _exec_chat_reject(ec: ExecutorContext) -> ExecutorResult:
    from app.services.agent_governance import NextAction
    from app.services.intent_router import UNSAFE_REJECT_MESSAGE

    return _sync_branch_result(
        ec,
        NextAction.REJECT,
        UNSAFE_REJECT_MESSAGE,
        None,
        domain=ec.shared.get("domain") or "general",
    )


def _exec_drama_generate(ec: ExecutorContext) -> ExecutorResult:
    A = _agent()
    from app.services.agent_governance import NextAction
    from app.services.chat.drama_handler import DirectGenerateHandler, QuickGenHandler

    domain = ec.shared.get("domain") or "drama"
    ctx: ChatContext = ec.ctx
    # v1 handler 优先级（1.36/1.37）：先直接生成/随手生成；这些分支不建 Parent 任务
    for handler, handled_by in (
        (QuickGenHandler(), "quick_generate"),
        (DirectGenerateHandler(), "direct_generate"),
    ):
        try:
            matched = bool(handler.match(ctx))
        except Exception:
            matched = False
        if matched:
            handled = handler.handle(ctx)
            if handled is not None:
                return _handler_result(
                    ec,
                    handled,
                    handled_by=handled_by,
                    domain=domain,
                    intent_label="generate_request",
                )

    intent = ensure_legacy_intent(ec)
    resolved = ensure_legacy_resolved(ec)
    # 显式目标定位失败（实体/镜头不存在或跨项目）：按 v1 澄清分支确定性回复，不回落 LLM
    if getattr(resolved, "requires_clarification", False):
        from app.services.intent_resolver import _clarify_message as _v2_clarify_msg

        reply = getattr(resolved, "clarification_question", None) or _v2_clarify_msg(
            str(getattr(resolved, "clarification_code", "") or "")
        )
        return _sync_branch_result(
            ec,
            NextAction.CLARIFY,
            reply,
            None,
            domain=domain,
            rt_clarification=reply,
        )
    # RS4：Runtime 路由（开关只在本执行器内判断；等价于 v1 runtime 段）
    nav_action = (intent.entities or {}).get("pipeline_action")
    if not getattr(resolved, "requires_clarification", False) and nav_action != "navigate_workspace":
        from app.services.agent_runtime_router import should_use_runtime

        rt_route = None
        try:
            rt_route = should_use_runtime(
                intent,
                resolved,
                ec.turn.content,
                project_id=ec.turn.session.project_id,
                db=ec.turn.db,
                session=ec.turn.session,
            )
        except Exception:  # noqa: BLE001
            rt_route = None
        if rt_route is not None and getattr(rt_route, "goal_type", None) == "clarify":
            from app.services.intent_router import build_clarification_question

            reply = (
                getattr(rt_route, "clarification", None)
                or (
                    resolved.clarification_question
                    if getattr(resolved, "requires_clarification", False)
                    and getattr(resolved, "clarification_question", None)
                    else build_clarification_question(
                        list(getattr(intent, "missing_information", None) or [])
                    )
                )
            )
            return _sync_branch_result(
                ec,
                NextAction.CLARIFY,
                reply,
                None,
                domain=domain,
                rt_clarification=reply,
            )
        if rt_route is not None:
            _task_pair(ec)
            ec.turn.flush_declared()
            task_pair = _task_pair(ec)
            task, unified = task_pair if task_pair else (None, None)
            rt_response = A._handle_agent_runtime_route(
                ec.turn.db,
                ec.turn.session,
                ec.turn.session_id,
                ec.shared["user_msg"],
                task=task,
                unified_task=unified,
                route=rt_route,
                content=ec.turn.content,
                intent=intent,
                resolved=resolved,
                tick_fn=ec.shared.get("tick_fn"),
            )
            if isinstance(rt_response, TurnResult):
                _mark(ec, "agent_runtime", domain=domain, intent_label=intent.intent)
                return ExecutorResult(turn_result=rt_response, handler_name="agent_runtime")
            if rt_response is not None:
                ec.shared["response"] = rt_response
                return ExecutorResult(turn_result=None, handler_name="agent_runtime")
    # v1 的 GUIDE 分支会先建 Parent 任务，再尝试随手生成 / 生成审批申请
    task_pair = _task_pair(ec)
    _declared_task, _declared_unified = task_pair if task_pair else (None, None)
    db, s, session_id = ec.turn.db, ec.turn.session, ec.turn.session_id
    quick = None
    try:
        quick = A._try_quick_generate(
            db,
            session_id,
            ec.turn.content,
            ctx.attachments,
            _declared_unified,
        )
    except Exception:
        quick = None
    quick_meta = None
    if quick:
        reply = quick["reply"]
        approval_info = {"ok": True, "quick_generate": True, "job_id": quick["job_id"]}
        quick_meta = {"title": quick.get("title"), "project_id": quick.get("project_id")}
        ec.shared["quick_meta"] = quick_meta
        return _sync_branch_result(
            ec,
            NextAction.GUIDE,
            reply,
            approval_info,
            domain=domain,
            quick_generation=True,
            quick_meta=quick_meta,
        )
    try:
        guide_reply, guide_approval = A._try_create_generate_approval(
            db, s, session_id, ec.turn.content
        )
    except Exception:
        guide_reply, guide_approval = None, None
    if guide_reply:
        return _sync_branch_result(
            ec,
            NextAction.GUIDE,
            guide_reply,
            guide_approval,
            domain=domain,
        )
    # 没定位到可引导生成对象：回退到主对话（与 v1 action=None 一致）
    ec.shared["task_maybe_skipped"] = True
    return ExecutorResult(turn_result=None, fallback_to="chat.answer")


def _exec_drama_pipeline(ec: ExecutorContext) -> ExecutorResult:
    A = _agent()
    from app.services.agent_governance import NextAction

    intent = ensure_legacy_intent(ec)
    resolved = ensure_legacy_resolved(ec)
    domain = ec.shared.get("domain") or "drama"
    _task_pair(ec)
    ec.turn.flush_declared()
    task, unified = ec.shared.get("task_pair") or (None, None)
    reply, approval_info = A._handle_pipeline_action(
        ec.turn.db,
        ec.turn.session,
        ec.turn.session_id,
        intent,
        ec.turn.content,
        unified_task=unified,
    )
    return _sync_branch_result(
        ec,
        NextAction.PIPELINE,
        reply,
        approval_info,
        domain=domain,
    )


def _exec_drama_next_step(ec: ExecutorContext) -> ExecutorResult:
    from app.services.chat.pre_handlers import NextStepDirectHandler

    ctx: ChatContext = ec.ctx
    handler = NextStepDirectHandler()
    try:
        matched = bool(handler.match(ctx))
    except Exception:
        matched = False
    if not matched:
        return ExecutorResult(turn_result=None, fallback_to="chat.answer")
    handled = handler.handle(ctx)
    if handled is None:
        return ExecutorResult(turn_result=None, fallback_to="chat.answer")
    return _handler_result(
        ec,
        handled,
        handled_by="drama.next_step",
        domain=ec.shared.get("domain") or "drama",
        intent_label="next_step",
    )


def _exec_drama_video_workflow(ec: ExecutorContext) -> ExecutorResult:
    from app.services.chat.drama_handler import VideoWorkflowHandler

    ctx: ChatContext = ec.ctx
    handler = VideoWorkflowHandler()
    try:
        matched = bool(handler.match(ctx))
    except Exception:
        matched = False
    if not matched:
        return ExecutorResult(turn_result=None, fallback_to="chat.answer")
    handled = handler.handle(ctx)
    if handled is None:
        return ExecutorResult(turn_result=None, fallback_to="chat.answer")
    return _handler_result(
        ec,
        handled,
        handled_by="video_workflow",
        domain=ec.shared.get("domain") or "drama",
        intent_label="generate_request",
    )


def _exec_drama_goal_control(ec: ExecutorContext) -> ExecutorResult:
    A = _agent()
    from app.services.agent_runtime_router import detect_budget_raise, detect_control
    from app.services.goal_manager import get_active_goal

    content = ec.turn.content or ""
    try:
        has_active = get_active_goal(ec.turn.db, ec.turn.session_id) is not None
    except Exception:  # noqa: BLE001
        has_active = False
    try:
        control = detect_control(content, has_active_goal=has_active)
    except Exception:  # noqa: BLE001
        control = None
    try:
        budget_raise = detect_budget_raise(content)
    except Exception:  # noqa: BLE001
        budget_raise = None
    if control not in ("pause", "resume", "cancel") and budget_raise is None:
        return ExecutorResult(turn_result=None, fallback_to="chat.answer")
    intent = ensure_legacy_intent(ec)
    resolved = ensure_legacy_resolved(ec)
    _task_pair(ec)
    ec.turn.flush_declared()
    task_pair = _task_pair(ec)
    task, unified = task_pair if task_pair else (None, None)
    if control in ("pause", "resume", "cancel"):
        resp = A._handle_agent_goal_control(
            ec.turn.db,
            ec.turn.session,
            ec.turn.session_id,
            ec.shared["user_msg"],
            control=control,
            task=task,
            unified_task=unified,
            intent=intent,
            resolved=resolved,
            tick_fn=ec.shared.get("tick_fn"),
        )
        if resp:
            ec.shared["response"] = resp
            return ExecutorResult(turn_result=None, handler_name="agent_runtime_control")
    if budget_raise is not None:
        resp = A._handle_budget_raise(
            ec.turn.db,
            ec.turn.session,
            ec.turn.session_id,
            ec.shared["user_msg"],
            field=budget_raise[0],
            value=budget_raise[1],
            task=task,
            unified_task=unified,
            intent=intent,
            tick_fn=ec.shared.get("tick_fn"),
        )
        if resp:
            ec.shared["response"] = resp
            return ExecutorResult(turn_result=None, handler_name="agent_runtime_budget")
    return ExecutorResult(turn_result=None, fallback_to="chat.answer")


def _exec_music_song(ec: ExecutorContext) -> ExecutorResult:
    from app.services.chat.music_handler import MusicSongHandler
    from app.services.chat.mv_handler import MvChatHandler

    ctx: ChatContext = ec.ctx
    handler = MusicSongHandler()
    try:
        matched = bool(handler.match(ctx))
    except Exception:
        matched = False
    if matched:
        handled = handler.handle(ctx)
        if handled is not None:
            return _handler_result(
                ec,
                handled,
                handled_by="music.song",
                domain="music",
                intent_label="generate_request",
            )
    # 领域判定与 intent_key 不一致（如音乐域内的 MV 链请求）时，交给同批处理器兜底
    alt = MvChatHandler()
    try:
        alt_matched = bool(alt.match(ctx))
    except Exception:
        alt_matched = False
    if alt_matched:
        handled = alt.handle(ctx)
        if handled is not None:
            return _handler_result(
                ec,
                handled,
                handled_by="music.song",
                domain="music",
                intent_label="generate_request",
            )
    return ExecutorResult(turn_result=None, fallback_to="chat.answer")


def _exec_mv_make(ec: ExecutorContext) -> ExecutorResult:
    from app.services.chat.music_handler import MusicSongHandler
    from app.services.chat.mv_handler import MvChatHandler

    ctx: ChatContext = ec.ctx
    handler = MvChatHandler()
    try:
        matched = bool(handler.match(ctx))
    except Exception:
        matched = False
    if matched:
        handled = handler.handle(ctx)
        if handled is not None:
            return _handler_result(
                ec,
                handled,
                handled_by="mv.make",
                domain="mv",
                intent_label="generate_request",
            )
    # 例如音乐域里的「写歌再做 MV」链：领域判定为 music，但意图键是 mv.make
    alt = MusicSongHandler()
    try:
        alt_matched = bool(alt.match(ctx))
    except Exception:
        alt_matched = False
    if alt_matched:
        handled = alt.handle(ctx)
        if handled is not None:
            return _handler_result(
                ec,
                handled,
                handled_by="mv.make",
                domain="mv",
                intent_label="generate_request",
            )
    return ExecutorResult(turn_result=None, fallback_to="chat.answer")


def _exec_general_search(ec: ExecutorContext) -> ExecutorResult:
    from app.services.chat.general_handler import WebSearchHandler

    ctx: ChatContext = ec.ctx
    handler = WebSearchHandler()
    try:
        matched = bool(handler.match(ctx))
    except Exception:
        matched = False
    if not matched:
        return ExecutorResult(turn_result=None, fallback_to="chat.answer")
    handled = handler.handle(ctx)
    if handled is None:
        return ExecutorResult(turn_result=None, fallback_to="chat.answer")
    return _handler_result(
        ec,
        handled,
        handled_by="web_search",
        domain=ec.shared.get("domain") or "general",
        intent_label="query",
    )


_BUILTIN_KEYS = (
    "drama.generate",
    "drama.pipeline",
    "drama.next_step",
    "drama.video_workflow",
    "drama.goal_control",
    "music.song",
    "mv.make",
    "general.search",
    "chat.answer",
    "chat.clarify",
    "chat.reject",
)


def ensure_builtin_executors() -> None:
    """按需补齐缺失的内置执行器；已注册的 key 不重复注册。"""
    from app.services.chat.executors.registry import registry as _reg

    for key in _BUILTIN_KEYS:
        if not _reg.has(key):
            _register_one(_reg, key)


def register_all(reg: ExecutorRegistry) -> None:
    for key in _BUILTIN_KEYS:
        _register_one(reg, key)


def _register_one(reg: ExecutorRegistry, key: str) -> None:
    fn = {
        "drama.generate": _exec_drama_generate,
        "drama.pipeline": _exec_drama_pipeline,
        "drama.next_step": _exec_drama_next_step,
        "drama.video_workflow": _exec_drama_video_workflow,
        "drama.goal_control": _exec_drama_goal_control,
        "music.song": _exec_music_song,
        "mv.make": _exec_mv_make,
        "general.search": _exec_general_search,
        "chat.answer": _exec_chat_answer,
        "chat.clarify": _exec_chat_clarify,
        "chat.reject": _exec_chat_reject,
    }[key]
    reg.register(key, fn, sync_budget_seconds=_SYNC_BUDGETS.get(key))
