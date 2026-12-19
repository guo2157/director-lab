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

DOMAINS: tuple[str, ...] = (
    DOMAIN_DRAMA,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_GENERAL,
    DOMAIN_CLARIFY,
    DOMAIN_VOICE,
    DOMAIN_SERIES,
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

    # 2.6（Phase A/C）：音色与系列续写强规则。
    # 必须排在短剧锚点之前：『帮角色甲换克隆音色，参考这段录音』里可能带『角色』，
    # 『继续写第 4 集』里的『第 4 集』会命中短剧锚点。
    if _VOICE_RE.search(raw):
        return DomainDecision(
            DOMAIN_VOICE, "命中音色强规则", matched="voice", strong=True
        )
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
    if t.startswith(("voice_", "run_voice_")):
        return DOMAIN_VOICE
    if t.startswith(("series_", "continue_episode", "batch_analysis_series", "render_series_")):
        return DOMAIN_SERIES
    return DOMAIN_DRAMA
