"""RS3a：规则候选抽取（只读影子）。

本模块只做确定性规则候选生成，供 Understanding 审计与后续 RS3b/RS4 使用：
- 不调用 LLM，不读写数据库，不修改任何全局开关；
- 复用 domain_router / intent_router / agent_runtime_router 既有判定，不改其实现；
- 候选只是可能意图集合，不参与当前 v1 路由，不改变线上行为。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from app.services import agent_runtime_router as runtime_router
from app.services import review_confirmation as rc
from app.services.chat.domain_router import (
    DOMAIN_CLARIFY,
    DOMAIN_DRAMA,
    DOMAIN_GENERAL,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_SERIES,
    DOMAIN_VOICE,
    decide_domain,
)
from app.services.intent_router import _pipeline_action_of, apply_fast_path_rules

INTENT_CHAT_ANSWER = "chat.answer"
INTENT_CHAT_CLARIFY = "chat.clarify"
INTENT_CHAT_REJECT = "chat.reject"
INTENT_CHAT_BUDGET = "chat.budget_exhausted"
INTENT_DRAMA_PIPELINE = "drama.pipeline"
INTENT_DRAMA_GENERATE = "drama.generate"
INTENT_DRAMA_NEXT_STEP = "drama.next_step"
INTENT_DRAMA_VIDEO_WORKFLOW = "drama.video_workflow"
INTENT_DRAMA_GOAL_CONTROL = "drama.goal_control"
INTENT_MUSIC_SONG = "music.song"
INTENT_MV_MAKE = "mv.make"
INTENT_GENERAL_SEARCH = "general.search"
# 挂起项答复在进入执行器前由仲裁层消费，不属于执行器注册表。
INTENT_PENDING_REPLY = "pending.reply"

SOURCE_DOMAIN = "domain"
SOURCE_INTENT = "intent"
SOURCE_PIPELINE = "pipeline"
SOURCE_CONTROL = "control"
SOURCE_REPLY = "reply"
SOURCE_FALLBACK = "fallback"

_REGEN_ACTIONS = frozenset(
    {
        "regenerate_asset",
        "regenerate_shot",
        "replace_asset",
        "adopt_candidate",
        "list_candidates",
    }
)

_NEXT_STEP_RE = re.compile(r"^\s*(?:下一步|继续下一步)\s*[。！!]?\s*$")
_GENERATE_CUE_RE = re.compile(
    r"生成|补齐|补全|补上|重做|重绘|重新生成|出图|批量"
    r"|(?:角色|场景|道具|分镜|镜头|视频|图).{0,6}(?:补齐|补全|补上|生成|重绘)"
)
_PIPELINE_CUE_RE = re.compile(
    r"解析|分析|合成|导出|保存|新建|审核|确认|进度|状态|任务|剧本"
    r"|第\s*[0-9一二三四五六七八九十]+\s*(?:镜|场|集)|分镜|镜头|资产"
)
_VIDEO_CUE_RE = re.compile(r"视频|短片|微电影|动画|成片|短剧|剧本")


@dataclass(frozen=True)
class Candidate:
    """一条规则候选：意图键 + 置信度 + 可审计来源。"""

    intent_key: str
    confidence: float
    source: str
    action: str | None = None
    matched: str | None = None
    domain: str | None = None
    reply_to: str | None = None

    def as_dict(self) -> dict:
        return {
            "intent_key": self.intent_key,
            "confidence": round(float(self.confidence), 3),
            "source": self.source,
            "action": self.action,
            "matched": self.matched,
            "domain": self.domain,
            "reply_to": self.reply_to,
        }


def _domain_decision_from_ctx(text: str, ctx: Any) -> Any:
    decision = getattr(ctx, "domain_decision", None)
    if decision is not None:
        return decision
    if ctx is None:
        return decide_domain(text or "")
    return decide_domain(
        text or "",
        has_audio_attachment=bool(getattr(ctx, "has_audio_attachment", False)),
        mentions_video_or_picture=bool(getattr(ctx, "mentions_video_or_picture", False)),
        focus_domain=getattr(ctx, "focus_domain", None),
        pending_domains=tuple(getattr(ctx, "pending_domains", ()) or ()),
        recent_domains=tuple(getattr(ctx, "recent_domains", ()) or ()),
    )


def domain_candidates(text: str, ctx: Any) -> list[Candidate]:
    """由 domain_router 的既有判定生成领域主候选与低置信备选。"""
    raw = text or ""
    try:
        decision = _domain_decision_from_ctx(raw, ctx)
    except Exception:
        return []
    if decision is None:
        return []

    domain = getattr(decision, "domain", None) or ""
    matched = getattr(decision, "matched", None) or "unknown"
    strong = bool(getattr(decision, "strong", False))
    out: list[Candidate] = []

    def add(intent_key: str, confidence: float, tag: str | None = None, action: str | None = None):
        out.append(
            Candidate(
                intent_key=intent_key,
                confidence=confidence,
                source=SOURCE_DOMAIN,
                action=action,
                matched=tag or f"domain:{matched}",
                domain=domain or None,
            )
        )

    if domain == DOMAIN_GENERAL:
        if matched in ("web_search", "web_search_bare") or getattr(decision, "wants_web_search", False):
            add(INTENT_GENERAL_SEARCH, 0.95)
        else:
            add(INTENT_CHAT_ANSWER, 0.75)
    elif domain == DOMAIN_MV:
        add(INTENT_MV_MAKE, 0.9)
    elif domain == DOMAIN_MUSIC:
        if matched == "music_chain_mv":
            add(INTENT_MUSIC_SONG, 0.85)
            add(INTENT_MV_MAKE, 0.6)
        else:
            add(INTENT_MUSIC_SONG, 0.9)
    elif domain in (DOMAIN_VOICE, DOMAIN_SERIES):
        # 执行器注册表暂无 voice/series 专用键，按计划兜底到主对话。
        add(INTENT_CHAT_ANSWER, 0.55, tag=f"domain:{matched}:fallback")
    elif domain == DOMAIN_CLARIFY:
        add(INTENT_CHAT_CLARIFY, 0.85)
    elif domain == DOMAIN_DRAMA:
        if matched in ("drama_anchor", "drama"):
            add(INTENT_DRAMA_VIDEO_WORKFLOW, 0.8)
        elif matched in ("single_pending", "focus", "recent"):
            add(INTENT_DRAMA_VIDEO_WORKFLOW, 0.6)
        elif matched == "default_drama":
            add(INTENT_CHAT_ANSWER, 0.5)
        # 领域强规则只说明“在短剧域”，具体动作类型由轻量线索拆成候选，低置信并记规则名。
        if _NEXT_STEP_RE.search(raw):
            add(INTENT_DRAMA_NEXT_STEP, 0.8, tag="cue:next_step")
        if _GENERATE_CUE_RE.search(raw):
            add(INTENT_DRAMA_GENERATE, 0.6 if strong else 0.45, tag="cue:generate")
        if _PIPELINE_CUE_RE.search(raw):
            add(INTENT_DRAMA_PIPELINE, 0.55 if strong else 0.45, tag="cue:pipeline")
        if _VIDEO_CUE_RE.search(raw):
            add(INTENT_DRAMA_VIDEO_WORKFLOW, 0.55, tag="cue:video")
    if _NEXT_STEP_RE.search(raw) and not any(
        c.intent_key == INTENT_DRAMA_NEXT_STEP for c in out
    ):
        add(INTENT_DRAMA_NEXT_STEP, 0.8, tag="cue:next_step")
    return out


def intent_candidates(text: str) -> list[Candidate]:
    """包装 intent_router 规则快路径：命中映射为意图候选，未命中给低置信兜底候选。"""
    raw = text or ""
    try:
        hit = apply_fast_path_rules(raw)
    except Exception:
        hit = None
    if hit is None:
        return [
            Candidate(
                intent_key=INTENT_CHAT_ANSWER,
                confidence=0.3,
                source=SOURCE_FALLBACK,
                matched="fast_path:miss",
            )
        ]

    intent = getattr(hit, "intent", None)
    subcategory = getattr(hit, "subcategory", None) or ""
    entities = getattr(hit, "entities", None) or {}
    action = entities.get("pipeline_action") if isinstance(entities, dict) else None
    if intent == "unsafe":
        return [
            Candidate(
                intent_key=INTENT_CHAT_REJECT,
                confidence=0.98,
                source=SOURCE_INTENT,
                action="reject",
                matched="intent:unsafe",
            )
        ]
    if intent == "query":
        return [
            Candidate(
                intent_key=INTENT_CHAT_ANSWER,
                confidence=0.9,
                source=SOURCE_INTENT,
                matched=f"intent:query:{subcategory}" if subcategory else "intent:query",
            )
        ]
    if intent == "generate_request":
        return [
            Candidate(
                intent_key=INTENT_DRAMA_GENERATE,
                confidence=0.85,
                source=SOURCE_INTENT,
                matched=f"intent:generate_request:{subcategory}" if subcategory else "intent:generate_request",
            )
        ]
    if intent == "pipeline_action":
        if action in _REGEN_ACTIONS:
            # 返工动作只识别出动作、尚未解析目标实体，v1 会先澄清；两条都列为候选。
            return [
                Candidate(
                    intent_key=INTENT_CHAT_CLARIFY,
                    confidence=0.75,
                    source=SOURCE_INTENT,
                    action=str(action),
                    matched=f"intent:regen:{action}",
                ),
                Candidate(
                    intent_key=INTENT_DRAMA_GENERATE,
                    confidence=0.55,
                    source=SOURCE_INTENT,
                    action=str(action),
                    matched=f"intent:regen:{action}",
                ),
            ]
        if action:
            conf = 0.92 if action == "navigate_workspace" else 0.86
            return [
                Candidate(
                    intent_key=INTENT_DRAMA_PIPELINE,
                    confidence=conf,
                    source=SOURCE_INTENT,
                    action=str(action),
                    matched=f"intent:pipeline:{action}",
                )
            ]
    return []


def pipeline_candidates(text: str) -> list[Candidate]:
    """包装 intent_router._pipeline_action_of，单独输出流程动作候选。"""
    try:
        action = _pipeline_action_of(text or "")
    except Exception:
        action = None
    if not action:
        return []
    return [
        Candidate(
            intent_key=INTENT_DRAMA_PIPELINE,
            confidence=0.9 if action == "navigate_workspace" else 0.88,
            source=SOURCE_PIPELINE,
            action=action,
            matched=f"pipeline_action:{action}",
        )
    ]


def _shadow_control_action(text: str) -> str | None:
    """开关关闭时的影子探针：只复用既有短语表，不改开关、不返回给线上裁决。"""
    raw = (text or "").strip()
    if len(raw) <= 24:
        for action, phrases in getattr(runtime_router, "_CONTROL_PATTERNS", ()):
            if raw in phrases:
                return action
    regex = getattr(runtime_router, "_BUDGET_RAISE_RE", None)
    if regex is not None and regex.search(raw):
        return "raise_budget"
    return None


def control_candidates(text: str) -> list[Candidate]:
    """包装 detect_control / detect_budget_raise；开关关闭时补低置信影子探针。"""
    raw = text or ""
    out: list[Candidate] = []
    try:
        action = runtime_router.detect_control(raw, has_active_goal=True)
    except Exception:
        action = None
    if action:
        out.append(
            Candidate(
                intent_key=INTENT_DRAMA_GOAL_CONTROL,
                confidence=0.95,
                source=SOURCE_CONTROL,
                action=str(action),
                matched=f"control:{action}",
            )
        )
    try:
        budget = runtime_router.detect_budget_raise(raw)
    except Exception:
        budget = None
    if budget:
        out.append(
            Candidate(
                intent_key=INTENT_DRAMA_GOAL_CONTROL,
                confidence=0.9,
                source=SOURCE_CONTROL,
                action="raise_budget",
                matched="control:budget_raise",
            )
        )
    if not out:
        shadow = _shadow_control_action(raw)
        if shadow:
            out.append(
                Candidate(
                    intent_key=INTENT_DRAMA_GOAL_CONTROL,
                    confidence=0.5,
                    source=SOURCE_CONTROL,
                    action=shadow,
                    matched=f"control_shadow:{shadow}",
                )
            )
    return out


def _reply_action(item: Any, text: str) -> str | None:
    expects = tuple(getattr(item, "expects", ()) or ())
    if not expects:
        return None
    raw = (text or "").strip()
    if not raw:
        return None
    if "cancel" in expects and rc.CANCEL_RE.search(raw):
        return "cancel"
    parsed = rc.parse_confirmation_response(raw)
    resolution = parsed.get("resolution")
    if resolution in expects and resolution in ("approve", "reject", "revise", "defer"):
        return str(resolution)
    if "answer" in expects or "select" in expects:
        # 查询/流程/返工等明确规则动作不当作对挂起项的答复。
        try:
            fast = apply_fast_path_rules(raw)
        except Exception:
            fast = None
        if fast is not None:
            return None
        if not bool(getattr(item, "answerable", False)):
            return None
        if "select" in expects and re.match(r"^\s*(?:\d+|[A-Za-z])\s*$", raw):
            return "select"
        return "answer"
    return None


def reply_candidates(pendings: Iterable[Any] | None, text: str) -> list[Candidate]:
    """由各挂起项的 expects 生成明确答复候选；多挂起项时各自保留 reply_to。"""
    items = list(pendings or ())
    if not items:
        return []
    out: list[Candidate] = []
    conf = 0.9 if len(items) == 1 else 0.7
    for item in items:
        action = _reply_action(item, text)
        if not action:
            continue
        out.append(
            Candidate(
                intent_key=INTENT_PENDING_REPLY,
                confidence=conf if len(items) == 1 else 0.7,
                source=SOURCE_REPLY,
                action=action,
                matched=f"pending:{getattr(item, 'kind', 'unknown')}:{action}",
                domain=getattr(item, "domain", None),
                reply_to=getattr(item, "id", None),
            )
        )
    return out


def _merge_candidates(candidates: Iterable[Candidate]) -> list[Candidate]:
    """按 intent_key 合并，保留最高置信度候选；同键不同动作仍保留在主候选内审计。"""
    best: dict[str, Candidate] = {}
    order: list[str] = []
    for cand in candidates:
        if not cand.intent_key:
            continue
        prev = best.get(cand.intent_key)
        if prev is None:
            best[cand.intent_key] = cand
            order.append(cand.intent_key)
            continue
        # 同键取更高置信度；置信度相同优先保留非兜底来源。
        if (cand.confidence, 0 if cand.source == SOURCE_FALLBACK else 1) > (
            prev.confidence,
            0 if prev.source == SOURCE_FALLBACK else 1,
        ):
            best[cand.intent_key] = cand
    merged = [best[key] for key in order]
    merged.sort(key=lambda c: (-c.confidence, order.index(c.intent_key)))
    return merged


def _audit_dict(understanding: Any) -> dict:
    return {
        "domain": understanding.domain,
        "intent_key": understanding.intent_key,
        "action": understanding.action,
        "target": understanding.target,
        "reply_to": understanding.reply_to,
        "control": understanding.control,
        "confidence": round(float(understanding.confidence), 3),
        "source": understanding.source,
        "missing": list(understanding.missing),
        "candidates": [dict(c) for c in understanding.candidates],
        "fallback_to": understanding.fallback_to,
    }


def understand_dry_run(turn: Any, pendings: Iterable[Any] | None = None) -> "Understanding":
    """只跑规则候选合并（不调 LLM、不写库），并把审计结果写入 turn_trace.v2_rules。"""
    from app.services.chat.turn import Understanding

    text = getattr(turn, "content", "") or ""
    decision = getattr(turn, "domain_decision", None)
    domain = getattr(decision, "domain", None) or DOMAIN_DRAMA

    raw_candidates: list[Candidate] = []
    raw_candidates.extend(domain_candidates(text, turn))
    raw_candidates.extend(intent_candidates(text))
    raw_candidates.extend(pipeline_candidates(text))
    raw_candidates.extend(control_candidates(text))
    raw_candidates.extend(reply_candidates(pendings, text))
    merged = _merge_candidates(raw_candidates)

    top = merged[0] if merged else None
    reply_ids = {c.reply_to for c in merged if c.reply_to}
    reply_to = next(iter(reply_ids)) if len(reply_ids) == 1 else None
    control = next(
        (c.action for c in merged if c.intent_key == INTENT_DRAMA_GOAL_CONTROL and c.action),
        None,
    )
    fallback_only = top is None or top.source == SOURCE_FALLBACK
    understanding = Understanding(
        domain=domain,
        intent_key=top.intent_key if top else INTENT_CHAT_ANSWER,
        action=top.action if top else None,
        target=None,
        reply_to=reply_to,
        control=control,
        confidence=top.confidence if top else 0.0,
        source="fallback" if fallback_only else "rules",
        missing=[],
        candidates=[c.as_dict() for c in merged],
        fallback_to=INTENT_CHAT_ANSWER if fallback_only else None,
    )
    trace = getattr(turn, "trace", None)
    if isinstance(trace, dict):
        trace["v2_rules"] = _audit_dict(understanding)
    return understanding


__all__ = [
    "Candidate",
    "control_candidates",
    "domain_candidates",
    "intent_candidates",
    "pipeline_candidates",
    "reply_candidates",
    "understand_dry_run",
]
