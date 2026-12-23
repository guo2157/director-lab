"""RS3b：understand(turn, pendings) —— 一次请求的「理解」步骤。

流程：
1. 先跑确定性规则候选（candidates.understand_dry_run）；
2. 在规则层做确定性归一（视频工作流判定、目标控制影子提升、批量/返工生成、
   流程动作细化、音乐→MV 链路、领域兜底），得到规则结论；
3. 以下情形直接采用规则结果，不调用 LLM：
   - 按钮请求（payload.action 非空）；
   - unsafe 命中（chat.reject）；
   - 确定性视频工作流 / 下一步 / 目标控制 / 直生成 / 音乐 / MV / 联网搜索；
   - 携带明确动作的流程操作候选；
   - 单一高置信候选（≥0.9）且与挂起项无冲突；
   - 明确答复且仅一个挂起项；
   - 领域兜底（voice / series）到主对话；
4. 其余情形补调**一次** LLM（复用 intent_router.classify_intent，经模块属性调用，
   输入追加挂起项列表与规则候选），再把 LLM 结果与规则候选合并成最终结果。

约束：
- 只读会话、不写助手消息、不提交事务；
- 审计写入 turn_trace.v2_rules（含 requested_key 与是否调用 LLM）。
"""
from __future__ import annotations

import logging
import re
from typing import Any

from app.services import intent_router as ir
from app.services.chat.candidates import (
    INTENT_CHAT_ANSWER,
    INTENT_CHAT_CLARIFY,
    INTENT_CHAT_REJECT,
    INTENT_DRAMA_GOAL_CONTROL,
    INTENT_DRAMA_NEXT_STEP,
    INTENT_DRAMA_VIDEO_WORKFLOW,
    SOURCE_FALLBACK,
    reply_candidates,
    understand_dry_run,
)
from app.services.chat.turn import ChatTurn, Understanding

logger = logging.getLogger("director-lab.chat_understanding")

# classify_intent 的 intent 字段（粗粒度类别）→ 执行器 intent_key。
_LLM_INTENT_TO_KEY = {
    "unsafe": INTENT_CHAT_REJECT,
    "ambiguous": INTENT_CHAT_CLARIFY,
    "query": INTENT_CHAT_ANSWER,
    "analysis": INTENT_CHAT_ANSWER,
    "generate_request": "drama.generate",
    "pipeline_action": "drama.pipeline",
}

# 规则高置信阈值：单一高置信候选且与挂起项无冲突时直接采用。
_HIGH_CONF = 0.9
# LLM 低置信采纳门槛：规则层没有确定性区分度时，LLM ≥0.4 的判定即可采纳。
_LLM_LOW_CONF = 0.4

# 新视频创作请求（带修饰语或故事名）：用于判定视频工作流是否确定适用。
_NEW_VIDEO_RE = re.compile(
    r"(?:做|拍|写|策划|创作|制作|生成)(?:一部|一个|个|一段|一支|部)?"
    r"(.{1,14}?)(微电影|短片|短剧|动画片?|视频|电影|影片|剧本)"
)
_CLASSIFIER_JUNK = frozenset({"个", "部", "段", "支", "的", "一个", "一部", "一段"})

# 导航页请求：『打开合成页』『切换到导出页』等优先于同词的流程动作。
_NAV_PAGE_RE = re.compile(
    r"(?:打开|去|进入|切换到?|跳转|导航|帮我到|我要去).{0,12}"
    r"(?:页|页面|界面|面板|看板|工作区|列表|资产库)"
)
_MV_CHAIN_RE = re.compile(r"(?i)(?:\bmv\b|做成\s*mv|做成视频|做成音乐视频)")
_BATCH_ASSET_RE = re.compile(r"批量[^，。]{0,12}角色(?:图|三视图)$")
_BATCH_ASSET_EXCLUDE_RE = re.compile(r"第.{1,3}集|场景|道具|镜头|分镜")

_NEXT_STEP_TEXT_RE = re.compile(r"^\s*(?:下一步|继续下一步)\s*[。！!]?\s*$")
# 『看看生成的分镜图』等查看类请求不是直生成诉求。
_LOOKUP_RE = re.compile(
    r"^\s*(?:帮我|给我|我想)?(?:看看|看一下|看下|查看|查查|查一下|搜索|搜一下|显示|列出|打开|找一下|找找|看)"
)
# 『把歌词写进剧本』是写入动作，不是新视频创作。
_WRITE_INTO_SCRIPT_RE = re.compile(r"写(?:进|入|到).{0,6}剧本")
_VIDEO_NOUN_RE = re.compile(r"视频|短片|短剧|微电影|电影|动画")
_QUICK_GEN_RE = re.compile(
    r"(?:生成|画|绘制|制作|做|来)(?:一张|一幅|一个|张|幅)?.{0,16}(?:图片|图像|照片|插画|海报|头像|壁纸)"
)
_ASSET_GEN_RE = re.compile(
    r"(?:为|给|把).{0,24}(?:角色|人物|镜头|分镜|场景|道具|资产).{0,48}(?:生成|重绘|重做|出图|画|做|再生成)"
    r"|(?:生成|重绘|重做|补齐|更新).{0,16}(?:角色图|角色照|立绘|三视图|分镜图|场景图|道具图|镜头图)"
)


def _trace(turn: ChatTurn) -> dict | None:
    return turn.trace if isinstance(turn.trace, dict) else None


def _set_trace(turn: ChatTurn, key: str, value: Any) -> None:
    trace = _trace(turn)
    if trace is not None:
        trace[key] = value


def _rule_understanding(turn: ChatTurn, pendings: list) -> Understanding:
    try:
        return understand_dry_run(turn, pendings)
    except Exception:  # noqa: BLE001 规则候选失败不得影响本轮
        logger.warning("RS3b 规则候选抽取失败", exc_info=True)
        decision = getattr(turn, "domain_decision", None)
        return Understanding(
            domain=getattr(decision, "domain", None) or "drama",
            intent_key=INTENT_CHAT_ANSWER,
            source="fallback",
            fallback_to=INTENT_CHAT_ANSWER,
        )


def _pending_answer_reply_to(pendings: list, content: str) -> str | None:
    """明确答复且仅一个挂起项时返回该项 id，否则 None。"""
    if len(pendings) != 1:
        return None
    for cand in reply_candidates(pendings, content):
        if cand.intent_key == "pending.reply" and cand.reply_to:
            return cand.reply_to
    return None


def _button_request(turn: ChatTurn) -> bool:
    return bool((turn.action or "").strip())


def _conflicts_with_pending(rule: Understanding, pendings: list, reply_to: str | None) -> bool:
    """规则候选与挂起项是否冲突。"""
    if reply_to is not None:
        return False
    if not pendings:
        return False
    if rule.intent_key == "pending.reply":
        # 多挂起项或多个答复候选无法唯一定位 → 交给 LLM 仲裁
        return True
    pending_domains = {getattr(p, "domain", None) for p in pendings}
    pending_domains.discard(None)
    return bool(pending_domains and rule.domain and rule.domain not in pending_domains)


# ── 规则层确定性归一 ──────────────────────────────────────────────


def _looks_new_video_request(text: str) -> bool:
    if _WRITE_INTO_SCRIPT_RE.search(text or ""):
        return False
    for m in _NEW_VIDEO_RE.finditer(text or ""):
        mod = (m.group(1) or "").strip(" 的")
        if mod and mod not in _CLASSIFIER_JUNK:
            return True
    return False


def _video_workflow_deterministic(turn: ChatTurn, text: str) -> bool:
    """视频工作流是否确定适用（确定则零 LLM 直达，不确定则降权让位）。"""
    try:
        from app.services import video_workflow as vw

        session = getattr(turn, "session", None)
        state: dict = {}
        if session is not None:
            try:
                state = vw.get_workflow_state(session) or {}
            except Exception:  # noqa: BLE001 会话未持久化/无状态时按空闲处理
                state = {}
        stage = state.get("stage") or vw.STAGE_IDLE
        story = vw.extract_story_name(text)
        if vw.is_bare_script_request(text) and not _VIDEO_NOUN_RE.search(text):
            story = None
        new_video = bool(story) or _looks_new_video_request(text)
        if stage in (vw.STAGE_IDLE, vw.STAGE_SCRIPT_CONFIRMED):
            return new_video
        if vw.is_non_answer(text, vw.STAGE_ASK_STYLE) and not new_video:
            return False
        if stage in (vw.STAGE_ASK_STYLE, vw.STAGE_ASK_SOURCE):
            return not vw.is_non_answer(text, stage)
        return True
    except Exception:  # noqa: BLE001 工作流状态读取失败按不确定处理
        return False


def _is_batch_assets(text: str) -> bool:
    raw = (text or "").strip()
    return bool(_BATCH_ASSET_RE.search(raw)) and not bool(_BATCH_ASSET_EXCLUDE_RE.search(raw))


def _refine_action(text: str, action: str | None) -> str | None:
    """流程动作语义细化（复用 intent_router 规则结果，按语料口径归一动作名）。"""
    raw = (text or "").strip()
    if action in (None, "compose_video", "export_video", "navigate_workspace"):
        if _NAV_PAGE_RE.search(raw):
            return "navigate_workspace"
    if action in (None, "save_script") and re.search(r"(保存|存|提交|写入|更新).{0,4}剧本", raw):
        return "save_script"
    if action is None and re.search(r"(取消|终止|中止|停止).{0,12}(生成|任务|作业|渲染)", raw):
        return "cancel_job"
    if action == "analyze_script" and re.search(r"(解析|拆解)", raw) and "分析" not in raw and "剧本" not in raw:
        return "parse_script"
    if action == "compose_video" and "成片" in raw and "视频" not in raw:
        return "compose"
    if action == "export_video" and not re.search(r"(成片|视频|文件)", raw):
        return "export"
    return None


def _adjust_candidates(turn: ChatTurn, rule: Understanding) -> Understanding:
    """在规则候选上做确定性归一，返回新的规则层 Understanding。"""
    cands = [dict(c) for c in rule.candidates]
    text = (turn.content or "").strip()

    # 挂起项明确答复：保持候选不动，由仲裁层消费。
    if any(c.get("intent_key") == "pending.reply" for c in cands):
        return rule

    has_control = False
    ctrl = next(
        (
            c
            for c in cands
            if c.get("intent_key") == INTENT_DRAMA_GOAL_CONTROL and c.get("action")
        ),
        None,
    )
    if ctrl is not None:
        has_control = True
        ctrl["confidence"] = max(float(ctrl.get("confidence") or 0.0), 0.95)
        ctrl["source"] = "control"
        matched = str(ctrl.get("matched") or "")
        if matched.startswith("control_shadow:"):
            ctrl["matched"] = f"control:{ctrl.get('action')}"

    # 视频工作流：确定适用则提升；不确定则移除领域/线索候选，交给 LLM 或下级规则。
    vw_ok = _video_workflow_deterministic(turn, text)
    if vw_ok:
        for c in cands:
            if c.get("intent_key") == INTENT_DRAMA_VIDEO_WORKFLOW:
                c["confidence"] = 0.97
    else:
        cands = [
            c
            for c in cands
            if not (
                c.get("intent_key") == INTENT_DRAMA_VIDEO_WORKFLOW
                and (
                    str(c.get("matched") or "").startswith("domain:")
                    or str(c.get("matched") or "").startswith("cue:")
                )
            )
        ]

    # 音乐链路 MV：『写一首歌再做成MV』优先 mv.make。
    if _MV_CHAIN_RE.search(text) and any(c.get("intent_key") == "mv.make" for c in cands):
        for c in cands:
            if c.get("intent_key") == "mv.make":
                c["confidence"] = max(float(c.get("confidence") or 0.0), 0.96)

    # 流程动作细化：补充/纠正动作并把明确动作的流程候选提到高置信。
    pipe = next(
        (c for c in cands if c.get("intent_key") == "drama.pipeline" and c.get("source") != SOURCE_FALLBACK),
        None,
    )
    refined = _refine_action(text, pipe.get("action") if pipe else None) if not has_control else None
    if refined:
        if pipe is None:
            pipe = {
                "intent_key": "drama.pipeline",
                "confidence": 0.94,
                "source": "pipeline",
                "action": refined,
                "matched": f"v2_action:{refined}",
                "domain": None,
                "reply_to": None,
            }
            cands.append(pipe)
        else:
            pipe["action"] = refined
            pipe["confidence"] = max(float(pipe.get("confidence") or 0.0), 0.94)
            pipe["source"] = "pipeline"
            if not str(pipe.get("matched") or "").startswith("pipeline_action:"):
                pipe["matched"] = f"v2_action:{refined}"
    for c in cands:
        if c.get("intent_key") == "drama.pipeline" and c.get("action"):
            matched = str(c.get("matched") or "")
            if matched.startswith(("pipeline_action:", "intent:pipeline:", "v2_")):
                c["confidence"] = max(float(c.get("confidence") or 0.0), 0.94)

    # 直生成：有生成线索且非确定视频工作流 / 非媒体强候选 / 非目标控制时提升。
    media_strong = any(
        c.get("intent_key") in ("music.song", "mv.make")
        and float(c.get("confidence") or 0.0) >= 0.85
        for c in cands
    )
    gen = next((c for c in cands if c.get("intent_key") == "drama.generate"), None)
    if (
        gen is not None
        and not has_control
        and not media_strong
        and not vw_ok
        and not _LOOKUP_RE.search(text)
    ):
        gen["confidence"] = max(float(gen.get("confidence") or 0.0), 0.92)
        gen["source"] = "rule"
        gen["matched"] = "v2:generate"
        if _is_batch_assets(text):
            gen["action"] = "batch_assets"

    # 规则漏召回兜底：直生成图片 / 资产图请求确定性识别为 drama.generate（不调 LLM）。
    if (
        rule.source == "fallback"
        and not has_control
        and not vw_ok
        and not media_strong
        and not _LOOKUP_RE.search(text)
        and (_QUICK_GEN_RE.search(text) or _ASSET_GEN_RE.search(text))
    ):
        cands.append(
            {
                "intent_key": "drama.generate",
                "confidence": 0.95,
                "source": "rule",
                "action": None,
                "matched": "v2:generate_direct",
                "domain": None,
                "reply_to": None,
            }
        )

    cands.sort(
        key=lambda c: (
            -float(c.get("confidence") or 0.0),
            0 if c.get("source") != SOURCE_FALLBACK else 1,
            str(c.get("intent_key") or ""),
        )
    )
    top = cands[0] if cands else None
    fallback_only = top is None or top.get("source") == SOURCE_FALLBACK
    return Understanding(
        domain=rule.domain,
        intent_key=str(top.get("intent_key")) if top else INTENT_CHAT_ANSWER,
        action=(top.get("action") if top else None),
        target=None,
        reply_to=top.get("reply_to") if top else None,
        control=(ctrl.get("action") if ctrl else None),
        confidence=float(top.get("confidence") or 0.0) if top else 0.0,
        source="fallback" if fallback_only else "rules",
        missing=[],
        candidates=cands,
        fallback_to=INTENT_CHAT_ANSWER if fallback_only else None,
    )


def _normalize_domain(turn: ChatTurn, rule_domain: str, decision: Any, intent_key: str) -> str:
    matched = str(getattr(decision, "matched", None) or "")
    if matched in ("default_drama", "unknown", "focus", "recent") and intent_key in (
        INTENT_CHAT_ANSWER,
        INTENT_CHAT_REJECT,
    ):
        # 无项目上下文里的普通闲聊/拒绝归 general；绑定项目后仍服务短剧工作台。
        if getattr(getattr(turn, "session", None), "project_id", None):
            return "drama"
        if intent_key == INTENT_CHAT_ANSWER and re.search(
            r"项目|任务|镜头|资产|剧本|分镜|角色|场景|道具|剧集|工作台|进度",
            turn.content or "",
        ):
            return "drama"
        return "general"
    if matched in ("voice", "series") and intent_key == INTENT_CHAT_ANSWER:
        return "drama"
    if intent_key == "mv.make" and rule_domain == "music":
        return "mv"
    return rule_domain


def _needs_llm(
    turn: ChatTurn,
    rule: Understanding,
    pendings: list,
    reply_to: str | None,
) -> bool:
    if _button_request(turn):
        return False
    content = turn.content or ""
    if pendings:
        try:
            from app.services import review_confirmation as rc

            resolution = (rc.parse_confirmation_response(content) or {}).get("resolution")
            if resolution not in (None, "unclear") or rc.CANCEL_RE.search(content):
                return False
        except Exception:  # noqa: BLE001 确认解析失败时按原逻辑
            pass
    try:
        from app.services.chat.domain_router import parse_style_update_request

        if parse_style_update_request(content) is not None:
            return False
    except Exception:  # noqa: BLE001 风格解析失败时按原逻辑
        pass
    if rule.intent_key == INTENT_CHAT_REJECT:
        return False
    if rule.intent_key == "pending.reply" and reply_to is not None:
        return False
    if rule.intent_key == INTENT_DRAMA_GOAL_CONTROL:
        return False
    if rule.intent_key == INTENT_DRAMA_VIDEO_WORKFLOW:
        return False
    if rule.intent_key in (
        INTENT_DRAMA_NEXT_STEP,
        "drama.generate",
        "music.song",
        "mv.make",
        "general.search",
    ):
        return False
    if rule.intent_key == "drama.pipeline" and rule.action:
        return False
    top = rule.candidates[0] if rule.candidates else None
    matched = str((top or {}).get("matched") or "")
    # voice / series 等领域的兜底答复：由主对话执行器委派领域处理器，不调 LLM。
    if rule.intent_key == INTENT_CHAT_ANSWER and matched.startswith("domain:") and matched.endswith(":fallback"):
        return False
    if rule.source == "fallback":
        return True
    if rule.confidence >= _HIGH_CONF:
        return _conflicts_with_pending(rule, pendings, reply_to)
    return True


def _recent_messages(turn: ChatTurn, max_seq: int | None = None) -> list[dict]:
    try:
        from sqlalchemy import func, select

        from app.models import AgentMessage

        db, session_id = turn.db, turn.session_id
        if max_seq is None:
            max_seq = (
                db.scalar(
                    select(func.max(AgentMessage.seq)).where(
                        AgentMessage.session_id == session_id
                    )
                )
                or 0
            )
        rows = db.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.role.in_(("user", "assistant")),
                AgentMessage.seq <= max_seq,
            )
            .order_by(AgentMessage.seq.desc())
            .limit(10)
        ).all()
        return [{"role": m.role, "content": m.content} for m in reversed(rows)]
    except Exception:  # noqa: BLE001 历史读取失败不影响分类
        return []


def _context_hint(turn: ChatTurn, rule: Understanding, pendings: list) -> str | None:
    parts: list[str] = []
    if pendings:
        lines = ["当前挂起的待确认事项（用户可能在答复其中之一）："]
        for p in pendings:
            lines.append(
                f"- id={getattr(p, 'id', '')} kind={getattr(p, 'kind', '')} "
                f"domain={getattr(p, 'domain', '')} 标签={getattr(p, 'label', '')} "
                f"问题={getattr(p, 'question', '')}"
            )
        parts.append("\n".join(lines))
    if rule.candidates:
        lines = ["规则候选（按置信度排序，可能不正确，请结合上下文判断）："]
        for c in rule.candidates[:6]:
            lines.append(
                f"- {c.get('intent_key')} 置信度={c.get('confidence')} "
                f"来源={c.get('source')} 动作={c.get('action') or '-'} "
                f"规则={c.get('matched') or '-'}"
            )
        parts.append("\n".join(lines))
    try:
        from app.services import context_manager

        ctx = context_manager.load_context(turn.session)
        focus = context_manager.validate_focus(
            turn.db, turn.session, current_seq=_max_seq(turn) + 1
        )
        hint = context_manager.build_focus_hint(
            focus, getattr(ctx, "operation", None), getattr(ctx, "execution", None)
        )
        if hint:
            parts.append(hint)
    except Exception:  # noqa: BLE001 上下文提示失败不影响分类
        pass
    return "\n\n".join(parts) if parts else None


def _inc_llm_calls(turn: ChatTurn) -> None:
    trace = _trace(turn)
    if trace is not None:
        trace["llm_calls"] = int(trace.get("llm_calls") or 0) + 1


def _call_llm_once(
    turn: ChatTurn, rule: Understanding, pendings: list
) -> tuple[Any, Any]:
    """调用一次 classify_intent 并解析；返回 (intent, resolved)。"""
    from app.services.intent_resolver import resolve_intent

    content = turn.content or ""
    recent = _recent_messages(turn)
    hint = _context_hint(turn, rule, pendings)
    fast = ir.apply_fast_path_rules(content)
    if fast is not None:
        intent = fast
    else:
        if turn.remaining_budget() <= 1:
            from app.services.errors import biz_error

            raise biz_error(
                code="chat_budget_exceeded",
                http=504,
                message="本次请求超出时间预算，请重试",
            )
        _inc_llm_calls(turn)
        intent = ir.classify_intent(
            content,
            recent_messages=recent,
            session_summary=getattr(turn.session, "summary", None),
            focus_hint=hint,
            has_valid_context=bool(pendings or recent),
            timeout=turn.llm_timeout(),
        )
    try:
        max_seq = _max_seq(turn)
        resolved = resolve_intent(turn.db, turn.session, content, intent, current_seq=max_seq + 1)
    except Exception:  # noqa: BLE001 解析失败不影响分类结果
        logger.warning("RS3b 意图解析失败", exc_info=True)
        resolved = None
    return intent, resolved


def _max_seq(turn: ChatTurn) -> int:
    try:
        from sqlalchemy import func, select

        from app.models import AgentMessage

        return int(
            turn.db.scalar(
                select(func.max(AgentMessage.seq)).where(
                    AgentMessage.session_id == turn.session_id
                )
            )
            or 0
        )
    except Exception:  # noqa: BLE001
        return 0


def _llm_intent_key(intent: Any) -> tuple[str, str | None]:
    """把 classify_intent 结果映射为 (intent_key, action)。"""
    raw = getattr(intent, "intent", None) or "query"
    key = _LLM_INTENT_TO_KEY.get(raw, INTENT_CHAT_ANSWER)
    entities = getattr(intent, "entities", None) or {}
    action = entities.get("pipeline_action") if isinstance(entities, dict) else None
    return key, action


def _merge(
    rule: Understanding,
    llm_key: str,
    llm_action: str | None,
    llm_conf: float,
) -> list[dict]:
    merged = [dict(c) for c in rule.candidates]
    merged.append(
        {
            "intent_key": llm_key,
            "confidence": round(float(llm_conf), 3),
            "source": "llm",
            "action": llm_action,
            "matched": "llm:classify_intent",
            "domain": None,
            "reply_to": None,
        }
    )
    merged.sort(
        key=lambda c: (
            -float(c.get("confidence") or 0.0),
            0 if c.get("source") != SOURCE_FALLBACK else 1,
            str(c.get("intent_key") or ""),
        )
    )
    return merged


def _confidence(intent: Any) -> float:
    try:
        return float(getattr(intent, "confidence", 0.0) or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def _finalize(turn: ChatTurn, u: Understanding) -> Understanding:
    _set_trace(turn, "v2_rules", _audit(u))
    trace = _trace(turn)
    if trace is not None:
        trace["domain"] = u.domain
        trace["intent_key"] = u.intent_key
        trace["action"] = u.action
    return u


def understand(turn: ChatTurn, pendings: list | None = None) -> Understanding:
    """理解一轮请求：规则候选 + 必要时一次 LLM；返回合并后的 Understanding。"""
    pendings = list(pendings or ())
    raw = _rule_understanding(turn, pendings)
    reply_to = _pending_answer_reply_to(pendings, turn.content or "")
    rule = _adjust_candidates(turn, raw)
    decision = getattr(turn, "domain_decision", None)

    # 按钮请求：确定性直达，不调用 LLM；下一步按钮映射到 drama.next_step。
    if _button_request(turn):
        action = (turn.action or "").strip()
        if action == "next_step":
            btn_domain = rule.domain if rule.domain in ("drama", "general", "music", "mv") else (
                getattr(decision, "domain", None) or "drama"
            )
            u = Understanding(
                domain=btn_domain,
                intent_key=INTENT_DRAMA_NEXT_STEP,
                action="next_step",
                confidence=1.0,
                source="button",
                candidates=list(rule.candidates),
                requested_key=INTENT_DRAMA_NEXT_STEP,
            )
            return _finalize(turn, u)

    if not _needs_llm(turn, rule, pendings, reply_to):
        final_domain = _normalize_domain(turn, rule.domain, decision, rule.intent_key)
        u = Understanding(
            domain=final_domain,
            intent_key=rule.intent_key,
            action=rule.action,
            target=rule.target,
            reply_to=(reply_to if reply_to is not None else rule.reply_to),
            control=rule.control,
            confidence=rule.confidence,
            source=rule.source,
            missing=list(rule.missing),
            candidates=list(rule.candidates),
            fallback_to=rule.fallback_to,
            intent=rule.intent,
            resolved=rule.resolved,
            control_payload=rule.control_payload,
            requested_key=rule.intent_key,
        )
        return _finalize(turn, u)

    try:
        intent, resolved = _call_llm_once(turn, rule, pendings)
    except Exception as exc:  # noqa: BLE001 LLM 失败退回规则结果，不改变可用性
        from fastapi import HTTPException

        if isinstance(exc, HTTPException):
            raise
        logger.warning("RS3b LLM 意图识别失败，退回规则结果", exc_info=True)
        final_domain = _normalize_domain(turn, rule.domain, decision, rule.intent_key)
        u = Understanding(
            domain=final_domain,
            intent_key=rule.intent_key,
            action=rule.action,
            target=rule.target,
            reply_to=rule.reply_to,
            control=rule.control,
            confidence=rule.confidence,
            source=rule.source,
            missing=list(rule.missing),
            candidates=list(rule.candidates),
            fallback_to=rule.fallback_to,
            intent=None,
            resolved=None,
            control_payload=rule.control_payload,
            requested_key=rule.intent_key,
        )
        return _finalize(turn, u)

    llm_key, llm_action = _llm_intent_key(intent)
    llm_conf = _confidence(intent)

    top = rule.candidates[0] if rule.candidates else None
    matched = str((top or {}).get("matched") or "")
    rule_generic = bool(
        rule.source == "fallback"
        or matched.startswith("cue:")
        or matched in ("domain:default_drama", "domain:unknown")
        or (rule.intent_key == INTENT_CHAT_ANSWER and rule.confidence < _HIGH_CONF)
    )
    use_llm = bool(
        (rule_generic and llm_conf >= _LLM_LOW_CONF)
        or (llm_conf >= _HIGH_CONF and (rule_generic or llm_conf > rule.confidence))
    )
    if use_llm:
        final_key = llm_key
        final_action = llm_action
        final_conf = llm_conf
        final_source = "llm"
        final_reply_to = None
        final_control = rule.control
        if final_key == INTENT_CHAT_CLARIFY and not getattr(intent, "missing_information", None):
            final_conf = max(llm_conf, 0.7)
    else:
        final_key = rule.intent_key
        final_action = rule.action
        final_conf = rule.confidence
        final_source = rule.source
        final_reply_to = rule.reply_to
        final_control = rule.control

    if final_key == INTENT_CHAT_REJECT:
        final_action = final_action or "reject"
    if final_key == INTENT_CHAT_CLARIFY:
        final_action = None

    final_domain = _normalize_domain(turn, rule.domain, decision, final_key)
    merged = _merge(rule, llm_key, llm_action, llm_conf)
    missing = (
        list(getattr(intent, "missing_information", None) or [])
        if final_key == INTENT_CHAT_CLARIFY
        else []
    )
    fallback_to = rule.fallback_to
    if final_key != INTENT_CHAT_ANSWER and fallback_to == INTENT_CHAT_ANSWER:
        fallback_to = None
    u = Understanding(
        domain=final_domain,
        intent_key=final_key,
        action=final_action,
        target=rule.target,
        reply_to=final_reply_to,
        control=final_control,
        confidence=final_conf,
        source=final_source,
        missing=missing,
        candidates=merged,
        fallback_to=fallback_to,
        intent=intent,
        resolved=resolved,
        control_payload=rule.control_payload,
        requested_key=rule.intent_key,
    )
    return _finalize(turn, u)


def _audit(u: Understanding) -> dict:
    return {
        "domain": u.domain,
        "intent_key": u.intent_key,
        "action": u.action,
        "target": u.target,
        "reply_to": u.reply_to,
        "control": u.control,
        "confidence": round(float(u.confidence), 3),
        "source": u.source,
        "missing": list(u.missing),
        "candidates": [dict(c) for c in u.candidates],
        "fallback_to": u.fallback_to,
        "requested_key": u.requested_key,
        "llm": u.intent is not None,
    }


__all__ = ["understand"]
