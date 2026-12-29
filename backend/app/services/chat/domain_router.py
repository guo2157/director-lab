"""对话领域路由（媒体对话计划 MC1；FX5 修正领域误判）。

按 docs/agent-media/media-chat-plan.md §6.1 的确定性顺序判断消息所属领域：
1. 明确联网词（联网/上网/百度/谷歌/网上/在线搜索/网页搜索）→ general（联网搜索）
2. 单独的「搜索 / 搜一下 / 搜下」：仅当**未命中**短剧锚点与项目名词时 → general；
   否则不按联网处理，继续往下判定（『在资产库里搜索角色图』属于短剧操作）
3. MV 强规则（含「把歌做成视频」「写歌再做成 MV」串联）
4. 显式短剧锚点（镜号/场号/集号/分镜/剧本/台词/角色图/场景图/资产库/sht_ 等）
   且**没有**明确写歌动作 → drama。这一条排在音乐强规则之前：
   『给第5镜做个背景音乐』『把台词改成歌词』是短剧操作，不是写歌
5. 音乐强规则
6. 短剧强规则
7. 弱信号或互相冲突 → 看上下文（本领域待确认卡 / focus_domain / 最近对话领域）
8. 仍然判断不了 → 默认短剧（保持基线行为），是否追问由调用方决定

本模块只做确定性判断：不调用 LLM、不读写数据库，便于用回归测试固定 §6.2 的误判。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

DOMAIN_DRAMA = "drama"
DOMAIN_MUSIC = "music"
DOMAIN_MV = "mv"
DOMAIN_GENERAL = "general"
DOMAIN_CLARIFY = "clarify"
DOMAIN_VOICE = "voice"
DOMAIN_SERIES = "series"
# Agent 意图领域：数字人口播 / 数字人唱歌。
# 注意：talking 的业务任务类型是 digital，sing 的业务任务类型同名 sing —— 由
# handler/adapter 显式映射，绝不能在这里隐式假设。领域常量只表达「属于哪个对话域」。
DOMAIN_TALKING = "talking"
DOMAIN_SING = "sing"

DOMAINS: tuple[str, ...] = (
    DOMAIN_DRAMA,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_GENERAL,
    DOMAIN_CLARIFY,
    DOMAIN_VOICE,
    DOMAIN_SERIES,
    DOMAIN_TALKING,
    DOMAIN_SING,
)

# 明确联网词（§6.1）：只有这些词才触发真实联网搜索。
# 原实现把『查一下 / 查询 / 查查』也算联网，导致『查一下第3镜为什么失败』
# 『查询一下当前项目进度』被当成联网搜索（P2），这里去掉查询类动词。
# FX5：拆成两档，单独的「搜索」要看宾语（见 _WEB_BARE_SEARCH_RE）。
WEB_SEARCH_RE = re.compile(
    r"联网|上网|百度|谷歌|在线搜索|网上搜索|网页搜索"
    r"|(?:帮我|麻烦|请)?(?:搜索|搜一下|搜下)"
)
_WEB_EXPLICIT_RE = re.compile(r"联网|上网|百度|谷歌|网上|在线搜索|网页搜索")
_WEB_BARE_SEARCH_RE = re.compile(r"(?:帮我|麻烦|请)?(?:搜索|搜一下|搜下)")

# 显式短剧锚点（FX5）：出现这些词说明用户在说剧集制作对象，而不是写歌/联网。
# 刻意不含单独的『短剧』——『搜索最近的 AI 短剧新闻』仍应走联网。
_DRAMA_ANCHOR_RE = re.compile(
    r"第\s*[0-9一二三四五六七八九十百零]+\s*(?:镜|场|集)"
    r"|分镜|剧本|台词|角色图|场景图|资产库"
    r"|sht_|chr_|scn_|prp_"
)
# 项目内名词：搜索这些对象是在查项目，不是查互联网
_PROJECT_NOUN_RE = re.compile(r"项目|任务|镜头|资产|角色|场景|道具")

# 明确的写歌动作（FX5）：只有这些才算『要写歌』。
# 刻意不含单独的『歌词 / 音乐 / 背景音乐』——它们可能是短剧的音频规划。
_MUSIC_EXPLICIT_ACTION_RE = re.compile(
    r"写(?:一)?首歌|作曲|编曲"
    r"|(?:生成|做|写|来)(?:一)?首(?:歌|歌曲|曲子)"
    r"|(?:这|那)(?:一)?首歌"
)

# MV 强规则：显式 MV 名词（含『音乐视频/音乐短片』），或『把/用…歌/音乐/这首/那首…做成视频/短片/MV』
_MV_EXPLICIT_RE = re.compile(r"(?:mv|音乐视频|音乐短片)", re.IGNORECASE)

# 音乐动作词：出现它 + MV 名词才算『写歌再做成 MV』的串联，
# 单说『音乐视频/音乐短片』（无音乐动作）仍归 MV。
# 注意不含单独的『歌词』：『帮我做个 MV，画面风格…，歌词：…』是 MV 创建请求，
# 不是先写歌再串到 MV。
_MUSIC_ACTION_RE = re.compile(
    r"写(?:一)?首歌|作曲|编曲|作词"
    r"|(?:生成|做|写|来).{0,12}(?:一首|首)?(?:歌|歌曲|曲子)"
)
_MV_TRANSFORM_RE = re.compile(
    r"(?:把|用).{0,10}(?:歌|音乐|这首|那首|这歌).{0,10}(?:做|生成|拍|剪)成?.{0,4}(?:视频|短片|mv)",
    re.IGNORECASE,
)

# 音乐强规则
_MUSIC_RE = re.compile(
    r"写(?:一)?首歌|作曲|编曲|作词|歌词"
    r"|(?:生成|做|写|来).{0,12}(?:一首|首)?(?:歌|歌曲|音乐|曲子)"
    r"|(?:这|那)(?:一)?首歌|音乐工具|音乐模块|音乐功能"
    r"|(?:音乐|歌曲)[^，。；]{0,8}(?:生成|做好|完成|时长|标题|风格|重来|再来|改|换)"
)

# 「歌/音乐 → 做成视频」的转换表述（句中不含把/用，也按 MV 处理）
_MV_FROM_SONG_RE = re.compile(
    r"(?:歌|音乐)[^，。；]{0,10}(?:做成|生成|剪成|拍成).{0,4}(?:视频|短片|mv)",
    re.IGNORECASE,
)

# 短剧强规则（含 ProducerActionBar 发出的固定指令文本）
#『帮我生成一个小马过河的视频』这类明确的生成视频请求按短剧处理：
# 它是短剧视频工作流的入口，不能被会话焦点（例如刚聊过音乐）带到音乐领域。
# MV 的三条规则（MV 名词 / 把歌做成视频 / 音频附件）都在本规则之前判定，不受影响。
_DRAMA_RE = re.compile(
    r"剧本|分镜|第\s*[0-9一二三四五六七八九十]+\s*镜|角色|场景|道具|短剧|成片|合成|导出"
    r"|sht_|chr_|scn_|prp_"
    r"|保存剧本|分析剧本|确认解析结果"
    r"|(?:生成|做|来|拍|剪|出).{0,8}视频"
)

# 音色领域强规则（Phase A）：把"换音色 / 克隆声音 / 用参考音频配音"从短剧默认域里分出来。
# 刻意不含单独的『录音 / 声音』，避免『给第3镜配个声音』这类镜头操作被误判。
_VOICE_RE = re.compile(
    r"音色|声音克隆|克隆声音|克隆(?:一个|个)?声音|复刻声音|声音复刻"
    r"|克隆.{0,8}?的?声音|复刻.{0,8}?的?音色|克隆.{0,8}?的声音"
    r"|参考音频|参考这段录[音音]|用参考录[音音]"
    r"|换(?:个|一个|一下)?(?:声音|音色)|自定义音色|系统音色|绑定.{0,6}音色"
    r"|选(?:第\s*[0-9一二三四五六七八九十]+\s*个?)?音色|什么音色|哪个音色"
)

# 系列续写领域强规则（Phase C）：只认明确的续写/系列表述，
# 单独的『第N集』仍按短剧处理（可能只是普通项目的一个集数）。
_SERIES_RE = re.compile(
    r"续写|下一集|再写一集|写新一集"
    r"|继续写.{0,6}(?:第\s*[0-9一二三四五六七八九十]+\s*集|一集|新一集|下集)"
    r"|给.{0,8}系列.{0,6}(?:出|写|续|生成).{0,4}(?:下一?集|一集|新一集)"
    r"|系列(?:续写|创作|资产|分析)"
    r"|(?:批量分析|分析).{0,6}系列|渲染.{0,6}系列资产"
)

# 数字人口播显式动作（音色/口播/唱歌整合 Phase 1）：『口播/播报/念稿/让数字人念或读』
# 才是口播视频创作意图。刻意不含单独的『旁白/配音/声音』——它们可能是镜头内配音操作。
_TALKING_RE = re.compile(
    r"口播|播报|念稿"
    r"|数字人.{0,8}(?:读|念|说|口播|播报|讲解)"
    r"|让(?:数字人|.{1,6}?).{0,6}(?:口播|播报|念稿)"
)

# 镜头级锚点（只认镜/场/集/分镜/剧本/台词）：出现它们说明是镜头内叙事/配音，
# 口播规则要礼让短剧。刻意不含『角色图/场景图/资产库』——『角色图做成唱歌视频』要归 sing。
_SHOT_ONLY_ANCHOR_RE = re.compile(
    r"第\s*[0-9一二三四五六七八九十百零]+\s*(?:镜|场|集)|分镜|剧本|台词"
)

# 数字人演唱强锚点（sing）：『唱歌视频/演唱视频/数字人唱/让X唱这首歌/数字人演唱』
# 是明确的数字人演唱产物，优先于短剧锚点与音乐强规则（『让数字人唱这首歌』不是 music）。
# 『第N镜里女主唱歌』这类镜头叙事不含演唱产物锚点，不会被抢走。
_SING_ANCHOR_RE = re.compile(
    r"唱歌视频|演唱视频|数字人演唱|数字人唱"
    r"|让(?:数字人|角色|.{1,6}?).{0,6}?唱(?:这|那|一)??首?"
    r"|数字人.{0,6}唱(?:这|那)"
)

# 弱信号：单独出现不足以定领域，必须结合上下文（§6.1 第 3 条）
WEAK_SIGNAL_RE = re.compile(
    r"^\s*(?:可以|行|好|好的|嗯|来|再来一个|再来一版|重来|不行|不要|取消|继续|再看看)\s*[。！!？?]*\s*$"
    r"|配乐|bgm",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DomainDecision:
    """领域判断结果（只读值对象）。"""

    domain: str
    reason: str
    matched: str | None = None
    strong: bool = False
    wants_web_search: bool = False
    ambiguous: bool = False
    candidates: tuple[str, ...] = ()


def _search_targets_project(text: str) -> bool:
    """搜索宾语是项目内对象（镜头/资产/角色/剧本等），不是互联网。"""
    return bool(_DRAMA_ANCHOR_RE.search(text) or _PROJECT_NOUN_RE.search(text))


def is_web_search_request(text: str) -> bool:
    """是否明确要求联网搜索（§6.1 + FX5）。

    明确联网词（联网/上网/百度/谷歌/网上…）无条件算联网；
    单独的「搜索 / 搜一下 / 搜下」只有在宾语不是项目内对象时才算联网。
    """
    raw = (text or "")[:200]
    if _WEB_EXPLICIT_RE.search(raw):
        return True
    return bool(_WEB_BARE_SEARCH_RE.search(raw)) and not _search_targets_project(raw)


def _has_valid(domain: str | None) -> bool:
    return bool(domain) and domain in DOMAINS


def decide_domain(
    text: str,
    *,
    has_audio_attachment: bool = False,
    mentions_video_or_picture: bool = False,
    focus_domain: str | None = None,
    pending_domains: tuple[str, ...] = (),
    recent_domains: tuple[str, ...] = (),
) -> DomainDecision:
    """判断一条消息属于哪个领域（纯函数）。

    - pending_domains：本会话当前挂着待确认卡的领域列表（可为空）
    - recent_domains：最近 3 轮对话的领域（新→旧），用于短答复消歧
    """
    raw = (text or "").strip()

    # 1. 明确联网词优先（『联网搜一下 MiniMax Music 3 是什么』仍是联网）
    if _WEB_EXPLICIT_RE.search(raw):
        return DomainDecision(
            DOMAIN_GENERAL,
            "命中明确联网搜索词",
            matched="web_search",
            strong=True,
            wants_web_search=True,
        )
    # 1.5（FX5）：单独的「搜索」只在宾语不是项目内对象时才走联网。
    # 『在资产库里搜索角色图』『搜索项目里失败的任务』是查项目，继续往下判定。
    if _WEB_BARE_SEARCH_RE.search(raw) and not _search_targets_project(raw):
        return DomainDecision(
            DOMAIN_GENERAL,
            "命中联网搜索（宾语不是项目内对象）",
            matched="web_search_bare",
            strong=True,
            wants_web_search=True,
        )

    # 2.6（音色/口播/唱歌整合 Phase 1）：数字人口播 / 数字人演唱强锚点、
    # 以及音色资产操作。三条都排在 MV 转换、短剧锚点、音乐强规则之前：
    # 『让数字人唱这首歌』不能被 MV/音乐抢走；『用这段录音克隆音色』'克隆'命中 voice
    # 时不应再被后面的转换规则改写。口播在出现镜头级锚点时礼让短剧（『第3镜补口播旁白』）。
    if _SING_ANCHOR_RE.search(raw):
        return DomainDecision(
            DOMAIN_SING, "命中数字人演唱强锚点", matched="sing_anchor", strong=True
        )
    if _TALKING_RE.search(raw) and not _SHOT_ONLY_ANCHOR_RE.search(raw):
        return DomainDecision(
            DOMAIN_TALKING, "命中数字人口播强锚点", matched="talking_anchor", strong=True
        )
    if _VOICE_RE.search(raw) and not _SING_ANCHOR_RE.search(raw):
        return DomainDecision(
            DOMAIN_VOICE, "命中音色强规则", matched="voice", strong=True
        )

    # 2. MV 强规则：「把/用…歌…做成视频」这类转换表述优先（即使句中含『那首歌』）
    if _MV_TRANSFORM_RE.search(raw):
        return DomainDecision(
            DOMAIN_MV, "命中 MV 转换规则", matched="mv_transform", strong=True
        )
    _music_hit = bool(_MUSIC_RE.search(raw))
    # 「写歌再做成 MV」按串联处理：领域记 music，链到 mv（计划 §7.3）。
    # 只有出现音乐动作词（写歌/作曲/歌词等）才算串联；
    # 『来一个音乐短片』『帮我做一个音乐视频』这类 MV 名词请求仍归 MV。
    if _MV_EXPLICIT_RE.search(raw) and _MUSIC_ACTION_RE.search(raw):
        return DomainDecision(
            DOMAIN_MUSIC,
            "写歌并链到 MV，按音乐领域串联",
            matched="music_chain_mv",
            strong=True,
        )
    if _MV_EXPLICIT_RE.search(raw):
        return DomainDecision(DOMAIN_MV, "命中 MV 强规则", matched="mv", strong=True)
    if _MV_FROM_SONG_RE.search(raw):
        return DomainDecision(
            DOMAIN_MV, "歌/音乐转成视频", matched="mv_from_song", strong=True
        )
    if has_audio_attachment and mentions_video_or_picture:
        return DomainDecision(
            DOMAIN_MV, "本轮上传音频且提到视频或画面", matched="mv_audio", strong=True
        )

    # 2.7（Phase A/C）：系列续写强规则。
    # 必须排在短剧锚点之前：『继续写第 4 集』里的『第 4 集』会命中短剧锚点。
    # （音色强规则已上移到 2.6，与口播/演唱锚点同段处理。）
    if _SERIES_RE.search(raw):
        return DomainDecision(
            DOMAIN_SERIES, "命中系列续写强规则", matched="series", strong=True
        )

    # 3（FX5）：显式短剧锚点 + 没有明确写歌动作 → 短剧。
    # 必须排在音乐强规则之前：『给第5镜做个背景音乐』『把第2场台词改成歌词』
    # 命中音乐强规则，但说的是短剧制作对象，落到音乐领域会回「音乐功能未开启」。
    if _DRAMA_ANCHOR_RE.search(raw) and not _MUSIC_EXPLICIT_ACTION_RE.search(raw):
        return DomainDecision(
            DOMAIN_DRAMA, "命中显式短剧锚点", matched="drama_anchor", strong=True
        )

    # 4. 音乐强规则
    if _music_hit:
        return DomainDecision(DOMAIN_MUSIC, "命中音乐强规则", matched="music", strong=True)

    # 5. 短剧强规则（『帮我生成一个小马过河的视频』不含强词，落到第 6 步默认短剧）
    if _DRAMA_RE.search(raw):
        return DomainDecision(DOMAIN_DRAMA, "命中短剧强规则", matched="drama", strong=True)

    # 6. 弱信号 / 无强词 → 看上下文
    unique_pending = tuple(dict.fromkeys(d for d in pending_domains if d in DOMAINS))
    if len(unique_pending) == 1:
        return DomainDecision(
            unique_pending[0],
            "仅有一张本领域待确认卡",
            matched="single_pending",
            ambiguous=False,
        )
    if len(unique_pending) > 1:
        return DomainDecision(
            DOMAIN_CLARIFY,
            "跨领域多张待确认卡，需问用户",
            matched="multi_pending",
            ambiguous=True,
            candidates=unique_pending,
        )
    if _has_valid(focus_domain):
        return DomainDecision(
            str(focus_domain), "沿用会话焦点领域", matched="focus", ambiguous=False
        )
    for d in recent_domains[:3]:
        if _has_valid(d):
            return DomainDecision(d, "沿用最近对话领域", matched="recent", ambiguous=False)

    # 6. 兜底：保持基线行为，未命中媒体的普通消息仍按短剧链路处理
    weak = bool(WEAK_SIGNAL_RE.search(raw))
    return DomainDecision(
        DOMAIN_DRAMA,
        "未命中媒体规则，默认短剧（保持基线行为）",
        matched="default_drama",
        ambiguous=weak and not unique_pending,
    )


def domain_of_target_type(target_type: str | None) -> str:
    """从待确认卡的 target_type 前缀推断领域（§5.1）。"""
    t = (target_type or "").strip()
    if t.startswith("music_"):
        return DOMAIN_MUSIC
    if t.startswith("mv_"):
        return DOMAIN_MV
    # 数字人口播领域 talking，其业务任务类型是 digital；唱歌领域 sing。
    if t.startswith(("talking_", "digital_")):
        return DOMAIN_TALKING
    if t.startswith("sing_"):
        return DOMAIN_SING
    if t.startswith(("voice_", "run_voice_")):
        return DOMAIN_VOICE
    if t.startswith(("series_", "continue_episode", "batch_analysis_series", "render_series_")):
        return DOMAIN_SERIES
    return DOMAIN_DRAMA


# ── Phase B：项目风格配置修改的自由文本识别（不调用 LLM）──────────────
# 只识别「把项目/视觉/节奏等配置改成 X」的配置类表达；镜头级/资产级/生图
# 提示词里的「风格」不得误认为项目配置修改。
_STYLE_UPDATE_RE = re.compile(
    r"(?:修改|更改|调整|更新|设置|改|换)(?:一下|下)?(?:项目|整体|全局|剧本|全剧|片子)?(?:的)?"
    r"(?:视觉风格|叙事风格|剧情节奏|节奏|情绪基调|对白风格|叙述方式|目标受众|冲突强度|反转密度"
    r"|风格配置|创作配置|题材|类型|风格)"
    r"|(?:视觉风格|叙事风格|剧情节奏|节奏|情绪基调|对白风格|叙述方式|目标受众|冲突强度|反转密度"
    r"|风格配置|创作配置|题材|类型|风格)"
    r"(?:改成|改为|换成|设为|设成|调成|调为|调至|调整为|调整成|修改为|定为)"
)
_STYLE_SCOPE_EXCLUDE_RE = re.compile(
    r"第\s*\d+\s*镜|镜头|分镜|生成.{0,6}(?:图|视频|海报|画面)|画一张|出图"
    r"|(?:角色|人物|场景|道具|资产|图片|海报)(?:的)?.{0,4}(?:风格|造型|形象|外观)"
)
_STYLE_CLAUSE_RE = re.compile(
    r"(?P<pre>[^，。；,;！？!?]{0,18}?)"
    r"(?:改成|改为|换成|设为|设成|调整为|调整成|调成|修改为|定为|(?<![因作行])为)"
    r"\s*(?P<target>[^\s，。；,;！？!?、]{1,18})"
)
_STYLE_FIELD_WORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("视觉", "画风", "美术", "画面风格"), "visual_style"),
    (("题材", "类型"), "genre_tags"),
    (("叙事",), "narrative_styles"),
    (("节奏",), "pacing"),
    (("情绪", "基调", "氛围"), "emotional_tone"),
    (("冲突",), "conflict_intensity"),
    (("反转",), "twist_density"),
    (("对白", "台词"), "dialogue_style"),
    (("叙述", "旁白"), "narration_mode"),
    (("受众", "观众"), "target_audience"),
)
_STYLE_FIELD_ORDER: tuple[str, ...] = (
    "visual_style", "genre_tags", "narrative_styles", "pacing", "emotional_tone",
    "twist_density", "dialogue_style", "narration_mode", "target_audience",
)


def _style_field_from_context(pre: str) -> str | None:
    for words, field in _STYLE_FIELD_WORDS:
        if any(w in pre for w in words):
            return field
    return None


def _clean_style_target(raw: str) -> str:
    t = (raw or "").strip("把将的了吧呀呢 ")
    for suffix in ("一点", "一些", "一点吧", "试试", "风格", "配置", "模式", "风", "吧", "呀"):
        if len(t) > len(suffix) and t.endswith(suffix):
            t = t[: -len(suffix)]
    return t.strip("的 ")


def _match_style_value(field: str, target: str) -> object | None:
    """把自然语言目标值映射到 style_config 的规范取值；无法识别返回 None。"""
    from app.services import style_config as sc

    t = target.strip()
    if not t:
        return None
    if field == "visual_style":
        for key, meta in sc.VISUAL_STYLES.items():
            label = meta.get("label") or key
            if t == key or t == label or (len(t) >= 2 and (t in label or label in t)):
                return key
        for words, key in sc._LEGACY_VISUAL_STYLE_ALIASES:
            if any(w in t or (len(w) >= 2 and t in w) for w in words):
                return key
        return None
    if field == "genre_tags":
        hits = [g for g in sc.GENRE_TAGS if g == t or t in g or g in t]
        if not hits:
            return None
        return [max(hits, key=len)]
    if field == "narrative_styles":
        hits = [k for k in sc.NARRATIVE_STYLES if k == t or t in k or k in t]
        return [max(hits, key=len)] if hits else None
    if field == "pacing":
        for key, meta in sc.PACING.items():
            label = meta.get("label") or ""
            if t == key or t == label or (len(t) >= 2 and (t in label or label in t)):
                return key
        return None
    if field == "emotional_tone":
        hits = [x for x in sc.EMOTIONAL_TONES if x == t or t in x or x in t]
        return [max(hits, key=len)] if hits else None
    if field == "conflict_intensity":
        for key, meta in sc.CONFLICT_INTENSITY.items():
            label = meta.get("label") or ""
            if t == key or t == label or (len(label) == 1 and label in t):
                return key
        return None
    if field == "twist_density":
        for key, meta in sc.TWIST_DENSITY.items():
            label = meta.get("label") or ""
            if t == key or t == label or (len(t) >= 2 and (t in label or label in t)):
                return key
        return None
    if field == "dialogue_style":
        for key, label in sc.DIALOGUE_STYLES.items():
            if t == key or t == label or (len(t) >= 2 and (t in label or label in t)):
                return key
        return None
    if field == "narration_mode":
        for key, label in sc.NARRATION_MODES.items():
            if t == key or t == label or (len(t) >= 2 and (t in label or label in t)):
                return key
        return None
    if field == "target_audience":
        for key, meta in sc.TARGET_AUDIENCES.items():
            label = meta.get("label") or ""
            if t == key or t == label or (len(t) >= 2 and (t in label or label in t)):
                return key
        return None
    return None


def parse_style_update_request(text: str) -> dict | None:
    """识别「修改项目风格/题材/节奏…」自由文本并抽取可提交的配置补丁。

    - 未命中配置修改意图 → None（调用方继续常规对话链路）
    - 命中但未识别出具体字段 → {}（调用方提示可选值，不落审批）
    - 命中且识别出字段 → {"visual_style": "chinese_ink", ...}（可直接交 request_style_update）
    """
    raw = (text or "").strip()
    if not raw or not _STYLE_UPDATE_RE.search(raw):
        return None
    if _STYLE_SCOPE_EXCLUDE_RE.search(raw):
        return None
    patch: dict = {}
    for m in _STYLE_CLAUSE_RE.finditer(raw):
        pre = m.group("pre") or ""
        target = _clean_style_target(m.group("target") or "")
        if not target:
            continue
        ctx_field = _style_field_from_context(pre)
        ordered = ([ctx_field] if ctx_field else []) + [
            f for f in _STYLE_FIELD_ORDER if f != ctx_field
        ]
        for field in ordered:
            if field in patch:
                continue
            # 冲突强度的标签是「低/中/高」单字，只在明确提到冲突时才匹配
            if field == "conflict_intensity" and ctx_field != "conflict_intensity":
                continue
            value = _match_style_value(field, target)
            if value is not None:
                patch[field] = value
                break
    return patch


def style_update_options_text() -> str:
    """可修改的风格配置选项说明（命中意图但缺少字段时用于引导）。"""
    from app.services import style_config as sc

    visuals = "、".join(m.get("label", k) for k, m in sc.VISUAL_STYLES.items())
    genres = "、".join(sc.GENRE_TAGS[:10]) + " 等"
    narratives = "、".join(sc.NARRATIVE_STYLES.keys())
    pacings = "、".join(m.get("label", k) for k, m in sc.PACING.items())
    tones = "、".join(sc.EMOTIONAL_TONES)
    return (
        "可以这样告诉我要改什么：\n"
        "- 题材：例如「题材改成悬疑推理」（可选：" + genres + "）\n"
        "- 视觉风格：例如「视觉风格改成国风水墨」（可选：" + visuals + "）\n"
        "- 叙事风格：" + narratives + "\n"
        "- 剧情节奏：" + pacings + "\n"
        "- 情绪基调：" + tones
    )
