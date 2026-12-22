"""音乐领域的对话处理器（媒体对话计划 MC4 / §7.1）。

状态流转（会话 workflow_state 的 music 分区）：

    idle
     ├─ 用户给了完整歌词 → 敏感词过滤 → lyrics_review（歌词确认卡）
     └─ 用户只给了主题   → 后台写歌词小任务（统一 Task + 任务卡）
            → LLM 写歌词 → 过滤 → 插入结构标签 → 写歌词确认卡 + 消息事件
    lyrics_review：可以 → params ｜ 修改意见 → 改写（最多 5 轮）｜ 取消 → idle
    params：参数确认卡（缺省用默认值，不追问）→ 可以 → 提交生成
    overwrite：历史已满时的覆盖确认卡 → overwrite → 带 overwrite_oldest 重新提交

约定（与短剧处理器一致）：
- 处理器只产出 HandlerResult，不写助手回复、不提交事务（由 chat() 统一负责）；
- 后台写歌词线程自建 SessionLocal、自己提交，并广播 session.message.created；
- 裁决后续推进集中在 advance_after_resolution()，由 PendingResolver 复用，
  保证按钮路径与文字路径行为一致（P25）。
"""
from __future__ import annotations

import logging
import re
import threading
from typing import Callable
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_MUSIC

logger = logging.getLogger(__name__)

_STATE_VERSION = 2
_STATE_TS_KEY = "_updated_at"

STAGE_IDLE = "idle"
STAGE_LYRICS_REVIEW = "lyrics_review"
STAGE_PARAMS = "params"
STAGE_SUBMITTED = "submitted"

TARGET_LYRICS = "music_lyrics"
TARGET_PARAMS = "music_params"
TARGET_OVERWRITE = "music_overwrite"

TYPE_LYRICS_REVIEW = "music_lyrics_review"
TYPE_PARAMS_REVIEW = "music_params_review"
TYPE_OVERWRITE = "music_overwrite"

MAX_LYRIC_REVISIONS = 5
# MC6 串联（计划 §7.3）：写歌时记下『之后要做成 MV』，歌曲成功后主动发卡确认
CHAIN_MV = 'mv'
TARGET_CHAIN_OFFER = 'mv_chain_offer'
TYPE_CHAIN_OFFER = 'mv_chain_offer'



LYRICS_SYSTEM_PROMPT = (
    "你是专业作词人。根据用户给出的主题创作一首中文歌词，要求："
    "主歌—副歌结构完整，副歌可重复，行文口语化、有画面感，避免空泛口号；"
    "只输出歌词正文，不要标题、不要解释、不要结构标签。"
)


def register_lyrics_prompt() -> None:
    """把写歌词提示词登记进提示词仓库（可外置到 workspace/prompts 编辑）。"""
    from app.services.prompt_store import _register_default

    _register_default("music_lyrics_writer", LYRICS_SYSTEM_PROMPT)


register_lyrics_prompt()


# --- 会话状态（music 分区） -------------------------------------------------

def get_music_state(session) -> dict:
    raw = dict(session.workflow_state or {})
    if raw.get("v") == _STATE_VERSION:
        return dict(raw.get("music") or {})
    return {}


def set_music_state(db: Session, session, state: dict) -> None:
    """写入 music 分区（不提交事务，由调用方决定）。"""
    raw = dict(session.workflow_state or {})
    if raw.get("v") != _STATE_VERSION:
        drama = {k: v for k, v in raw.items()}
        raw = {
            "v": _STATE_VERSION,
            "focus_domain": "drama",
            "drama": drama,
            "music": {},
            "mv": {},
        }
        raw.update(drama)
    previous = dict(raw.get('music') or {})
    new_state = dict(state or {})
    # MC6：chain 独立于状态机，跨阶段保留（显式传 chain=None 才清除）
    if 'chain' not in new_state and previous.get('chain'):
        new_state['chain'] = dict(previous['chain'])
    if new_state.get('chain') is None:
        new_state.pop('chain', None)
    # RS1：挂起阶段的写入时间戳（存 JSON 内部，不受焦点切换等写路径刷新）；
    # 回到 idle 即结束阶段，不保留旧时间戳。
    if new_state.get('stage') not in (None, '', STAGE_IDLE):
        new_state[_STATE_TS_KEY] = datetime.now().isoformat(timespec="seconds")
    else:
        new_state.pop(_STATE_TS_KEY, None)
    raw['music'] = new_state
    session.workflow_state = raw
    session.updated_at = datetime.now()
    db.flush()


def _music_pending_ttl_hours() -> float:
    """挂起音乐阶段的有效期（小时），读 agent_pending_ttl_hours，默认 24。"""
    try:
        from app.core.config import get_settings

        value = getattr(get_settings(), "agent_pending_ttl_hours", 24.0)
        hours = float(value)
    except (TypeError, ValueError, ImportError):
        return 24.0
    return hours if hours > 0 else 24.0


def music_state_updated_at(state: dict) -> datetime | None:
    """music 分区内的写入时间戳（无则 None，视为不过期）。"""
    value = (state or {}).get(_STATE_TS_KEY)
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


def is_music_state_stale(state: dict, *, now=None, ttl_hours=None) -> bool:
    """挂起中的音乐阶段是否已超过有效期（无时间戳的历史数据视为未过期）。"""
    ts = music_state_updated_at(state)
    if ts is None:
        return False
    current = now or datetime.now()
    if current.tzinfo is not None:
        current = current.replace(tzinfo=None)
    ttl = _music_pending_ttl_hours() if ttl_hours is None else ttl_hours
    return (current - ts).total_seconds() > float(ttl) * 3600


def set_music_chain(db: Session, session, chain: dict | None) -> None:
    '''写入或清除音乐的 MV 串联意向（MC6 / §7.3）。

    chain={'next': 'mv', 'theme': 画面描述}；传 None 清除。不提交事务。
    '''
    state = dict(get_music_state(session))
    # 显式写 None 才能让 set_music_state 清除 chain（缺省表示沿用旧值）
    state['chain'] = None if chain is None else dict(chain)
    set_music_state(db, session, state)


_MV_CHAIN_HINT_RE = re.compile(r'(?:mv|音乐视频|音乐短片)', re.IGNORECASE)
_MV_CHAIN_WORD_RE = re.compile(
    r'(?:做|生成|拍|剪|转)成?.{0,4}(?:视频|短片|mv)', re.IGNORECASE
)


def detect_mv_chain(text: str, decision=None) -> dict | None:
    '''判断本条写歌请求是否同时要求做成 MV（§7.3 串联）。

    - 领域判定命中 music_chain_mv（『写首歌再做成 MV』）时直接记意向；
    - 兜底：文本同时出现 MV 名词与『做成视频 / 短片』动作，也记意向。
    返回 {'next': 'mv', 'theme': 画面线索}；不需要串联时返回 None。
    '''
    body = (text or '').strip()
    if not body:
        return None
    matched = getattr(decision, 'matched', None)
    chained = matched == 'music_chain_mv'
    if not chained:
        chained = bool(_MV_CHAIN_HINT_RE.search(body) and _MV_CHAIN_WORD_RE.search(body))
    if not chained:
        return None
    return {'next': CHAIN_MV, 'theme': _chain_theme(body)}


# 『画面是…』『主题：…』这类显式写法优先当作画面线索
_CHAIN_THEME_MARKER_RE = re.compile(r'(?:画面|主题)(?:是|为|：|:)\s*')


def _chain_theme(body: str) -> str:
    '''提炼 MV 串联的画面线索：优先显式『画面是…』，否则走 extract_topic。

    不能直接把原话去掉 MV 词就当主题——用户常把整首歌词贴进来，
    那样卡片里会出现几百字的歌词（走查问题：主题被原文污染）。
    '''
    head = _strip_lyrics_block(body)
    marker = _CHAIN_THEME_MARKER_RE.search(head)
    if marker:
        theme = head[marker.end():].strip('  ，,。；;、:：!！?？')
        if theme:
            return theme[:200]
    topic = extract_topic(head)
    if topic:
        return topic[:200]
    # 原话里没有可用主题时，沿用歌名/歌词首句，避免串联时再追问一次主题
    return _title_from_lyrics(body)[:200]


# --- 输入识别 ---------------------------------------------------------------

_LYRICS_TAG_RE = re.compile(
    r"\[\s*(verse|chorus|bridge|intro|outro|pre-chorus|hook|rap)", re.IGNORECASE
)
# 中文段落标签：用户贴歌词时常用 [前奏] / [主歌] / 【副歌】 这类写法，
# 只认英文标签会导致整首歌词被当成编曲描述，必须一起识别。
_CJK_LYRICS_TAG_RE = re.compile(
    r"^\s*[\[【]\s*(前奏|间奏|主歌|副歌|尾声|尾奏|桥段|导歌|说唱|副歌前的导歌|"
    r"verse|chorus|bridge|intro|outro|pre-chorus|hook|rap)[^\]]{0,10}[\]】]\s*$",
    re.IGNORECASE,
)

_STYLE_KEYWORDS = {
    "流行": "pop", "摇滚": "rock", "民谣": "folk", "电子": "electronic",
    "说唱": "hiphop", "嘻哈": "hiphop", "r&b": "rnb", "爵士": "jazz",
    "古典": "classical", "国风": "guofeng", "city pop": "citypop",
    "citypop": "citypop", "lo-fi": "lofi", "lofi": "lofi",
    "配乐": "soundtrack", "影视": "soundtrack",
}
_MOOD_KEYWORDS = {
    "欢快": "happy", "开心": "happy", "治愈": "healing", "温暖": "healing",
    "热血": "passionate", "燃": "passionate", "忧伤": "sad", "伤感": "sad",
    "浪漫": "romantic", "甜蜜": "romantic", "神秘": "mysterious",
    "紧张": "tense", "史诗": "epic", "大气": "epic", "慵懒": "lazy",
    "空灵": "ethereal",
}
_VOCAL_KEYWORDS = {
    "男声": "male", "男生": "male", "女声": "female", "女生": "female",
    "对唱": "duet", "童声": "child", "合唱": "choir",
    "纯音乐": "instrumental", "无人声": "instrumental",
}
_LANG_KEYWORDS = {"粤语": "cantonese", "英语": "english", "英文": "english", "普通话": "mandarin"}


def looks_like_lyrics(text: str) -> bool:
    """判断用户是否直接给了完整歌词（结构标签 / 多行 / 较长且分行）。"""
    body = (text or "").strip()
    if not body:
        return False
    if _LYRICS_TAG_RE.search(body):
        return True
    if any(_CJK_LYRICS_TAG_RE.match(line) for line in body.splitlines()):
        return True
    lines = [ln for ln in body.splitlines() if ln.strip()]
    if len(lines) >= 4:
        return True
    return len(body) >= 120 and "\n" in body


def _first_keyword(text: str, mapping: dict[str, str]) -> str:
    lowered = (text or "").lower()
    for keyword, value in mapping.items():
        if keyword in lowered:
            return value
    return ""


_TOPIC_ABOUT_RE = re.compile(r"关于(.{1,24}?)(?:的|之)")
# 用户手写的书名号标题优先级最高，避免把整段指令当成歌名
_QUOTED_TITLE_RE = re.compile(r"《([^》]{1,40})》")
# 显式写出的编曲描述，取到行尾为止
_CAPTION_RE = re.compile(r"编曲描述\s*[:：]?\s*([^\n]+)")
# 歌词段落标签：兼容 [Intro] / [Verse 1] / [前奏] / 【副歌】 等中英文写法
_LYRIC_TAG_RE = re.compile(r"^\s*[\[【]\s*[^\]】]{1,12}\s*[\]】]\s*$")
# 指令里常见的歌词引导语，拼进编曲描述会把用户意图淹没
_LYRICS_INTRO_RE = re.compile(
    r"^\s*(?:请|帮我|麻烦)?\s*(?:用|根据|按照|按)?\s*(?:下面|以下)?\s*(?:这|这份|这段)?\s*歌词"
    r"(?:如下)?\s*[，,。：:]?\s*"
)
_SONG_VERB_RE = re.compile(r"^\s*(?:用来|帮我|给我)?\s*(?:生成|写|做|创作)\s*(?:一首)?\s*\d*\s*秒?(?:的)?\s*歌[，,。]?\s*")
# 『并/再/然后…做成 MV/视频』是串联指令，不是歌名的一部分
_MV_CHAIN_CLAUSE_RE = re.compile(
    r"(?:并|再|然后|同时|之后|顺便)?\s*(?:把|将)?\s*(?:这首歌|它|这歌)?\s*"
    r"(?:做|生成|拍|剪|转|制作)成?\s*(?:一[个支部])?\s*(?:mv|视频|短片|音乐视频)",
    re.IGNORECASE,
)


def _title_from_lyrics(lyrics: str) -> str:
    """从歌词正文提炼歌名：跳过段落标签、元信息行与指令行，取第一个短句。"""
    for line in (lyrics or "").splitlines():
        text = line.strip()
        if not text or _LYRIC_TAG_RE.match(text):
            continue
        if _CAPTION_META_RE.match(text):
            continue
        if re.search(r"歌词|生成|写一首|做一首|编曲|时长|风格|人声", text):
            continue
        head = re.split(r"[，,。.！!？?～~、；;：:]", text)[0].strip()
        if len(head) >= 2:
            return head[:14]
    return ""


def _strip_lyrics_block(text: str) -> str:
    """裁掉粘贴进来的歌词块，只保留前面的指令部分。

    用户常把整首歌词直接贴进对话，若把原文整段当作编曲描述，音乐模型会收到
    一大段歌词文本，编曲意图被淹没。这里从第一个段落标签起截断。
    """
    kept = []
    for line in (text or "").splitlines():
        if _LYRIC_TAG_RE.match(line):
            break
        kept.append(line)
    return "\n".join(kept).strip()


def extract_topic(text: str) -> str:
    """从用户原话提炼歌曲主题（用作标题），提炼失败回退原文截断。

    走查问题 2：标题不能直接截断原话，否则出现《帮我写一首关于冬天的歌》
    这类标题；优先取『关于 X 的』与『主题：X』，再回退剥掉写歌引导词。
    """
    # 『歌曲名称：…』『音乐风格：…』这类元信息行不是主题，先整行剔掉
    body = "\n".join(
        line for line in (text or "").strip().splitlines()
        if not _CAPTION_META_RE.match(line.strip())
    ).strip()
    if not body:
        return ""
    m = _TOPIC_ABOUT_RE.search(body)
    if m and m.group(1).strip():
        return m.group(1).strip()[:40]
    m = re.search(r"主题(?:是|为|：|:)\s*(\S{1,40})", body)
    if m and m.group(1).strip():
        return m.group(1).strip()[:40]
    stripped = body
    changed = True
    while changed:
        changed = False
        for word in (
            "请", "帮我", "麻烦", "给我", "我想", "想要", "来一首", "写一首",
            "写首", "作一首", "写个", "创作一首", "生成一首", "写", "作", "来",
        ):
            if stripped.startswith(word):
                stripped = stripped[len(word):].lstrip(" ：:,，")
                changed = True
    # 『写一首歌并做成 MV』这类串联指令：MV 子句不是歌名，先整段去掉，
    # 否则标题会变成『歌并做成 MV。』这种半截指令。
    stripped = _MV_CHAIN_CLAUSE_RE.sub("", stripped).strip("  ，,。；;、:：!！?？")
    stripped = re.sub(r"的?(?:歌|歌曲|曲子)$", "", stripped).strip()
    # 仍然带指令动词说明没有可用主题，交给调用方回退（歌词首句 / 未命名）
    if not stripped or re.search(r"做成|生成|写一首|做一首|创作|编曲", stripped):
        return ""
    return stripped[:40]


_CAPTION_META_RE = re.compile(
    r"^\s*(?:歌名|歌曲名称|曲名|名字|标题|音乐风格|风格|曲风|情绪|情感|人声|演唱|"
    r"语言|语种|时长|时长秒数|歌词)\s*[：:]\s*(.*)$"
)
# 『音乐风格：轻快夏日流行、女歌手、明亮吉他…』这类行的值就是编曲意图；
# 用户常用『；』把多个元信息写在同一行，取到分号为止
_STYLE_LINE_RE = re.compile(
    r"(?:音乐风格|风格|曲风|编曲)\s*[：:]\s*([^；;\n]+)"
)


def _caption_from_text(body: str) -> str:
    """提炼编曲描述：优先显式风格行，其次剥掉元信息行后的指令。"""
    m = _CAPTION_RE.search(body)
    if m and m.group(1).strip():
        return m.group(1).strip()
    m = _STYLE_LINE_RE.search(body)
    if m and m.group(1).strip():
        return m.group(1).strip()
    kept = []
    for line in _strip_lyrics_block(body).splitlines():
        text = line.strip()
        if not text or _CAPTION_META_RE.match(text):
            continue
        kept.append(text)
    return "\n".join(kept).strip()


def _lyrics_body(text: str) -> str:
    """只保留歌词正文：去掉『歌曲名称：』这类元信息行与写歌指令行。

    用户常把『帮我写一首歌…/歌曲名称：…/音乐风格：…/歌词：』和歌词一起发来，
    原样回显会让确认卡塞满与歌词无关的说明。
    """
    kept = []
    for line in (text or "").lstrip("\ufeff").splitlines():
        stripped = line.strip()
        if _CAPTION_META_RE.match(stripped):
            continue
        # 写歌指令行（『帮我写一首歌…』）不是歌词；必须带『一首/首/个』才判定，
        # 否则『做你的太阳』这类真实歌词行会被误删
        if re.match(
            r"^\s*(?:请|帮我|麻烦|给我|我想)?\s*"
            r"(?:写|做|创作|生成)\s*(?:一首|一|首|个|支)\s*",
            stripped,
        ):
            continue
        kept.append(line.rstrip())
    body = "\n".join(kept).strip("\n")
    return body or (text or "").strip()


def extract_params(text: str, *, topic: str = "", lyrics: str = "") -> dict:
    """从用户原话提取音乐参数，缺的用默认值（不追问）。"""
    from app.core.config import get_settings

    settings = get_settings()
    body = (text or "").lstrip("\ufeff")
    title_match = re.search(
        r"(?:歌名|歌曲名称|曲名|名字|标题)(?:叫|是|为)?\s*[：:]?\s*"
        r"[《『\"“]?([^》』\"”，,。；;\n]{1,40})",
        body,
    )
    quoted = _QUOTED_TITLE_RE.search(body)
    title = (
        (quoted.group(1).strip() if quoted else "")
        or (title_match.group(1).strip() if title_match else "")
        or extract_topic(topic)
        or extract_topic(body)
    )
    caption = _caption_from_text(body)
    if caption:
        # 剥掉『用下面这份歌词生成一首 X 秒的歌』这类引导语，只留编曲意图
        cleaned = caption
        for _ in range(2):
            for pattern in (_LYRICS_INTRO_RE, _SONG_VERB_RE, _MV_CHAIN_CLAUSE_RE):
                newer = pattern.sub("", cleaned, count=1).strip()
                if newer and newer != cleaned:
                    cleaned = newer
        if cleaned:
            caption = cleaned
    # 指令式原话（无书名号）会被整句当成歌名，过长或含指令词时改用歌词首句
    if not title or len(title) > 16 or re.search(r"生成|写一首|做一首|歌词", title):
        title = _title_from_lyrics(lyrics) or title[:14] or "未命名歌曲"
    duration_match = re.search(r"(\d{1,3})\s*秒|时长\s*(\d{1,3})", body)
    duration = settings.music_default_duration_seconds
    if duration_match:
        try:
            duration = int(duration_match.group(1) or duration_match.group(2))
        except (TypeError, ValueError):
            duration = settings.music_default_duration_seconds
    duration = max(10, min(int(duration), int(settings.music_max_duration_seconds)))
    return {
        "title": title,
        "lyrics": lyrics.strip(),
        "style": _first_keyword(body, _STYLE_KEYWORDS) or "pop",
        "mood": _first_keyword(body, _MOOD_KEYWORDS) or "healing",
        "vocal_gender": _first_keyword(body, _VOCAL_KEYWORDS) or "female",
        "language": _first_keyword(body, _LANG_KEYWORDS) or "mandarin",
        "free_text": caption.strip()[:800],
        "duration_seconds": duration,
    }


_STYLE_LABELS = {
    "pop": "流行", "rock": "摇滚", "folk": "民谣", "electronic": "电子",
    "hiphop": "说唱", "rnb": "R&B", "jazz": "爵士", "classical": "古典",
    "guofeng": "国风", "citypop": "City Pop", "lofi": "Lo-Fi",
    "soundtrack": "影视配乐",
}
_MOOD_LABELS = {
    "happy": "欢快", "healing": "治愈", "passionate": "热血", "sad": "伤感",
    "romantic": "浪漫", "mysterious": "神秘", "tense": "紧张", "epic": "史诗",
    "lazy": "慵懒", "ethereal": "空灵",
}
_VOCAL_LABELS = {
    "male": "男声", "female": "女声", "duet": "对唱", "child": "童声",
    "choir": "合唱", "instrumental": "纯音乐",
}
_LANG_LABELS = {"mandarin": "普通话", "cantonese": "粤语", "english": "英语"}


def _params_summary(params: dict) -> str:
    """参数确认卡的摘要：中文标签 + 截断的编曲描述，避免整段歌词刷屏。"""
    style = _STYLE_LABELS.get(str(params.get("style") or ""), params.get("style") or "流行")
    mood = _MOOD_LABELS.get(str(params.get("mood") or ""), params.get("mood") or "治愈")
    vocal = _VOCAL_LABELS.get(
        str(params.get("vocal_gender") or ""), params.get("vocal_gender") or "女声"
    )
    lang = _LANG_LABELS.get(str(params.get("language") or ""), params.get("language") or "普通话")
    caption = str(params.get("free_text") or "").strip()
    # 编曲描述只留一行，超长截断；换行会撑爆卡片
    caption = re.sub(r"\s*\n+\s*", "；", caption)
    if len(caption) > 80:
        caption = caption[:80] + "…"
    return (
        f"标题：{params.get('title') or '（未命名）'}\n"
        f"风格：{style}｜情绪：{mood}\n"
        f"人声：{vocal}｜语言：{lang}\n"
        f"时长：{params.get('duration_seconds')} 秒\n"
        f"编曲描述：{caption or '（默认）'}"
    )


# --- 确认卡 -----------------------------------------------------------------

def create_music_confirmation(
    db: Session,
    session_id: str,
    *,
    target_type: str,
    confirmation_type: str,
    question: str,
    args: dict,
    version: int = 1,
    round_no: int = 1,
):
    """创建音乐确认卡（幂等：同会话同对象同版本同轮次已有 pending 时复用）。"""
    from app.models import AgentConfirmation
    from app.models.ids import agent_confirmation_id
    from app.services import review_confirmation as rc

    key = rc.build_idempotency_key(
        session_id=session_id,
        project_id=None,
        target_type=target_type,
        target_version=version,
        round_no=round_no,
        confirmation_type=confirmation_type,
    )
    existing = (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.idempotency_key == key,
            AgentConfirmation.status == rc.STATUS_PENDING,
        )
        .first()
    )
    if existing is not None:
        # 走查问题 4：复用已有 pending 卡时标记非新建，调用方据此跳过重复下发
        existing._music_newly_created = False
        return existing
    confirmation = AgentConfirmation(
        id=agent_confirmation_id(),
        kind=rc.KIND_ARTIFACT_REVIEW,
        task_id=None,
        tool_name="",
        args=args,
        status=rc.STATUS_PENDING,
        session_id=session_id,
        project_id=None,
        target_type=target_type,
        target_id="",
        target_version=version,
        round=round_no,
        confirmation_type=confirmation_type,
        question=question,
        allowed_responses=rc.EXTENDED_ALLOWED_RESPONSES,
        idempotency_key=key,
    )
    confirmation._music_newly_created = True
    db.add(confirmation)
    db.flush()
    return confirmation


def push_confirmation_message(db: Session, session_id: str, confirmation, *, content: str, extra: dict | None = None) -> str:
    """把确认卡作为助手消息写入并发 session.message.created。"""
    from app.services import review_confirmation as rc
    from app.services.chat.messages import append_session_message

    payload = {
        "route_action": "music_confirmation",
        "confirmation": rc.to_card(confirmation),
    }
    payload.update(extra or {})
    message = append_session_message(
        db, session_id, role="assistant", content=content, payload=payload, emit_event=True
    )
    return message.id


def offer_mv_chain(db: Session, session_id: str, music) -> bool:
    '''歌曲成功后按 chain 意向发 mv_chain_offer 卡（MC6 / §7.3）。

    只有写歌时明确说过『再做 MV』才发卡；发过即清除意向，避免重复询问。
    调用方负责提交事务（媒体任务桥的 _run_hook 统一提交）。
    '''
    from app.models.agent import AgentSession

    session = db.get(AgentSession, session_id)
    if session is None or getattr(session, 'status', '') == 'archived':
        return False
    chain = dict(get_music_state(session).get('chain') or {})
    if chain.get('next') != CHAIN_MV:
        return False
    if not getattr(music, 'audio_path', None):
        return False
    theme = str(chain.get('theme') or '')[:200]
    title = str(getattr(music, 'title', '') or '这首歌')
    question = (
        '《' + title + '》已经生成好了。'
        + ('画面按『' + theme + '』来做？' if theme else '')
        + '要接着做成 MV 吗？回复『可以』我就开始，回复『不用』就到此为止。'
    )
    confirmation = create_music_confirmation(
        db,
        session_id,
        target_type=TARGET_CHAIN_OFFER,
        confirmation_type=TYPE_CHAIN_OFFER,
        question=question,
        args={'music_task_id': str(getattr(music, 'id', '')), 'theme': theme},
    )
    set_music_chain(db, session, None)
    push_confirmation_message(db, session_id, confirmation, content=question)
    return True


# --- 提交生成 ---------------------------------------------------------------

def submit_music(
    db: Session,
    session,
    params: dict,
    base_payload: dict,
    *,
    overwrite_oldest: bool = False,
) -> tuple[str, dict]:
    """提交音乐生成；成功时挂统一任务阶段并返回任务卡。"""
    from fastapi import HTTPException
    from app.music import service as music_service

    payload = dict(params or {})
    payload["session_id"] = session.id
    if overwrite_oldest:
        payload["overwrite_oldest"] = True
    try:
        music_task = music_service.create_task(db, payload)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        code = detail.get("code") or "music_submit_failed"
        if code == "history_limit_reached":
            oldest = detail.get("oldest_lyrics") or ""
            question = (
                f"音乐历史记录已达上限（{detail.get('history_limit')} 条），"
                "是否覆盖最旧的一条？"
                + (f"\n最旧记录片段：{oldest}" if oldest else "")
            )
            confirmation = create_music_confirmation(
                db,
                session.id,
                target_type=TARGET_OVERWRITE,
                confirmation_type=TYPE_OVERWRITE,
                question=question,
                args={"params": params},
            )
            set_music_state(db, session, {"stage": STAGE_PARAMS, "params": params})
            from app.services import review_confirmation as rc

            return (
                question + "\n\n回复『可以』或『覆盖』我就覆盖最旧记录重新生成；回复『取消』则放弃本次提交。",
                {
                    **base_payload,
                    "music_stage": STAGE_PARAMS,
                    "confirmation": rc.to_card(confirmation),
                },
            )
        message = detail.get("message") or str(exc)
        return (
            f"音乐提交失败：{message}。可以调整参数后再说一次，例如换个标题或缩短时长。",
            {**base_payload, "music_stage": STAGE_PARAMS, "music_error": code},
        )

    # MC3 桥接：确保有宿主统一 Task 与阶段，任务卡显示排队位次与预计时间
    from app.services import media_task_bridge as bridge
    from app.services import task_orchestrator as orch

    unified = bridge.ensure_media_task(
        db,
        session_id=session.id,
        task_type="music",
        title=f"生成歌曲：{payload.get('title') or '未命名'}",
        ref_type="music_task",
        ref_id=music_task.id,
        stage_key="music_generate",
        stage_name="生成歌曲",
    )
    set_music_state(
        db,
        session,
        {
            "stage": STAGE_SUBMITTED,
            "params": params,
            "music_task_id": music_task.id,
            "task_id": unified.id if unified is not None else None,
        },
    )
    task_card = orch.task_payload(db, unified) if unified is not None else None
    reply = (
        f"已提交生成：《{payload.get('title') or '未命名'}》。\n"
        f"风格 {payload.get('style')}｜{payload.get('mood')}｜时长 {payload.get('duration_seconds')} 秒。\n"
        "生成完成后歌曲会出现在对话里，可以播放、下载，也可以让我做成 MV。"
    )
    return (
        reply,
        {
            **base_payload,
            "route_action": "music_submitted",
            "music_stage": STAGE_SUBMITTED,
            "music_task_id": music_task.id,
            "task_card": task_card,
        },
    )


# --- 裁决后续推进（供 PendingResolver 复用） --------------------------------

def advance_after_resolution(
    db: Session,
    session,
    confirmation,
    action: str,
    comment: str | None,
    label: str,
    base_payload: dict,
) -> tuple[str, dict]:
    """音乐确认卡裁决后的确定性推进（按钮与文字路径共用）。"""
    target = (confirmation.target_type or "").strip()
    args = dict(confirmation.args or {})

    if action == "cancel":
        set_music_state(db, session, {"stage": STAGE_IDLE})
        return (
            f"好的，已取消{label}，不会提交音乐生成。需要重新开始时告诉我主题或歌词即可。",
            {**base_payload, "music_stage": STAGE_IDLE},
        )

    if target == TARGET_LYRICS:
        lyrics = str(args.get("lyrics") or "")
        brief = {k: args.get(k) for k in ("topic", "style", "mood", "vocal_gender", "language")}
        if action in ("approve", "overwrite"):
            params = extract_params(
                str(args.get("source_text") or "") or str(args.get("topic") or ""),
                topic=str(args.get("topic") or ""),
                lyrics=lyrics,
            )
            return _goto_params(db, session, params, base_payload)
        if action in ("reject", "revise", "regenerate"):
            if not comment:
                return (
                    f"收到，当前{label}暂不通过。请告诉我具体要改的地方（例如『副歌更燃一些』），我改完再给你确认。",
                    {**base_payload, "music_stage": STAGE_LYRICS_REVIEW},
                )
            return _revise_lyrics(db, session, confirmation, lyrics, comment, brief, base_payload)
        return (
            f"当前{label}继续保持待确认，你可以提修改意见。",
            {**base_payload, "music_stage": STAGE_LYRICS_REVIEW},
        )

    if target == TARGET_PARAMS:
        params = dict(args.get("params") or {})
        if action in ("approve", "overwrite"):
            return submit_music(db, session, params, base_payload)
        if action in ("reject", "revise", "regenerate"):
            if comment:
                merged = dict(params)
                merged.update(extract_params(comment, topic=str(params.get("title") or ""), lyrics=str(params.get("lyrics") or "")))
                return _goto_params(db, session, merged, base_payload)
            return (
                f"收到，当前{label}暂不提交。告诉我需要调整哪一项（风格、情绪、人声、时长），我改后再确认。",
                {**base_payload, "music_stage": STAGE_PARAMS},
            )
        return (
            f"当前{label}继续保持待确认，确认后我再提交生成。",
            {**base_payload, "music_stage": STAGE_PARAMS},
        )

    if target == TARGET_OVERWRITE:
        params = dict(args.get("params") or {})
        if action in ("approve", "overwrite"):
            return submit_music(db, session, params, base_payload, overwrite_oldest=True)
        set_music_state(db, session, {"stage": STAGE_IDLE})
        return (
            "好的，本次不覆盖历史记录，也没有提交生成。需要时告诉我新的主题或歌词。",
            {**base_payload, "music_stage": STAGE_IDLE},
        )

    set_music_state(db, session, {"stage": STAGE_IDLE})
    return (
        f"收到，{label}已按您的答复记录。",
        {**base_payload, "music_stage": STAGE_IDLE},
    )


def _goto_params(db: Session, session, params: dict, base_payload: dict) -> tuple[str, dict]:
    """歌词确认通过：生成参数确认卡（直接可提交）。

    只产出文案与卡片，不自行写助手消息——写入由调用方统一负责（P5/P25），
    否则同一条确认卡会被写两次，前端渲染成两张一样的卡。
    """
    from app.services import review_confirmation as rc

    question = "确认按以下参数生成歌曲吗？\n" + _params_summary(params) + "\n\n回复『可以』我就开始生成。"
    confirmation = create_music_confirmation(
        db,
        session.id,
        target_type=TARGET_PARAMS,
        confirmation_type=TYPE_PARAMS_REVIEW,
        question=question,
        args={"params": params},
    )
    set_music_state(db, session, {"stage": STAGE_PARAMS, "params": params})
    return (
        question,
        {
            **base_payload,
            "music_stage": STAGE_PARAMS,
            "music_params": params,
            "confirmation": rc.to_card(confirmation),
        },
    )


def _revise_lyrics(
    db: Session,
    session,
    confirmation,
    lyrics: str,
    advice: str,
    brief: dict,
    base_payload: dict,
) -> tuple[str, dict]:
    """按修改意见改写歌词并重开确认卡（最多 5 轮）。"""
    round_no = int(confirmation.round or 1)
    if round_no >= MAX_LYRIC_REVISIONS:
        return (
            f"这首歌的歌词已经改了 {round_no} 轮，达到上限。建议直接确认这版，"
            "或者把歌词贴给我，我按你的版本直接生成。",
            {**base_payload, "music_stage": STAGE_LYRICS_REVIEW, "music_revision_limit": True},
        )
    try:
        revised = revise_lyrics(lyrics, advice)
    except Exception as exc:  # noqa: BLE001
        logger.exception("music lyrics revise failed")
        return (
            f"歌词修改失败：{exc}。可以稍后再试，或直接把歌词贴给我。",
            {**base_payload, "music_stage": STAGE_LYRICS_REVIEW, "music_error": "lyrics_revise_failed"},
        )
    new_round = round_no + 1
    question = "这是修改后的歌词，确认可以吗？\n\n" + _lyrics_body(revised) + "\n\n回复『可以』进入参数确认，继续提意见我就接着改。"
    new_confirmation = create_music_confirmation(
        db,
        session.id,
        target_type=TARGET_LYRICS,
        confirmation_type=TYPE_LYRICS_REVIEW,
        question=question,
        args={
            "lyrics": revised,
            "topic": brief.get("topic") or "",
            "style": brief.get("style") or "",
            "mood": brief.get("mood") or "",
            "vocal_gender": brief.get("vocal_gender") or "",
            "language": brief.get("language") or "",
            "source_text": advice,
        },
        version=new_round,
        round_no=new_round,
    )
    set_music_state(db, session, {"stage": STAGE_LYRICS_REVIEW, "round": new_round})
    from app.services import review_confirmation as rc

    return (
        question,
        {
            **base_payload,
            "music_stage": STAGE_LYRICS_REVIEW,
            "music_round": new_round,
            "music_lyrics": revised,
            "confirmation": rc.to_card(new_confirmation),
        },
    )


# --- LLM 辅助 ---------------------------------------------------------------

def write_lyrics(topic: str, *, style: str = "", mood: str = "", vocal_gender: str = "", language: str = "") -> str:
    """调用 LLM 写歌词（同步；后台线程调用）。"""
    from app.integrations.llm import LLMClient
    from app.services.prompt_store import get_prompt

    ensure_prompts()
    system = get_prompt("music_lyrics_writer")
    user = (
        f"主题：{topic}\n"
        f"风格：{style or '未指定'}｜情绪：{mood or '未指定'}｜"
        f"人声：{vocal_gender or '未指定'}｜语言：{language or '普通话'}"
    )
    text = LLMClient().chat(system, user, json_mode=False)
    return (text or "").strip()


def revise_lyrics(lyrics: str, advice: str) -> str:
    """按用户意见改写歌词（同步）。"""
    from app.integrations.llm import LLMClient

    system = (
        "你是专业作词人。用户会给出歌词和改进意见，请按要求改写，"
        "保留原有主题与结构，只输出修改后的完整歌词正文，不要解释。"
    )
    user = f"改进意见：{advice}\n\n原歌词：\n{lyrics}"
    text = LLMClient().chat(system, user, json_mode=False)
    return (text or "").strip()


def ensure_prompts() -> None:
    """提示词仓库集中注册（幂等）。"""
    from app.services.prompt_store import ensure_registered

    register_lyrics_prompt()
    ensure_registered()


# --- 后台写歌词小任务 -------------------------------------------------------


def _lyrics_job_running(db: Session, session_id: str):
    """本会话是否有进行中的后台写歌词任务（queued / running）。

    FX6：加入过期判定。线程活在进程内，一旦任务长时间没有进展（超过
    llm_timeout + 120 秒都没更新），说明线程已死，先置 failed 再返回 None，
    否则会话会一直提示「歌词正在创作中」且永远起不了新任务。
    """
    from app.core.config import get_settings
    from app.models import Job, Task
    from app.services import task_orchestrator as orch

    rows = (
        db.query(Task)
        .filter(
            Task.session_id == session_id,
            Task.task_type == "music_lyrics",
            Task.status.in_(("queued", "running")),
        )
        .order_by(Task.created_at.desc())
        .all()
    )
    # RS6：v2 流水线里写歌词 Job 关联的统一任务 task_type 可能来自执行器声明的
    # 意图（如 generate_request）而不是 music_lyrics，单查 Task.task_type 会漏判，
    # 导致「进行中守卫 / 取消分支」失效。这里补查本会话 queued/running 的
    # chat.music_lyrics Job，并把它们关联的任务一并纳入（按 id 去重）。
    seen_ids = {t.id for t in rows}
    jobs = (
        db.query(Job)
        .filter(
            Job.job_type == "chat.music_lyrics",
            Job.status.in_(("queued", "running")),
        )
        .all()
    )
    for job in jobs:
        params = job.params or {}
        if params.get("session_id") != session_id:
            continue
        task_id = params.get("task_id")
        task = db.get(Task, task_id) if task_id else None
        if task is not None and task.id not in seen_ids:
            rows.append(task)
            seen_ids.add(task.id)
    if not rows:
        return None
    settings = get_settings()
    stale_after = float(getattr(settings, "llm_timeout_seconds", 600.0) or 600.0) + 120.0
    # created_at / updated_at 由数据库 func.now() 写成 UTC；必须用 UTC 比较，
    # 否则在 UTC+8 机器上刚创建的任务会被立刻判成过期
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    alive = None
    for task in rows:
        updated = task.updated_at or task.created_at
        if updated is not None and (now - updated).total_seconds() > stale_after:
            orch.fail_task(
                db,
                task,
                error_code="lyrics_timeout",
                error_msg="写歌词长时间没有进展，已释放，请重新发起",
            )
            continue
        alive = task
    db.flush()
    return alive


def cancel_pending_lyrics_confirmations(db: Session, session_id: str) -> int:
    """取消该会话里 pending 的歌词确认卡（FX6：卡刚建好、用户就取消的窄窗口）。

    线程取消分支和后台线程完成前的复核都会用到；卡片取消后用户说的
    「可以 / 不行」不会再被一张已取消的歌词卡接走。
    """
    from app.models.agent import AgentConfirmation
    from app.services.chat.messages import append_session_message

    cards = (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.session_id == session_id,
            AgentConfirmation.status == "pending",
            AgentConfirmation.target_type == TARGET_LYRICS,
        )
        .all()
    )
    for card in cards:
        card.status = "cancelled"
        card.resolved_at = datetime.now()
        card.resolution = {"resolution": "cancel", "matched_by": "lyrics_task_cancelled"}
        append_session_message(
            db,
            session_id,
            role="approval",
            content="",
            payload={
                "confirmation_id": card.id,
                "kind": card.kind,
                "confirmation_type": card.confirmation_type,
                "target_type": card.target_type,
                "target_id": card.target_id,
                "action": "cancelled",
                "resolution": "cancel",
                "comment": None,
                "user_response": None,
            },
            emit_event=True,
        )
    return len(cards)


def _create_lyrics_task(db: Session, session, *, topic: str, brief: dict):
    """建统一任务 + 阶段 + 首步（只 flush，提交由 chat() 统一负责）。"""
    from app.services import task_orchestrator as orch

    task = orch.create_task(
        db,
        session_id=session.id,
        task_type="music_lyrics",
        title=f"写歌词：{topic[:40]}",
    )
    orch.start_task(db, task)
    stage = orch.add_stage(db, task, stage_key="lyrics", stage_name="创作歌词")
    orch.start_stage(db, task, stage)
    orch.set_task_step(db, task, step="writing_lyrics", message="正在创作歌词", progress=20)
    # 处理器不提交事务（P26）：任务与用户消息由 chat() 统一提交
    db.flush()
    return task


def start_lyrics_job(db: Session, session, *, topic: str, brief: dict):
    """创建统一任务并**立即**起后台线程写歌词（返回 Task）。

    保留原签名：调用方在事务已提交或不需要等提交时用它。
    """
    task = _create_lyrics_task(db, session, topic=topic, brief=brief)
    _spawn_lyrics_thread(task.id, session.id, {"topic": topic, **brief})
    return task


def prepare_lyrics_job(db: Session, session, *, topic: str, brief: dict):
    """创建任务并返回 (task, starter)，由调用方在 commit 之后调用 starter。

    FX10a：处理器不提交事务，线程必须等 chat() commit 之后才能看到任务。
    改造前靠线程里「最多等 10 秒轮询任务是否可见」兜底；现在改为
    HandlerResult.post_commit 在 commit 之后启动，线程一启动任务就已经落库。
    """
    task = _create_lyrics_task(db, session, topic=topic, brief=brief)
    payload = {"topic": topic, **brief}

    def _start() -> None:
        _spawn_lyrics_thread(task.id, session.id, payload)

    return task, _start


def _spawn_lyrics_thread(task_id: str, session_id: str, payload: dict) -> None:
    threading.Thread(
        target=_run_lyrics_job,
        args=(task_id, session_id, payload),
        daemon=True,
        name=f"music-lyrics-{task_id}",
    ).start()


def _run_lyrics_job(
    task_id: str,
    session_id: str,
    brief: dict,
    reply_to: str | None = None,
    job_id: str | None = None,
) -> None:
    """后台写歌词：LLM → 敏感词过滤 → 结构标签 → 歌词确认卡 → 关阶段。"""
    from app.core.database import SessionLocal
    from app.music import service as music_service
    from app.models import Task, TaskStage
    from app.services import task_orchestrator as orch

    db = SessionLocal()
    try:
        # FX10a / RS2：线程由 ChatTurn.commit 在业务事务提交之后启动，
        # 任务此时必然已可见，无需轮询等待。
        task = db.get(Task, task_id)
        if task is None:
            logger.warning("music lyrics job: task %s not visible", task_id)
            return
        topic = str(brief.get("topic") or "")
        try:
            lyrics = write_lyrics(
                topic,
                style=str(brief.get("style") or ""),
                mood=str(brief.get("mood") or ""),
                vocal_gender=str(brief.get("vocal_gender") or ""),
                language=str(brief.get("language") or ""),
            )
            # FX6：LLM 期间用户可能已经取消任务。写任何东西之前先重读真实状态，
            # 不是 running 就直接退出——不建卡、不发消息、不改任务。
            db.expire_all()
            task = db.get(Task, task_id)
            if task is None or task.status != "running":
                logger.info(
                    "music lyrics job %s 已不是 running（%s），放弃出卡",
                    task_id,
                    getattr(task, "status", None),
                )
                return
            if not lyrics:
                raise ValueError("LLM 返回空歌词")
            orch.set_task_step(db, task, step="filtering", message="检查歌词内容", progress=60)
            hit = music_service.check_sensitive(lyrics)
            if hit:
                raise ValueError(f"歌词包含敏感词（{hit}），请换个主题或自己提供歌词")
            try:
                tagged = music_service.insert_lyrics_tags({"lyrics": lyrics})
                if tagged and tagged.strip():
                    lyrics = tagged.strip()
            except Exception:  # noqa: BLE001  标签失败不阻塞主流程
                logger.warning("insert_lyrics_tags failed, keep raw lyrics", exc_info=True)
        except Exception as exc:  # noqa: BLE001
            logger.exception("music lyrics job failed")
            # FX6：失败分支同样先重读状态——用户已取消的任务不该再收到失败消息
            db.expire_all()
            task = db.get(Task, task_id)
            if task is None or task.status not in ("queued", "running"):
                logger.info(
                    "music lyrics job %s 已不是活动状态（%s），跳过失败回写",
                    task_id,
                    getattr(task, "status", None),
                )
                return
            message = f"写歌词失败：{exc}。可以换个说法再试，或直接把歌词贴给我。"
            from app.services.chat.messages import append_session_message

            _fail_payload = {"route_action": "music_lyrics_failed"}
            if reply_to:
                _fail_payload["reply_to"] = reply_to
            if job_id:
                _fail_payload["job_id"] = job_id
                _fail_payload["async_job_id"] = job_id
                _fail_payload["async_job_type"] = "chat.music_lyrics"
            append_session_message(
                db,
                session_id,
                role="assistant",
                content=message,
                payload=_fail_payload,
                emit_event=True,
            )
            stage = (
                db.query(TaskStage)
                .filter(TaskStage.task_id == task.id, TaskStage.ref_id.is_(None))
                .first()
            )
            if stage is not None:
                orch.finish_stage(db, task, stage, "failed", result={"error": str(exc)})
            orch.fail_task(db, task, error_code="music_lyrics_failed", error_msg=str(exc))
            db.commit()
            return

        topic_display = extract_topic(topic) or topic
        # FX6：出卡前再复核一次（敏感词检查 / 打标签期间用户也可能取消）
        db.expire_all()
        task = db.get(Task, task_id)
        if task is None or not orch.is_task_active(db, task_id):
            logger.info(
                "music lyrics job %s 已非活动状态（%s），放弃出卡",
                task_id,
                getattr(task, "status", None),
            )
            return
        question = (
            f"《{topic_display}》的歌词写好了，确认可以吗？\n\n" + lyrics +
            "\n\n回复『可以』进入参数确认；要改就直说（例如『副歌更燃』），最多改 5 轮。"
        )
        confirmation = create_music_confirmation(
            db,
            session_id,
            target_type=TARGET_LYRICS,
            confirmation_type=TYPE_LYRICS_REVIEW,
            question=question,
            args={
                "lyrics": lyrics,
                "topic": topic,
                "style": str(brief.get("style") or ""),
                "mood": str(brief.get("mood") or ""),
                "vocal_gender": str(brief.get("vocal_gender") or ""),
                "language": str(brief.get("language") or ""),
                "source_text": topic,
            },
        )
        if getattr(confirmation, "_music_newly_created", True):
            # 走查问题 4：pending 卡被复用（同幂等键）时不再重复下发卡片消息
            _extra = {"music_lyrics": lyrics}
            if reply_to:
                _extra["reply_to"] = reply_to
            if job_id:
                _extra["job_id"] = job_id
                _extra["async_job_id"] = job_id
                _extra["async_job_type"] = "chat.music_lyrics"
            push_confirmation_message(
                db,
                session_id,
                confirmation,
                content=question,
                extra=_extra,
            )
        stage = (
            db.query(TaskStage)
            .filter(TaskStage.task_id == task.id)
            .order_by(TaskStage.stage_index)
            .first()
        )
        if stage is not None:
            orch.finish_stage(db, task, stage, "succeeded", result={"lyrics_chars": len(lyrics)})
        orch.complete_task(db, task, summary="歌词已写好并提交确认")
        db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("music lyrics job crashed")
        db.rollback()
    finally:
        db.close()


# --- 对话处理器 -------------------------------------------------------------

class MusicSongHandler:
    """音乐领域对话：歌词确认 → 参数确认 → 提交生成。"""

    name = "music.song"
    domain = DOMAIN_MUSIC
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return ctx.domain == DOMAIN_MUSIC

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.core.config import get_settings

        settings = get_settings()
        if not bool(getattr(settings, "music_tool_enabled", False)):
            return HandlerResult(
                "音乐工具未启用，暂时不能写歌。可以在设置里打开 music_tool_enabled 后再试。",
                {"route_action": "music_tool_disabled", "domain": DOMAIN_MUSIC},
            )

        state = get_music_state(ctx.session)
        content = (ctx.content or "").strip()
        # RS1：过期的音乐阶段自动回 idle；由回复末尾提示语说明，不吞掉新请求。
        if (
            bool(getattr(settings, "agent_pending_unified", True))
            and state.get("stage") not in (None, "", STAGE_IDLE)
            and is_music_state_stale(state)
        ):
            from app.services import video_workflow as _vw

            ttl = _music_pending_ttl_hours()
            set_music_state(ctx.db, ctx.session, {"stage": STAGE_IDLE, "chain": None})
            _vw.set_pending_hint(
                ctx.db,
                ctx.session,
                f"（上一段音乐制作已超过 {ttl:g} 小时未继续，已过期，已自动结束；需要时重新告诉我想写什么歌即可。）",
                flush=False,
            )
            if not content or _vw.is_cancel_request(content):
                return HandlerResult(
                    "",
                    {
                        "route_action": "music_stage_expired",
                        "domain": DOMAIN_MUSIC,
                        "music_stage": STAGE_IDLE,
                    },
                )
            state = get_music_state(ctx.session)
        # MC6 串联（§7.3）：『写首歌再做成 MV』先记下意向，歌曲成功后主动发卡
        _chain = detect_mv_chain(ctx.content or '', ctx.domain_decision)
        if _chain is not None:
            set_music_chain(ctx.db, ctx.session, _chain)
            state = get_music_state(ctx.session)

        # 1) 有音乐待确认卡：本条是对该卡的答复
        from app.services import review_confirmation as rc

        pendings = rc.list_pending_all(ctx.db, ctx.session_id, domain="music")
        if pendings:
            target = pendings[-1]
            from app.services.chat.pending_resolver import pending_resolver, strip_target_reference

            parsed = rc.parse_confirmation_response(strip_target_reference(content, target))
            resolution = parsed.get("resolution") or "unclear"
            # 挂起音乐卡时『不用了，取消吧』若漏判，会落到下面『只给主题』分支
            # 直接开新歌，把用户明确取消的卡片当成新需求，这里补齐取消识别。
            # 词表与待确认裁决共用一份（rc.CANCEL_RE），避免两处漂移。
            if resolution == "unclear" and rc.CANCEL_RE.search(content) and "改" not in content:
                resolution = "cancel"
            if resolution != "unclear":
                resolved = pending_resolver.apply(
                    ctx.db,
                    ctx.session,
                    target,
                    action=resolution,
                    comment=parsed.get("revision_request"),
                    user_response=content,
                    matched_by="music_chat",
                    v2=bool(getattr(ctx, "v2", False)),
                )
                return HandlerResult(
                    resolved.reply,
                    dict(resolved.payload or {}),
                    async_spec=getattr(resolved, "async_spec", None),
                )
            if not looks_like_lyrics(content) and len(content) > 120:
                return HandlerResult(
                    "当前有一条音乐待确认事项，我没看懂这条消息是答复还是新需求。"
                    "要确认请回复『可以』『不合适』，要改请直接说改哪里，"
                    "要做新歌请先说『取消当前的』。",
                    {"route_action": "music_pending_clarify", "confirmation": rc.to_card(target)},
                )

        # 2) 用户直接给了完整歌词
        if looks_like_lyrics(content):
            hit = _sensitive_hit(content)
            if hit:
                return HandlerResult(
                    f"这段歌词包含敏感词（{hit}），请修改后再发给我。",
                    {"route_action": "music_sensitive_blocked", "domain": DOMAIN_MUSIC},
                )
            params = extract_params(content, topic=content.splitlines()[0][:40], lyrics=content)
            body = _lyrics_body(content)
            question = (
                "收到歌词，确认可以吗？\n\n" + body +
                "\n\n回复『可以』进入参数确认；要改请直接说改哪里。"
            )
            confirmation = create_music_confirmation(
                ctx.db,
                ctx.session_id,
                target_type=TARGET_LYRICS,
                confirmation_type=TYPE_LYRICS_REVIEW,
                question=question,
                args={
                    "lyrics": content,
                    "topic": params.get("title") or "",
                    "style": params.get("style") or "",
                    "mood": params.get("mood") or "",
                    "vocal_gender": params.get("vocal_gender") or "",
                    "language": params.get("language") or "",
                    "source_text": content,
                },
            )
            set_music_state(ctx.db, ctx.session, {"stage": STAGE_LYRICS_REVIEW, "round": 1})
            return HandlerResult(
                question,
                {
                    "route_action": "music_lyrics_review",
                    "music_stage": STAGE_LYRICS_REVIEW,
                    "music_lyrics": content,
                    "confirmation": rc.to_card(confirmation),
                },
            )

        # 3) 只给主题：后台写歌词
        if not content:
            return HandlerResult(
                "告诉我想写什么主题的歌，例如『写一首关于夏夜海边的民谣』。",
                {"route_action": "music_need_topic", "domain": DOMAIN_MUSIC},
            )
        # 走查问题 1：写词任务进行中不再起新任务，避免重复出卡与多卡澄清循环
        running = _lyrics_job_running(ctx.db, ctx.session_id)
        if running is not None:
            from app.services import task_orchestrator as orch
            if rc.CANCEL_RE.search(content) and "改" not in content:
                from app.services.chat.async_steps import cancel_session_jobs

                orch.cancel_task(ctx.db, running, reason="用户取消")
                # RS5：写歌词 Job 与统一 Task 一并取消
                cancel_session_jobs(ctx.db, ctx.session, kinds=("chat.music_lyrics",))
                # FX6：卡刚建好、用户就取消的窄窗口——把 pending 的歌词卡一并取消，
                # 否则后台线程挂出的卡会继续接走用户后面的「可以 / 不行」
                cancel_pending_lyrics_confirmations(ctx.db, ctx.session_id)
                set_music_state(ctx.db, ctx.session, {"stage": STAGE_IDLE})
                return HandlerResult(
                    "好的，已取消当前的写歌词任务。想写别的主题随时告诉我。",
                    {"route_action": "music_lyrics_cancelled", "domain": DOMAIN_MUSIC},
                )
            return HandlerResult(
                "歌词正在创作中，写好后我会把歌词发到这里确认。"
                "要取消请回复『取消』，想换主题请先取消再重新说。",
                {
                    "route_action": "music_lyrics_writing",
                    "domain": DOMAIN_MUSIC,
                    "task_card": orch.task_payload(ctx.db, running),
                },
            )
        brief = {
            "style": _first_keyword(content, _STYLE_KEYWORDS),
            "mood": _first_keyword(content, _MOOD_KEYWORDS),
            "vocal_gender": _first_keyword(content, _VOCAL_KEYWORDS),
            "language": _first_keyword(content, _LANG_KEYWORDS),
        }
        # FX10a：线程延后到 chat() commit 之后再起，处理器抛异常时不会留下孤儿线程
        if bool(getattr(ctx, "v2", False)):
            from app.services.chat.turn import AsyncSpec

            set_music_state(
                ctx.db, ctx.session, {"stage": STAGE_IDLE, "topic": content[:200]}
            )
            spec = AsyncSpec(
                kind="chat.music_lyrics",
                job_type="chat.music_lyrics",
                session_id=ctx.session_id,
                project_id=getattr(ctx.session, "project_id", None),
                link_task=True,
                task_def={
                    "task_type": "music_lyrics",
                    "title": f"写歌词：{content[:40]}",
                    "stage_key": "lyrics",
                    "stage_name": "创作歌词",
                    "message": "正在创作歌词",
                },
                job_params={"topic": content[:200], **brief},
                payload={
                    "route_action": "music_lyrics_writing",
                    "domain": DOMAIN_MUSIC,
                },
            )
            return HandlerResult(
                "正在为你写歌词，写好后会把歌词发到对话里确认。",
                {
                    "route_action": "music_lyrics_writing",
                    "domain": DOMAIN_MUSIC,
                },
                async_spec=spec,
            )
        task, starter = prepare_lyrics_job(
            ctx.db, ctx.session, topic=content[:200], brief=brief
        )
        from app.services import task_orchestrator as orch

        set_music_state(ctx.db, ctx.session, {"stage": STAGE_IDLE, "topic": content[:200]})
        card = orch.task_payload(ctx.db, task)
        return HandlerResult(
            "正在为你写歌词，写好后会把歌词发到对话里确认。",
            {
                "route_action": "music_lyrics_writing",
                "domain": DOMAIN_MUSIC,
                "task_card": card,
            },
            post_commit=[starter] if callable(starter) else [],
        )


def _sensitive_hit(text: str) -> str | None:
    try:
        from app.music.service import check_sensitive

        return check_sensitive(text)
    except Exception:  # noqa: BLE001
        return None


# MC9：这里不做模块级注册。处理器是否生效由 handlers.sync_media_handlers()
# 按 DLAB_AGENT_MEDIA_CHAT_ENABLED 统一决定，避免「import 即注册」绕过开关。
__all__ = [
    "MusicSongHandler",
    "advance_after_resolution",
    "create_music_confirmation",
    "extract_params",
    "get_music_state",
    "is_music_state_stale",
    "looks_like_lyrics",
    "music_state_updated_at",
    "push_confirmation_message",
    "set_music_state",
    "start_lyrics_job",
    "prepare_lyrics_job",
    "submit_music",
    "write_lyrics",
]
