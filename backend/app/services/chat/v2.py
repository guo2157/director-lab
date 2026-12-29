"""RS3b/RS4：chat() v2 主体（接收 → 理解 → 仲裁 → 分发 → 执行 → 提交）。

- `agent_chat_pipeline_v2` 已 RS6 起成为唯一入口（旧实现 chat_v1 已删除）；
- 本模块只编排流程：事务提交经 ChatTurn.commit，不起线程。
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.services.errors import biz_error
from app.models import AgentMessage, AgentSession
from app.models.ids import agent_message_id
from app.schemas.agent import AgentMessageOut
from app.services import context_manager
from app.services.chat.context import ChatContext
from app.services.chat.executors import (
    ExecutorContext,
    ExecutorResult,
    registry as executor_registry,
)
from app.services.chat.executors.builtin import (
    ensure_builtin_executors,
    ensure_legacy_intent,
    ensure_legacy_resolved,
)
from app.services.chat.turn import ChatTurn, TurnResult
from app.services.chat.understanding import understand


def _agent():
    from app.api.v1 import agent as A

    return A


def _response(user_msg, assistant_msg, **extra) -> dict:
    out = {
        "user_message": AgentMessageOut.model_validate(user_msg).model_dump(mode="json"),
        "assistant_message": AgentMessageOut.model_validate(assistant_msg).model_dump(
            mode="json"
        ),
    }
    out.update(extra or {})
    return out


def run_chat_v2(session_id: str, payload, db) -> dict:
    """执行一轮 v2 对话；入参与返回结构和 agent.chat() 保持一致。"""
    A = _agent()
    from app.services import review_confirmation as rc
    from app.services import video_workflow as vw
    from app.services.chat.candidates import understand_dry_run  # noqa: F401
    from app.services.chat.domain_router import (
        DOMAIN_DRAMA,
        DOMAIN_MUSIC,
        DOMAIN_MV,
        DOMAIN_SERIES,
        DOMAIN_SING,
        DOMAIN_TALKING,
        DOMAIN_VOICE,
        decide_domain,
    )
    from app.services.chat.handlers import (
        MEDIA_CHAT_DISABLED_MESSAGE,
        SINGING_CHAT_DISABLED_MESSAGE,
        TALKING_CHAT_DISABLED_MESSAGE,
        registry as chat_registry,
        sync_media_handlers,
        sync_singing_handlers,
        sync_talking_handlers,
    )
    from app.services.chat.messages import append_session_message  # noqa: F401
    from app.services.chat.pending import pending_registry

    # ── ① 接收 ─────────────────────────────────────────────────────────────
    s = A._get_session(db, session_id)
    if s.status == "archived":
        raise biz_error(code="session_archived", http=409, message="会话已归档，不能发送消息")

    chat_started = time.monotonic()
    chat_settings = get_settings()
    chat_budget = float(getattr(chat_settings, "agent_chat_total_budget_seconds", 150.0) or 150.0)
    chat_deadline = chat_started + chat_budget
    llm_timeout_cap = float(getattr(chat_settings, "llm_timeout_seconds", 600.0) or 600.0)

    trace: dict = {
        "handled_by": None,
        "domain": None,
        "intent": None,
        "llm_calls": 0,
        "pipeline": "v2",
        "v2_rules": None,
    }

    def trace_block() -> dict:
        return {
            "handled_by": trace["handled_by"],
            "domain": trace["domain"],
            "intent": trace["intent"],
            "llm_calls": trace["llm_calls"],
            "elapsed_ms": int((time.monotonic() - chat_started) * 1000),
            "pipeline": trace["pipeline"],
            "v2_rules": trace.get("v2_rules"),
            "intent_key": trace.get("intent_key"),
            "action": trace.get("action"),
            "v2_executor": trace.get("v2_executor"),
        }

    def mark(handled_by: str, *, domain: str | None = None, intent: str | None = None) -> None:
        trace["handled_by"] = handled_by
        if domain is not None:
            trace["domain"] = domain
        if intent is not None:
            trace["intent"] = intent

    client_msg_id = (payload.client_msg_id or "").strip() or None
    if client_msg_id:
        existing_user = db.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.client_msg_id == client_msg_id,
            )
            .order_by(AgentMessage.seq.asc())
            .limit(1)
        ).first()
        if existing_user is not None:
            existing_reply = A._find_reply_to(db, session_id, existing_user)
            if existing_reply is not None:
                return {
                    "user_message": AgentMessageOut.model_validate(existing_user).model_dump(
                        mode="json"
                    ),
                    "assistant_message": AgentMessageOut.model_validate(
                        existing_reply
                    ).model_dump(mode="json"),
                    "idempotent_replay": True,
                }
            raise biz_error(
                code="chat_in_progress",
                http=409,
                message="同一条消息正在处理中，请稍候",
                user_message=AgentMessageOut.model_validate(existing_user).model_dump(mode="json"),
            )

    attachments = A._resolve_attachments(session_id, payload.attachments)

    # 用户消息持久化（seq 冲突重试 3 次）
    user_msg: AgentMessage | None = None
    max_seq = 0
    for _attempt in range(3):
        max_seq = (
            db.scalar(select(func.max(AgentMessage.seq)).where(AgentMessage.session_id == session_id))
            or 0
        )
        user_msg = AgentMessage(
            id=agent_message_id(),
            session_id=session_id,
            role="user",
            content=payload.content
            or ("▶ 下一步" if (payload.action or "").strip() == "next_step" else ""),
            payload={"attachments": attachments} if attachments else None,
            seq=max_seq + 1,
            client_msg_id=client_msg_id,
            created_at=__import__("datetime").datetime.now(),
        )
        db.add(user_msg)
        try:
            A._v2_user_msg_commit(db)
            break
        except IntegrityError:
            db.rollback()
            user_msg = None
            continue
    if user_msg is None:
        raise biz_error(code="seq_conflict", http=503, message="消息序号冲突，请重试")
    db.refresh(user_msg)

    turn = ChatTurn(
        db,
        s,
        session_id,
        chat_deadline,
        budget=chat_budget,
        llm_timeout_cap=llm_timeout_cap,
        content=payload.content,
        attachments=attachments,
        trace=trace,
    )
    turn.action = (payload.action or "").strip() or None

    # ── 前置处理器：待确认裁决 / 对话审核 / 下一步按钮 ──────────────────────
    from app.services.chat.pre_handlers import register_pre_handlers
    from app.services.intent_router import _pipeline_action_of

    fast_action = _pipeline_action_of(payload.content)
    pre_registry = chat_registry
    register_pre_handlers(pre_registry)
    pre_action = payload.action
    # v2：next_step 改由执行器 drama.next_step 承担，前置层不再重复拦截
    if (payload.action or "").strip() == "next_step":
        pre_action = None
    pre_ctx = ChatContext(
        db=db,
        session=s,
        session_id=session_id,
        content=payload.content,
        user_msg=user_msg,
        attachments=attachments,
        action=pre_action,
        expected_stage=payload.expected_stage,
        request_project_id=payload.project_id,
        fast_action=fast_action,
        deadline=chat_deadline,
        v2=True,
    )
    # R7：前置层（如对话审核）触发的 Runtime 推进同样走单入口 tick
    pre_ctx.v2_tick_fn = A._chat_runtime_tick
    pre_handled = pre_registry.dispatch(pre_ctx, domain="pre", raise_on_error=True)
    if pre_handled is not None:
        pre_payload = dict(pre_handled.payload or {})
        if pre_handled.wrap_payload:
            pre_payload = A._build_assistant_payload(pre_payload)
        pre_payload.setdefault("reply_to", user_msg.id)
        mark(
            f"pre.{pre_handled.handler_name or 'handler'}",
            intent=(pre_payload.get("route_action") or None),
        )
        pre_payload["turn_trace"] = trace_block()
        pre_turn_result = TurnResult(
            reply=A._append_pending_hint(pre_handled.reply or "", s),
            payload=pre_payload,
            reply_to=user_msg.id,
            async_spec=getattr(pre_handled, "async_spec", None),
            post_commit=list(pre_handled.post_commit or []),
            emit_event=True,
        )
        if pre_turn_result.async_spec is not None:
            # RS5：异步慢步骤要带任务卡：前置处理器返回的 async_spec 由 turn.commit 落 Job，
            # 这里按需声明任务并让 payload 带上 task_card（与主执行器 _handler_result 对齐）
            try:
                from app.services.chat.executors.builtin import _task_pair

                _ec = ExecutorContext(
                    turn=turn,
                    ctx=pre_ctx,
                    understanding=None,
                    shared={"user_msg": user_msg},
                    v2=True,
                )
                _task, _unified = _task_pair(_ec)
                if _task is not None:
                    pre_turn_result.task = turn.declared_task
                    _base_payload = dict(pre_payload)

                    def _pre_payload_with_card(task_obj=None, unified_obj=None):
                        data = A._build_assistant_payload(
                            dict(_base_payload),
                            unified_task=unified_obj,
                            db=db,
                        )
                        data["turn_trace"] = trace_block()
                        data.setdefault("reply_to", user_msg.id)
                        return data

                    pre_turn_result.payload = _pre_payload_with_card
            except Exception:  # noqa: BLE001 任务卡声明失败不阻塞回复
                pass
        pre_msg = A._v2_turn_commit(turn, pre_turn_result)
        return _response(user_msg, pre_msg)

    # 挂起卡与领域判定
    has_pending = rc.get_pending(db, session_id, domain="drama") is not None
    has_audio_attachment = any(str(a.get("mime") or "").startswith("audio/") for a in attachments)
    mentions_media_visual = bool(re.search(r"视频|画面|短片", payload.content or ""))
    pending_domains: tuple[str, ...] = ()
    all_pendings = rc.list_pending_all(db, session_id)
    if all_pendings:
        is_reply = (
            rc.parse_confirmation_response(payload.content or "")["resolution"] != "unclear"
            or bool(rc.CANCEL_RE.search(payload.content or ""))
        )
        if is_reply:
            pending_domains = tuple(dict.fromkeys(rc.domain_of(c) for c in all_pendings))
    focus_domain = vw.get_focus_domain(s)
    recent_domains: tuple[str, ...] = ()
    recent_rows = db.scalars(
        select(AgentMessage)
        .where(AgentMessage.session_id == session_id, AgentMessage.role == "assistant")
        .order_by(AgentMessage.seq.desc())
        .limit(3)
    ).all()
    for row in recent_rows:
        d = str((row.payload or {}).get("domain") or "")
        if d in (
            DOMAIN_DRAMA,
            DOMAIN_MUSIC,
            DOMAIN_MV,
            DOMAIN_VOICE,
            DOMAIN_SERIES,
            DOMAIN_TALKING,
            DOMAIN_SING,
        ) and d not in recent_domains:
            recent_domains = recent_domains + (d,)
    domain_decision = decide_domain(
        payload.content,
        has_audio_attachment=has_audio_attachment,
        mentions_video_or_picture=mentions_media_visual,
        focus_domain=focus_domain,
        pending_domains=pending_domains,
        recent_domains=recent_domains,
    )
    trace["domain"] = domain_decision.domain
    turn.domain_decision = domain_decision

    import app.services.chat.drama_handler  # noqa: F401
    import app.services.chat.general_handler  # noqa: F401
    import app.services.chat.series_handler  # noqa: F401
    import app.services.chat.voice_handler  # noqa: F401

    media_chat_enabled = sync_media_handlers()
    # 口播 / 唱歌各自独立开关，不受 agent_media_chat_enabled 影响（Phase 3/4）
    talking_enabled = sync_talking_handlers()
    singing_enabled = sync_singing_handlers()

    if (
        domain_decision.strong
        and domain_decision.domain != focus_domain
        and not (
            not media_chat_enabled
            and domain_decision.domain in (DOMAIN_MUSIC, DOMAIN_MV)
        )
    ):
        try:
            vw.set_focus_domain(db, s, domain_decision.domain, commit=False, flush=False)
        except Exception:  # noqa: BLE001
            pass

    ctx = ChatContext(
        db=db,
        session=s,
        session_id=session_id,
        content=payload.content,
        user_msg=user_msg,
        attachments=attachments,
        domain_decision=domain_decision,
        has_pending=has_pending,
        action=turn.action,
        expected_stage=payload.expected_stage,
        request_project_id=payload.project_id,
        fast_action=fast_action,
        deadline=chat_deadline,
        v2=True,
    )

    # Phase B：风格配置修改自由文本（确定性拦截，不调用 LLM 分类）
    style_turn = A._try_style_update_request(db, s, session_id, payload.content)
    if style_turn is not None:
        style_reply, style_payload = style_turn
        style_payload = A._build_assistant_payload(dict(style_payload or {}))
        style_payload.setdefault("reply_to", user_msg.id)
        mark("style.update", domain=domain_decision.domain, intent="style_update_request")
        style_payload["turn_trace"] = trace_block()
        style_msg = A._v2_turn_commit(
            turn,
            TurnResult(
                reply=A._append_pending_hint(style_reply, s),
                payload=style_payload,
                reply_to=user_msg.id,
                emit_event=True,
            )
        )
        return _response(user_msg, style_msg)

    # ── ② 理解（规则直达四情形，否则一次 LLM） ──────────────────────────────
    ensure_builtin_executors()
    try:
        pendings = pending_registry.list(db, session_id, session=s, commit=False)
    except Exception:  # noqa: BLE001
        pendings = []
    u = understand(turn, pendings)
    trace["intent_key"] = u.intent_key
    trace["action"] = u.action

    ec = ExecutorContext(
        turn=turn,
        ctx=ctx,
        understanding=u,
        pendings=list(pendings or []),
        intent=getattr(u, "intent", None),
        resolved=getattr(u, "resolved", None),
        action=u.action,
        shared={},
    )
    legacy_intent = ensure_legacy_intent(ec)
    legacy_resolved = ensure_legacy_resolved(ec)
    effective_domain = u.domain or domain_decision.domain
    trace["domain"] = effective_domain
    trace["intent"] = legacy_intent.intent

    # 媒体开关关闭时只回复禁用提示；理解与追踪字段先就绪，保证四种开关组合
    # 都能产出同一组 intent_key / domain / action。
    if not media_chat_enabled and domain_decision.domain in (DOMAIN_MUSIC, DOMAIN_MV):
        assistant_msg = A._v2_turn_commit(
            turn,
            TurnResult(
                reply=MEDIA_CHAT_DISABLED_MESSAGE,
                payload=A._build_assistant_payload(
                    {
                        "route_action": "media_chat_disabled",
                        "domain": effective_domain,
                        "turn_trace": {
                            **trace_block(),
                            "handled_by": "media.disabled",
                            "intent": "media_chat_disabled",
                        },
                    }
                ),
                reply_to=user_msg.id,
                emit_event=True,
            )
        )
        return _response(user_msg, assistant_msg)

    # 口播 / 唱歌独立开关关闭时同样只回复禁用提示（Handler 不注册，避免误判进生成）。
    _domain_disabled_message = None
    if domain_decision.domain == DOMAIN_TALKING and not talking_enabled:
        _domain_disabled_message = TALKING_CHAT_DISABLED_MESSAGE
    elif domain_decision.domain == DOMAIN_SING and not singing_enabled:
        _domain_disabled_message = SINGING_CHAT_DISABLED_MESSAGE
    if _domain_disabled_message is not None:
        assistant_msg = A._v2_turn_commit(
            turn,
            TurnResult(
                reply=_domain_disabled_message,
                payload=A._build_assistant_payload(
                    {
                        "route_action": "domain_chat_disabled",
                        "domain": domain_decision.domain,
                        "turn_trace": {
                            **trace_block(),
                            "handled_by": "domain.disabled",
                            "intent": "domain_chat_disabled",
                        },
                    }
                ),
                reply_to=user_msg.id,
                emit_event=True,
            )
        )
        return _response(user_msg, assistant_msg)

    ec.shared.update(
        {
            "ctx": ctx,
            "domain": effective_domain,
            "mark": mark,
            "trace_block": trace_block,
            "user_msg": user_msg,
            "payload": payload,
            "append_hint": lambda reply: A._append_pending_hint(reply, s),
            "tick_fn": A._chat_runtime_tick,
            "commit_turn": lambda result: A._v2_turn_commit(turn, result),
        }
    )

    # Context Manager：登记本轮执行态
    try:
        context_manager.update_execution(
            s,
            intent=legacy_resolved.intent,
            subcategory=legacy_resolved.subcategory,
            confidence=legacy_resolved.confidence,
            confidence_tier=legacy_resolved.confidence_tier,
            target=legacy_resolved.target,
            stage="pending" if legacy_resolved.requires_clarification else "running",
            updated_seq=max_seq + 1,
        )
        if legacy_resolved.focus_updated:
            db.add(s)
    except Exception:  # noqa: BLE001
        pass

    # ── ③ 仲裁 ─────────────────────────────────────────────────────────────
    dispatch_key = u.intent_key or "chat.answer"
    nav_action = (legacy_intent.entities or {}).get("pipeline_action")
    _quickgen_session = False
    if dispatch_key == "drama.generate" and getattr(s, "project_id", None):
        try:
            from app.models import Project

            _proj = db.get(Project, s.project_id)
            _quickgen_session = bool(_proj is not None and (_proj.settings or {}).get("origin") == "quickgen")
        except Exception:  # noqa: BLE001
            _quickgen_session = False
    if (
        legacy_resolved.requires_clarification
        and dispatch_key in ("drama.generate", "drama.pipeline")
        and nav_action != "navigate_workspace"
        and not _quickgen_session
    ):
        dispatch_key = "chat.clarify"
    if legacy_intent.intent == "ambiguous" and legacy_intent.missing_information:
        dispatch_key = "chat.clarify"
    if attachments and not (payload.content or "").strip():
        dispatch_key = "drama.generate"

    # ── ④ 分发 + ⑤ 执行 ─────────────────────────────────────────────────────
    result: ExecutorResult | None = None
    seen: set[str] = set()
    key = dispatch_key
    for _hop in range(4):
        if key in seen:
            break
        seen.add(key)
        ec.action = u.action
        try:
            result = executor_registry.dispatch(key, ec)
        except Exception as exc:  # noqa: BLE001
            try:
                A._handle_chat_handler_error(db, session_id, effective_domain, None, exc, turn=turn)
            except Exception:
                db.rollback()
            raise
        if ec.shared.get("response") is not None:
            return ec.shared["response"]
        if result is None:
            key = "chat.answer"
            continue
        if result.turn_result is not None:
            break
        if result.fallback_to:
            key = result.fallback_to
            continue
        break
    if result is None or result.turn_result is None:
        # 理论上不应发生：兜底走主对话
        if ec.shared.get("response") is not None:
            return ec.shared["response"]
        result = executor_registry.dispatch("chat.answer", ec)
        if ec.shared.get("response") is not None:
            return ec.shared["response"]

    # ── ⑥ 提交 ─────────────────────────────────────────────────────────────
    turn_result = result.turn_result
    if turn_result is not None:
        # 执行器（含复用的 Runtime/审批分支）返回的载荷统一补 v2 追踪字段，
        # 保证不同开关组合下 turn_trace 的 intent_key / domain / action 一致。
        if callable(turn_result.payload):
            _orig_payload = turn_result.payload

            def _payload_with_trace(task_obj=None, unified_obj=None, _orig=_orig_payload):
                data = dict(_orig(task_obj, unified_obj) or {})
                data.setdefault("turn_trace", trace_block())
                return data

            turn_result.payload = _payload_with_trace
        elif isinstance(turn_result.payload, dict):
            turn_result.payload = dict(turn_result.payload)
            turn_result.payload.setdefault("turn_trace", trace_block())
    assistant_msg = A._v2_turn_commit(turn, turn_result)
    return _response(user_msg, assistant_msg)
