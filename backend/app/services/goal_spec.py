"""GoalSpec：把用户的一句话解析成结构化目标（Phase C · C2）。

这是 Phase C 中**唯一允许使用 LLM** 的地方：LLM 只负责把模糊表述解析成目标，
计划结构完全由代码生成（planner），执行由工具目录（agent_tool_catalog）落地。

纪律：
- 规则优先：命中确定性中文规则时不调用 LLM（source="rules"）
- LLM 兜底：只有规则无法确定 target_stage 时才调用，输出必须经 Pydantic 校验
- 校验失败 / LLM 超时 / 置信度不足 / scope 里的 id 不属于当前项目 → Clarification
- 不猜测：目标不唯一或无法定位时向用户澄清，不执行任何生成

与 Phase B 的关系：agent_runtime_router.should_use_runtime 的接管判定迁移到这里，
由 parse_goal_spec 统一维护（单目标生成、非生产类请求仍不接管）。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy.orm import Session

from app.services.production_dag import (
    STAGE_ASSETS,
    STAGE_CLIPS,
    STAGE_COMPOSE,
    STAGE_EXPORT,
    STAGE_KEYFRAMES,
    STAGE_PARSE,
    STAGE_PARSE_CONFIRM,
)

# ── 常量 ──────────────────────────────────────────────────────────────

# 可作为目标终点的阶段（script / script_review 需要人工写剧本，不作为自动目标）
GOAL_TARGET_STAGES: tuple[str, ...] = (
    STAGE_PARSE,
    STAGE_PARSE_CONFIRM,
    STAGE_ASSETS,
    STAGE_KEYFRAMES,
    STAGE_CLIPS,
    STAGE_COMPOSE,
    STAGE_EXPORT,
)

GoalStage = Literal[
    "parse", "parse_confirm", "assets", "keyframes", "clips", "compose", "export"
]
EntityType = Literal["character", "scene", "prop"]

STAGE_LABELS: dict[str, str] = {
    STAGE_PARSE: "解析剧本",
    STAGE_PARSE_CONFIRM: "确认解析结果",
    STAGE_ASSETS: "生成角色/场景/道具资产",
    STAGE_KEYFRAMES: "生成分镜图",
    STAGE_CLIPS: "生成分镜视频（含音频）",
    STAGE_COMPOSE: "合成成片",
    STAGE_EXPORT: "导出成片",
}

# 目标阶段判定优先级：同一句话提到多个阶段时，取最靠后的那个作为目标
# （"生成分镜图再合成视频" 的目标是合成，"导出视频" 不能被 "视频" 抢成 clips）
_STAGE_PRIORITY: tuple[str, ...] = (
    STAGE_EXPORT,
    STAGE_COMPOSE,
    STAGE_CLIPS,
    STAGE_KEYFRAMES,
    STAGE_ASSETS,
    STAGE_PARSE_CONFIRM,
    STAGE_PARSE,
)

_STAGE_KEYWORDS: dict[str, tuple[str, ...]] = {
    STAGE_EXPORT: ("导出", "成片导出", "下载成片"),
    STAGE_COMPOSE: ("合成", "拼接", "合到一起", "合起来"),
    STAGE_CLIPS: ("分镜视频", "视频片段", "视频", "clip", "片段"),
    STAGE_KEYFRAMES: ("分镜图", "关键帧", "分镜画面", "分镜"),
    STAGE_ASSETS: ("资产", "角色", "人物", "场景", "道具", "定妆图", "基准图", "锚定图"),
    STAGE_PARSE_CONFIRM: ("确认解析", "确认分析", "采纳解析", "应用解析"),
    STAGE_PARSE: ("解析剧本", "分析剧本", "拆解剧本", "解析一下", "分析一下"),
}

# 否定/暂缓表达：命中的阶段不进入目标候选，并写入 stop_before
_NEGATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(视频|分镜视频|片段|clip)[^，。；,;]{0,6}(先|暂时|暂)?(别|不要|不用|先不)(动|生成|做|管)"),
    re.compile(r"(先|暂时|暂)?(别|不要|不用|先不)(动|生成|做|管)[^，。；,;]{0,4}(视频|分镜视频|片段)"),
    re.compile(r"(合成|导出)[^，。；,;]{0,4}(先|暂时|暂)?(别|不要|不用|先不)(动|做|管)"),
    re.compile(r"(分镜图|关键帧)[^，。；,;]{0,6}(先|暂时|暂)?(别|不要|不用|先不)(动|生成|做)"),
    # 反序否定（F5 评测发现）：「先不要合成」「暂时别做视频」「分镜图先别生成」之外，
    # 否定词在前、阶段词在后的常见语序（如「只做到分镜视频，先不要合成」）。
    # (?<!要) 防止把「要不要做视频」的「不要」误判为否定。
    re.compile(
        r"(?<!要)(先|暂时|暂)?(别|不要|不用|先不)(动|生成|做|管)?[^，。；,;]{0,4}"
        r"(分镜视频|视频片段|视频|片段|分镜图|关键帧|分镜画面|分镜|合成|导出|资产|角色|场景|道具)"
    ),
)

_ALL_KEYWORDS = ("所有", "全部", "都", "批量", "每个", "各个", "整套", "全流程", "整条")
_REGENERATE_KEYWORDS = ("重做", "重新生成", "重生成", "重绘", "重跑", "再来一遍", "重新做")

_ENTITY_TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "character": ("角色", "人物"),
    "scene": ("场景",),
    "prop": ("道具",),
}

_EPISODE_RE = re.compile(r"第\s*([0-9一二三四五六七八九十百]+)\s*集")
_CN_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_ENTITY_ID_RE = re.compile(r"\b(?:chr|scn|prp)_[A-Za-z0-9]+")
_SHOT_ID_RE = re.compile(r"\bsht_[A-Za-z0-9]+")
_SINGLE_SHOT_RE = re.compile(r"第\s*\d+\s*镜")
_BUDGET_JOB_RE = re.compile(r"(?:最多|不超过|上限)\s*(\d+)\s*个?\s*(?:任务|job|次生成)", re.IGNORECASE)


# ── Pydantic 模型 ─────────────────────────────────────────────────────


class GoalScope(BaseModel):
    """目标范围：不填表示整个项目。"""

    episodes: list[int] | None = None
    entity_types: list[EntityType] | None = None
    entity_ids: list[str] | None = None
    shot_ids: list[str] | None = None

    @field_validator("episodes")
    @classmethod
    def _positive_episodes(cls, v: list[int] | None) -> list[int] | None:
        if v is None:
            return None
        cleaned = sorted({int(x) for x in v if int(x) > 0})
        return cleaned or None

    @field_validator("entity_types", "entity_ids", "shot_ids")
    @classmethod
    def _dedupe(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        cleaned = sorted({str(x) for x in v if x})
        return cleaned or None

    def is_empty(self) -> bool:
        return not any((self.episodes, self.entity_types, self.entity_ids, self.shot_ids))

    def canonical(self) -> str:
        """规范化字符串（列表顺序无关），用于目标指纹。"""
        return "|".join(
            [
                "ep=" + ",".join(str(e) for e in (self.episodes or [])),
                "et=" + ",".join(self.entity_types or []),
                "eid=" + ",".join(self.entity_ids or []),
                "sid=" + ",".join(self.shot_ids or []),
            ]
        )


class GoalBudgetSpec(BaseModel):
    """目标级预算（C7 使用；这里只负责解析与持久化）。"""

    max_jobs: int | None = None
    max_llm_calls: int | None = None
    max_runtime_seconds: int | None = None
    max_steps: int | None = None


class GoalSpec(BaseModel):
    """结构化目标：Phase C 计划生成的唯一输入。"""

    target_stage: GoalStage
    scope: GoalScope = Field(default_factory=GoalScope)
    allow_regenerate: bool = False
    stop_before: list[GoalStage] = Field(default_factory=list)
    budget: GoalBudgetSpec | None = None
    source: Literal["rules", "llm"] = "rules"
    # Phase F F4：本次解析中由长期记忆（source=user 的 preference）带出的默认值。
    # 只记录 memory id（可追溯），由 reply_notice 文案向用户明确说明。
    defaults_from_memory: list[str] = Field(default_factory=list)
    # 由记忆带来的默认值说明（如「按你之前的设置，这次只做到分镜图」），无则为空。
    reply_notice: str | None = None

    @field_validator("stop_before")
    @classmethod
    def _dedupe_stop(cls, v: list[str]) -> list[str]:
        return sorted({s for s in v if s})

    def to_dict(self) -> dict:
        return self.model_dump(mode="json")


# ── Phase F F4：用户偏好记忆 → GoalSpec 默认值 ─────────────────────────
# 只读取 source=user 的 preference 类记忆（active、未过期；经 agent_memory 检索）。
# 规则是确定性的：
#   「默认/一般/以后/总是/只做到/就到」+ 阶段名 → target_stage 默认值
# 用户当前指令已明确阶段时，记忆不覆盖；只在记忆带出默认值时记录 defaults_from_memory。
_MEMORY_DEFAULT_RE = re.compile(
    r"(?:默认|一般|以后|今后|总是|习惯|只做到|做到|停在|到)[^，。；,.;\n]{0,8}?"
    r"(分镜图|分镜视频|资产|角色资产|合成|成片|导出|解析)"
)
_MEMORY_STAGE_WORDS: tuple[tuple[str, str], ...] = (
    ("分镜图", STAGE_KEYFRAMES),
    ("分镜视频", STAGE_CLIPS),
    ("成片", STAGE_COMPOSE),
    ("合成", STAGE_COMPOSE),
    ("导出", STAGE_EXPORT),
    ("解析", STAGE_PARSE),
    ("资产", STAGE_ASSETS),
)


def _memory_default_stage(content: str) -> str | None:
    """从一条偏好记忆正文中确定性地提取默认目标阶段（None 表示不是阶段偏好）。"""
    text = (content or "").strip()
    match = _MEMORY_DEFAULT_RE.search(text)
    if not match:
        return None
    word = match.group(1)
    # 先长词匹配，避免「分镜图」被「资产」等短词抢走
    for key, stage in _MEMORY_STAGE_WORDS:
        if key in word:
            return stage
    return None


def _apply_memory_defaults(
    db: Session | None, project_id: str | None, spec: GoalSpec | None
) -> GoalSpec | None:
    """把用户偏好记忆中的「默认目标阶段」带进 GoalSpec（Phase F F4）。

    调用时机：parse_goal_spec 规则/LLM 都没能确定阶段（spec is None，即用户只说
    「继续推进」「做到后面」之类没说阶段的话）时，才用 source=user 的 preference
    记忆作为提示上下文带出默认值；此时必须把记忆 id 记进 defaults_from_memory，
    并在 reply_notice 中向用户明确说明（「按你之前的设置，这次只做到分镜图」）。

    用户当前消息里已明确阶段（spec 非 None）时，记忆不覆盖用户指令。
    """
    if spec is not None:
        return spec
    if db is None or not project_id:
        return None
    try:
        from app.services.agent_memory import build_preference_hints

        hints = build_preference_hints(db, project_id)
    except Exception:
        return None
    for m in hints:
        stage = _memory_default_stage(m.content or "")
        if stage is None:
            continue
        try:
            built = GoalSpec(
                target_stage=stage,  # type: ignore[arg-type]
                source="rules",
                defaults_from_memory=[m.id],
                reply_notice="按你之前的设置，这次只做到" + STAGE_LABELS.get(stage, stage),
            )
        except ValidationError:
            continue
        return built
    return None


@dataclass
class Clarification:
    """无法确定目标时向用户的澄清请求（/chat 直接回复，不执行任何工具）。"""

    question: str
    code: str = "goal_unclear"

    def to_dict(self) -> dict:
        return {"question": self.question, "code": self.code}


class _LLMPayload(BaseModel):
    """LLM 输出校验视图（比 GoalSpec 宽松：允许缺省字段，非法值一律拒绝）。"""

    target_stage: str
    scope: dict[str, Any] = Field(default_factory=dict)
    allow_regenerate: bool = False
    stop_before: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""


# ── 规则解析 ──────────────────────────────────────────────────────────


def _cn_to_int(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    # 支持「十/百」结构（第十集、第十二集、第二十三集；F5 评测集发现原实现只认零~九）
    total = 0
    current = 0
    for ch in text:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
        else:
            return None
    return total + current or None


def _detect_episodes(text: str) -> list[int] | None:
    episodes = [_cn_to_int(m.group(1)) for m in _EPISODE_RE.finditer(text)]
    cleaned = sorted({e for e in episodes if e})
    return cleaned or None


def _detect_entity_types(text: str) -> list[str] | None:
    found = [t for t, words in _ENTITY_TYPE_KEYWORDS.items() if any(w in text for w in words)]
    return found or None


def _detect_stop_before(text: str) -> list[str]:
    stopped: list[str] = []
    for pattern in _NEGATION_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        matched = match.group(0)
        for stage, words in _STAGE_KEYWORDS.items():
            if any(w in matched for w in words):
                stopped.append(stage)
    # "视频先别动" 隐含下游的合成/导出也暂缓
    if STAGE_CLIPS in stopped:
        stopped.extend([STAGE_COMPOSE, STAGE_EXPORT])
    return sorted(set(stopped))


def _detect_stage_by_keywords(text: str, *, excluded: set[str]) -> str | None:
    lowered = text.lower()
    for stage in _STAGE_PRIORITY:
        if stage in excluded:
            continue
        if any(kw in lowered for kw in _STAGE_KEYWORDS[stage]):
            return stage
    return None


_SUBCATEGORY_STAGE: dict[str, str] = {
    "script.parse": STAGE_PARSE,
    "script.parse_confirm": STAGE_PARSE_CONFIRM,
    "asset.generate": STAGE_ASSETS,
    "asset.regenerate": STAGE_ASSETS,
    "shot.generate": STAGE_KEYFRAMES,
    "shot.regenerate": STAGE_KEYFRAMES,
    "video.generate": STAGE_CLIPS,
    # 音频没有独立目标阶段（C1：H3 VA 音轨内嵌在 clip 中），归到 clips
    "audio.generate": STAGE_CLIPS,
    "video.compose": STAGE_COMPOSE,
    "video.export": STAGE_EXPORT,
}


def _detect_stage_by_intent(intent: Any, *, excluded: set[str]) -> str | None:
    sub = getattr(intent, "subcategory", "") or ""
    stage = _SUBCATEGORY_STAGE.get(sub)
    if stage is not None and stage not in excluded:
        return stage
    entities = getattr(intent, "entities", None) or {}
    action = entities.get("pipeline_action")
    from app.services.intent_router import _ACTION_SUBCATEGORY

    action_sub = _ACTION_SUBCATEGORY.get(action or "", "")
    stage = _SUBCATEGORY_STAGE.get(action_sub)
    if stage is not None and stage not in excluded:
        return stage
    return None


def _is_single_target(intent: Any, entities: dict, text: str, stage: str | None = None) -> bool:
    """单实体/单镜头的生成请求仍走既有随手生成或审批流程，不交给 Runtime。

    stage 已知时只在「生成单个资产」上让路：分镜图/视频/合成即使点名了实体，
    仍按目标推进（这样 scope 里的外部 ID 才能被服务端校验拒绝）。
    """
    if entities.get("entity_id") or entities.get("shot_id") or entities.get("asset_id"):
        return True
    sub = getattr(intent, "subcategory", "") or ""
    if sub in ("shot.generate", "video.generate", "audio.generate"):
        return True
    if _SINGLE_SHOT_RE.search(text or "") and not any(k in text for k in _ALL_KEYWORDS):
        return True
    if _ENTITY_ID_RE.search(text or "") or _SHOT_ID_RE.search(text or ""):
        batch = any(k in text for k in _ALL_KEYWORDS)
        if batch:
            return False
        # 点名单个实体：只有「生成资产」仍走原审批流程
        return stage in (None, STAGE_ASSETS)
    return False


_CONTINUE_KEYWORDS = ("继续上次", "继续任务", "接着上次", "继续刚才", "继续之前的任务")


def is_continue_request(text: str) -> bool:
    """「继续上次的任务」：不解析新目标，只推进当前 active Goal（Phase B B6 语义）。"""
    return any(k in (text or "") for k in _CONTINUE_KEYWORDS)


def _looks_like_production(text: str) -> bool:
    """粗略判断是否是"继续推进制作"的请求（用于决定要不要调 LLM 兜底）。"""
    verbs = ("做", "生成", "制作", "完成", "推进", "继续", "跑", "出", "搞定", "弄")
    return any(v in text for v in verbs)


# ── scope 归属校验 ────────────────────────────────────────────────────


def _validate_scope(db: Session, project_id: str, scope: GoalScope) -> str | None:
    """校验 scope 中的 id 都属于当前项目；返回错误说明（None 表示通过）。"""
    from app.models import Character, Prop, Scene, Shot

    for entity_id in scope.entity_ids or []:
        row = None
        if entity_id.startswith("chr_"):
            row = db.get(Character, entity_id)
        elif entity_id.startswith("scn_"):
            row = db.get(Scene, entity_id)
        elif entity_id.startswith("prp_"):
            row = db.get(Prop, entity_id)
        if row is None:
            return f"找不到实体 {entity_id}"
        if getattr(row, "project_id", None) != project_id:
            return f"实体 {entity_id} 不属于当前项目"

    for shot_id in scope.shot_ids or []:
        shot = db.get(Shot, shot_id)
        if shot is None:
            return f"找不到镜头 {shot_id}"
        scene = db.get(Scene, shot.scene_id)
        if scene is None or scene.project_id != project_id:
            return f"镜头 {shot_id} 不属于当前项目"
    return None


# ── LLM 兜底 ──────────────────────────────────────────────────────────

from app.services.prompt_store import _register_default

_GOAL_SPEC_PROMPT = _register_default(
    "agent_goal_spec_system",
    "你是导演台 Agent 的目标解析模块。把用户的话解析成结构化目标，只输出 JSON 对象：\n"
    '{"target_stage": "parse|parse_confirm|assets|keyframes|clips|compose|export", '
    '"scope": {"episodes": [集号], "entity_types": ["character|scene|prop"], '
    '"entity_ids": ["实体ID"], "shot_ids": ["镜头ID"]}, '
    '"allow_regenerate": false, "stop_before": [], "confidence": 0.0, "reason": ""}\n\n'
    "阶段含义（target_stage 取用户想做到的最后一步）：\n"
    "- parse：解析剧本（拆成角色/场景/道具/镜头）\n"
    "- parse_confirm：确认解析结果\n"
    "- assets：生成角色定妆图、场景基准图、道具锚定图\n"
    "- keyframes：生成分镜图\n"
    "- clips：生成分镜视频（含音频）\n"
    "- compose：合成成片\n"
    "- export：导出成片\n\n"
    "要求：\n"
    "- 用户说『重做/重新生成/重来』时 allow_regenerate 为 true，否则为 false\n"
    "- 用户明确暂缓某个阶段（如『视频先别动』）时把它写进 stop_before\n"
    "- scope 只填写用户明确提到的范围；没提到时不要编造集号或 ID\n"
    "- confidence 为 0 到 1 的置信度；无法判断 target_stage 时 confidence 设为 0\n"
    "- 不要输出 JSON 以外的任何内容",
)


def _make_llm_client():
    """延迟构造 LLM 客户端（测试通过 monkeypatch 本函数禁用真实调用）。"""
    from app.integrations.llm import LLMClient

    return LLMClient()


def _llm_parse_goal_spec(
    db: Session,
    *,
    content: str,
    project_id: str | None,
) -> GoalSpec | Clarification:
    """规则无法判定目标时调用 LLM，输出必须通过 Pydantic 校验。"""
    from app.integrations.llm import LLMError
    from app.services.prompt_store import get_prompt

    progress_text = ""
    if project_id and db is not None:
        from app.models import Project
        from app.services.progress import derive_progress

        project = db.get(Project, project_id)
        if project is not None:
            total, done, stage = derive_progress(db, project)
            progress_text = f"当前阶段：{stage}；镜头 {done}/{total} 已完成"

    user_prompt = f"用户原话：{content}\n{progress_text}"
    try:
        data = _make_llm_client().chat_json(get_prompt("agent_goal_spec_system"), user_prompt)
    except LLMError:
        return Clarification("我没能理解你想做到哪一步，可以说得更具体一些吗？比如「做完分镜视频」或「生成全部分镜图」。", "goal_llm_unavailable")

    try:
        payload = _LLMPayload.model_validate(data)
    except ValidationError:
        return Clarification("我没能理解你想做到哪一步，可以说得更具体一些吗？比如「做完分镜视频」或「生成全部分镜图」。", "goal_llm_invalid")

    if payload.confidence < 0.6:
        return Clarification("你想做到哪一步？可以告诉我目标阶段：解析剧本、资产、分镜图、分镜视频、合成或导出。", "goal_low_confidence")

    if payload.target_stage not in GOAL_TARGET_STAGES:
        return Clarification("我没能确定目标阶段，请说明要推进到哪一步（资产 / 分镜图 / 分镜视频 / 合成 / 导出）。", "goal_stage_invalid")

    raw_scope = payload.scope if isinstance(payload.scope, dict) else {}
    try:
        scope = GoalScope(
            episodes=raw_scope.get("episodes") or None,
            entity_types=raw_scope.get("entity_types") or None,
            entity_ids=raw_scope.get("entity_ids") or None,
            shot_ids=raw_scope.get("shot_ids") or None,
        )
    except ValidationError:
        return Clarification("目标范围里有我无法识别的信息，请确认集号或实体是否正确。", "goal_scope_invalid")

    stop_before = [s for s in payload.stop_before if s in GOAL_TARGET_STAGES]
    try:
        return GoalSpec(
            target_stage=payload.target_stage,  # type: ignore[arg-type]
            scope=scope,
            allow_regenerate=bool(payload.allow_regenerate),
            stop_before=stop_before,  # type: ignore[arg-type]
            source="llm",
        )
    except ValidationError:
        return Clarification("我没能确定目标阶段，请说明要推进到哪一步。", "goal_stage_invalid")


# ── 对外接口 ──────────────────────────────────────────────────────────


def parse_goal_spec(
    db: Session | None,
    *,
    session: Any = None,
    content: str,
    intent: Any,
    resolved: Any = None,
    project_id: str | None = None,
    use_llm: bool = True,
) -> GoalSpec | Clarification | None:
    """把用户消息解析成结构化目标。

    返回：
    - GoalSpec：可交给 Runtime 推进的生产目标
    - Clarification：需要向用户澄清（/chat 直接回复问题）
    - None：不接管（查询/分析/单目标生成等，仍走原有 /chat 分支）
    """
    text = (content or "").strip()
    if not text:
        return None
    project_id = project_id or getattr(resolved, "project_id", None) or getattr(
        session, "project_id", None
    )
    if not project_id:
        return None

    intent_name = getattr(intent, "intent", "") or ""
    # 查询 / 分析 / 不安全：不是生产目标，不接管
    if intent_name in ("query", "analysis", "unsafe", "ambiguous"):
        return None

    entities = getattr(intent, "entities", None) or {}

    stopped = _detect_stop_before(text)
    excluded = set(stopped)

    stage = _detect_stage_by_intent(intent, excluded=excluded)
    if stage is None:
        stage = _detect_stage_by_keywords(text, excluded=excluded)

    if _is_single_target(intent, entities, text, stage):
        return None

    if stage is None:
        if not use_llm or not _looks_like_production(text):
            # Phase F F4：用户没明确阶段时，用 source=user 的 preference 记忆带出默认值；
            # 记忆只能作为默认值并在回复中说明（defaults_from_memory + reply_notice）。
            memory_spec = _apply_memory_defaults(db, project_id, None)
            return memory_spec
        spec_or_clarify = _llm_parse_goal_spec(db, content=text, project_id=project_id)  # type: ignore[arg-type]
        if isinstance(spec_or_clarify, Clarification):
            return spec_or_clarify
        spec = spec_or_clarify
        if db is not None:
            error = _validate_scope(db, project_id, spec.scope)
            if error:
                return Clarification(f"{error}，请确认目标范围。", "goal_scope_foreign")
        return spec

    scope = GoalScope(
        episodes=_detect_episodes(text),
        entity_types=_detect_entity_types(text) if stage == STAGE_ASSETS else None,
        entity_ids=[m.group(0) for m in _ENTITY_ID_RE.finditer(text)] or None,
        shot_ids=[m.group(0) for m in _SHOT_ID_RE.finditer(text)] or None,
    )
    if db is not None:
        error = _validate_scope(db, project_id, scope)
        if error:
            return Clarification(f"{error}，请确认目标范围。", "goal_scope_foreign")

    budget = None
    matched_budget = _BUDGET_JOB_RE.search(text)
    if matched_budget:
        budget = GoalBudgetSpec(max_jobs=int(matched_budget.group(1)))

    spec = GoalSpec(
        target_stage=stage,  # type: ignore[arg-type]
        scope=scope,
        allow_regenerate=any(k in text for k in _REGENERATE_KEYWORDS),
        stop_before=stopped,  # type: ignore[arg-type]
        budget=budget,
        source="rules",
    )
    return spec


def compute_fingerprint(
    *,
    project_id: str | None,
    goal_type: str | None = None,
    target_stage: str = "",
    scope: str = "",
    spec: GoalSpec | None = None,
) -> str:
    """目标指纹：同一「项目 + 目标 + 范围」视为同一目标。

    有 GoalSpec 时按规范化 scope 计算（列表顺序无关）；没有时退回 Phase A 的
    target_stage + scope 口径，保证历史目标仍可复用。
    """
    if spec is not None:
        payload = "|".join(
            [
                project_id or "",
                goal_type or "user_request",
                spec.target_stage,
                spec.scope.canonical(),
                "regen=1" if spec.allow_regenerate else "regen=0",
                "stop=" + ",".join(spec.stop_before),
                "budget=" + (spec.budget.model_dump_json() if spec.budget else ""),
            ]
        )
    else:
        payload = "|".join([project_id or "", goal_type or "", target_stage or "", scope or ""])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def success_criteria_for(spec: GoalSpec) -> list[str]:
    """由 GoalSpec 推导成功标准（不再由描述文本推导）。"""
    criteria = [f"{spec.target_stage}.complete_as_target"]
    for stage in spec.stop_before:
        criteria.append(f"{stage}.skipped")
    return criteria


# 查询 / 分析类描述不是生产目标，但要参与目标指纹（Phase A 的历史口径）
_QUERY_KEYWORDS = ("概览", "overview", "进度", "状态", "status", "progress")
_ANALYZE_KEYWORDS = ("分析", "analyze", "诊断", "diagnose", "检查", "check")


def derive_target_stage(description: str) -> str:
    """规则推导目标阶段（无 GoalSpec 时的兜底，仅用于目标指纹）。

    返回 GoalSpec.target_stage 之一，或 "query" / "analyze" / ""。
    这是确定性关键词规则，不调用 LLM，也不决定计划结构。
    """
    text = (description or "").lower()
    if any(k in text for k in _ANALYZE_KEYWORDS):
        return "analyze"
    stage = _detect_stage_by_keywords(text, excluded=set())
    if stage is not None:
        return stage
    if any(k in text for k in _QUERY_KEYWORDS):
        return "query"
    return ""


def attach_goal_spec(constraints: dict | None, spec: GoalSpec) -> dict:
    """把 GoalSpec 写入 goal.constraints（JSON 可序列化）。"""
    merged = dict(constraints or {})
    merged["goal_spec"] = spec.to_dict()
    scope = spec.scope
    if scope.episodes and len(scope.episodes) == 1:
        merged.setdefault("scope", f"episode:{scope.episodes[0]}")
    elif scope.entity_types and len(scope.entity_types) == 1:
        merged.setdefault("scope", scope.entity_types[0])
    return merged


def goal_spec_of(goal: Any) -> GoalSpec | None:
    """从 Goal（或 agent_goal 行）的 constraints 读回 GoalSpec。"""
    constraints = getattr(goal, "constraints", None) or {}
    raw = constraints.get("goal_spec") if isinstance(constraints, dict) else None
    if not isinstance(raw, dict):
        return None
    try:
        return GoalSpec.model_validate(raw)
    except ValidationError:
        return None


# 旧 goal_type → 目标阶段。仅用于没有显式 GoalSpec 的历史 Goal（Phase A/B 兼容），
# Phase C 收口（C10）后随旧入口一起删除。
LEGACY_GOAL_TYPE_STAGES: dict[str, str] = {
    "generate_assets": STAGE_ASSETS,
    "generate_keyframes": STAGE_KEYFRAMES,
    "generate_clips": STAGE_CLIPS,
    "compose_video": STAGE_COMPOSE,
    "export_video": STAGE_EXPORT,
}


def goal_spec_for_row(goal_row: Any) -> GoalSpec | None:
    """为规划构造 GoalSpec：优先读 constraints 中的显式 spec，其次兼容旧 goal_type。

    Runtime 创建计划、Replanner 生成新计划都走这里，保证两条路径口径一致。
    """
    if goal_row is None:
        return None
    spec = goal_spec_of(goal_row)
    if spec is not None:
        return spec
    stage = LEGACY_GOAL_TYPE_STAGES.get(str(getattr(goal_row, "goal_type", "") or ""))
    if stage is None:
        return None
    scope = GoalScope()
    constraints = getattr(goal_row, "constraints", None) or {}
    raw_scope = str((constraints.get("scope") if isinstance(constraints, dict) else None) or "all")
    if raw_scope in ("character", "scene", "prop"):
        scope = GoalScope(entity_types=[raw_scope])
    return GoalSpec(target_stage=stage, scope=scope, source="rules")


def describe(spec: GoalSpec) -> str:
    """确定性中文描述（回复与审计用，不调用 LLM）。"""
    label = STAGE_LABELS.get(spec.target_stage, spec.target_stage)
    parts = [f"目标：{label}"]
    if spec.scope.episodes:
        parts.append("范围：第 " + "、".join(str(e) for e in spec.scope.episodes) + " 集")
    if spec.scope.entity_types:
        names = {"character": "角色", "scene": "场景", "prop": "道具"}
        parts.append("对象：" + "、".join(names.get(t, t) for t in spec.scope.entity_types))
    if spec.allow_regenerate:
        parts.append("允许重做已有产物")
    if spec.stop_before:
        parts.append(
            "暂不执行：" + "、".join(STAGE_LABELS.get(s, s) for s in spec.stop_before)
        )
    if spec.reply_notice:
        # Phase F F4：记忆带出的默认值必须明确说明
        parts.append(spec.reply_notice)
    return "；".join(parts)


def spec_json(spec: GoalSpec) -> str:
    """稳定 JSON（审计与测试用）。"""
    return json.dumps(spec.to_dict(), ensure_ascii=False, sort_keys=True)
