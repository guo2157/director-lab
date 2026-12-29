"""视频生成工作流服务：『生成XX视频』请求的端到端会话流程。

流程设计（以『小马过河』为例）：
1. 项目存在性检查：按项目名查重，已存在则提示用户可继续对话，不重复创建
2. 项目不存在：自动创建项目，告知用户，并询问剧本来源（用户自输 / agent 搜索网页资料生成）
3. 剧本来源为 web：搜索网页资料（httpx 抓取百科/故事页），整理后生成剧本
4. 剧本生成后进入确认循环：用户认可 → 保存剧本（ScriptVersion 版本号+1）；
   不认可 → 用户提出改进建议，按建议修改剧本，再次进入确认循环

状态存储：AgentSession.workflow_state（JSON 列），阶段流转：
- idle：无工作流
- ask_script_source：项目已创建，等待用户选择剧本来源
- wait_user_script：等待用户输入剧本
- script_draft：剧本草稿已生成，等待用户确认或改进建议
- script_confirmed：剧本已保存，工作流结束

设计约束（与既有架构一致）：
- 模型只做生成与整理，流程流转由确定性代码执行
- LLM/网络错误按错误码上抛，不落半成品状态
- 剧本保存复用 tool_save_script（单版本覆盖，版本号递增）
"""
import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AgentSession, Project

# 显式导入 script_writing：script_create_system 等提示词由该模块在 import 时
# 注册到 prompt_store.DEFAULT_PROMPTS，不导入则 get_prompt 找不到提示词
import app.services.script_writing as _script_writing  # noqa: F401


# --- 工作流阶段常量 ---
STAGE_IDLE = "idle"
STAGE_ASK_STYLE = "ask_style"
STAGE_ASK_SOURCE = "ask_script_source"
STAGE_WAIT_USER_SCRIPT = "wait_user_script"
STAGE_SCRIPT_DRAFT = "script_draft"
STAGE_SCRIPT_CONFIRMED = "script_confirmed"
# 剧本被驳回但用户未给出修改要求：等待用户补充修改说明后再进入修改流程，
# 避免重复询问同一个『是否可以』问题
STAGE_WAIT_REVISION = "wait_revision"
# 剧本生成中（RS1 建常量 / RS5 启用）：该阶段不可答——只有『取消』有意义，
# 其它消息既不能被当成答复，也不能被当成新的风格选择。
STAGE_SCRIPT_GENERATING = "script_generating"

# 进行中的阶段：这些阶段下会话持有未完成的挂起项（RS1）
ACTIVE_STAGES: tuple[str, ...] = (
    STAGE_ASK_STYLE,
    STAGE_ASK_SOURCE,
    STAGE_WAIT_USER_SCRIPT,
    STAGE_SCRIPT_DRAFT,
    STAGE_WAIT_REVISION,
    STAGE_SCRIPT_GENERATING,
)
# 不可答阶段：仲裁不得把用户消息当成答复消费（R6）
UNANSWERABLE_STAGES: tuple[str, ...] = (STAGE_SCRIPT_GENERATING,)

# 状态写入时间戳与待提示语：放在 drama 分区内部，避免被 session.updated_at
# 的其它写路径（焦点切换等）刷新导致过期判断失真
_STATE_TS_KEY = "_updated_at"
_HINT_KEY = "_pending_hint"

# 网页资料搜索超时（秒）：搜索与抓取共用
_WEB_TIMEOUT = 15.0


# 会话状态格式版本（媒体对话 MC1b）：
# v2 = {v:2, focus_domain, drama:{...}, music:{...}, mv:{...}}
# 旧数据没有 v 字段，整体视为 drama 分区（读取时直接返回，写入时一次性升级）。
STATE_VERSION = 2


def _raw_state(session: AgentSession) -> dict:
    return dict(session.workflow_state or {})


def get_workflow_state(session: AgentSession) -> dict:
    """读取短剧（drama）分区的会话工作流状态（无状态时返回空 dict）。

    v2 数据只返回 drama 分区；旧数据（无 v）整体就是 drama 状态。
    短剧链路的既有调用点无需感知版本差异。
    """
    raw = _raw_state(session)
    if raw.get("v") == STATE_VERSION:
        return dict(raw.get("drama") or {})
    return raw


def get_focus_domain(session: AgentSession) -> str:
    """读取会话焦点领域（v2）；旧数据默认 drama。"""
    raw = _raw_state(session)
    if raw.get("v") == STATE_VERSION:
        return str(raw.get("focus_domain") or "drama")
    return "drama"


# v2 结构的保留键；不属于这些键的顶层字段一律视为 drama 分区的平铺副本
_RESERVED_STATE_KEYS = frozenset({"v", "focus_domain", "drama", "music", "mv", "talking", "sing"})


def set_workflow_state(
    db: Session,
    session: AgentSession,
    state: dict,
    *,
    commit: bool = True,
) -> None:
    """写入短剧（drama）分区的会话工作流状态（默认提交，commit=False 交由调用方事务）。

    - v2 数据：替换 drama 分区，保留 focus_domain 与 music/mv 分区；
    - 旧数据：整体视为 drama 分区，一次性升级为 v2；
    - 同时把 drama 内容平铺到顶层：既有代码/测试直接读 session.workflow_state["stage"]
      的写法保持可用，避免格式升级破坏既有读取路径。
    """
    new_drama = dict(state or {})
    raw = _raw_state(session)
    # RS1：写入时间戳（过期判断用），并把未消费的待提示语带进新状态。
    # 提示语只在新状态非空（真正的阶段流转）时保留：清空状态即结束流程，不带旧提示。
    prev_hint = raw.get(_HINT_KEY)
    if raw.get("v") == STATE_VERSION:
        prev_hint = (raw.get("drama") or {}).get(_HINT_KEY) or prev_hint
    new_drama[_STATE_TS_KEY] = datetime.now().isoformat(timespec="seconds")
    if state and prev_hint and _HINT_KEY not in new_drama:
        new_drama[_HINT_KEY] = prev_hint
    if raw.get("v") == STATE_VERSION:
        # 先清掉旧的一层平铺副本，再写新的，避免残留过期字段
        for key in [k for k in raw if k not in _RESERVED_STATE_KEYS]:
            raw.pop(key, None)
        raw.setdefault("focus_domain", "drama")
        raw.setdefault("music", {})
        raw.setdefault("mv", {})
        raw["drama"] = new_drama
    else:
        raw = {
            "v": STATE_VERSION,
            "focus_domain": "drama",
            "drama": new_drama,
            "music": {},
            "mv": {},
        }
    # 顶层平铺副本（兼容直接读取裸状态的既有路径）
    raw.update(new_drama)
    session.workflow_state = raw
    session.updated_at = datetime.now()
    if commit:
        db.commit()
    else:
        db.flush()


def set_focus_domain(
    db: Session,
    session: AgentSession,
    domain: str,
    *,
    commit: bool = True,
    flush: bool = True,
) -> None:
    """写入会话焦点领域（v2，媒体对话 MC1b/MC6 用）。

    commit=False 供对话链路使用：事务由 chat() 统一提交（P26），
    这里只保证内存对象已更新并 flush。flush=False 时不立即写库：
    RS2 主链路在独立 side_tx（如 tool_event 审计）之前不能持有写事务锁。
    """
    raw = _raw_state(session)
    if raw.get("v") != STATE_VERSION:
        # 旧数据升级：把现有内容整体放进 drama 分区
        raw = {
            "v": STATE_VERSION,
            "focus_domain": "drama",
            "drama": raw,
            "music": {},
            "mv": {},
        }
    raw["focus_domain"] = domain
    session.workflow_state = raw
    session.updated_at = datetime.now()
    if commit:
        db.commit()
    elif flush:
        db.flush()


# --- RS1：挂起事项的过期、待提示语、通用取消与非答复判定 ---

def _ensure_v2(session: AgentSession) -> dict:
    """把会话状态归一成 v2 结构（只在内存里改，不提交）。"""
    raw = dict(_raw_state(session))
    if raw.get("v") != STATE_VERSION:
        return {
            "v": STATE_VERSION,
            "focus_domain": "drama",
            "drama": dict(raw),
            "music": {},
            "mv": {},
        }
    raw.setdefault("focus_domain", "drama")
    raw.setdefault("music", {})
    raw.setdefault("mv", {})
    raw["drama"] = dict(raw.get("drama") or {})
    return raw


def state_updated_at(state: dict) -> datetime | None:
    """drama 分区内的写入时间戳（无则为 None，视为不过期）。"""
    value = (state or {}).get(_STATE_TS_KEY)
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def pending_ttl_hours() -> float:
    from app.core.config import get_settings

    return float(getattr(get_settings(), "agent_pending_ttl_hours", 24.0) or 24.0)


def is_stale(state: dict, *, now: datetime | None = None, ttl_hours: float | None = None) -> bool:
    """挂起中的工作流是否已超过有效期（无时间戳的历史数据一律视为未过期）。"""
    ts = state_updated_at(state)
    if ts is None:
        return False
    ttl = pending_ttl_hours() if ttl_hours is None else ttl_hours
    return ((now or datetime.now()) - ts).total_seconds() > ttl * 3600


def set_pending_hint(
    db: Session, session: AgentSession, text: str, *, flush: bool = True
) -> None:
    """登记一条「本条回复末尾要带上的提示」（如『还有一件未完成：…』）。

    不提交事务：由调用方（chat()）统一提交；默认 flush 保证同一请求内可再次读到。
    RS2：ChatTurn 链路传 flush=False，避免在 side_tx 独立事务前持有 SQLite 写锁。
    """
    raw = _ensure_v2(session)
    raw["drama"][_HINT_KEY] = text
    raw[_HINT_KEY] = text
    session.workflow_state = raw
    if flush:
        db.flush()


def pop_pending_hint(session: AgentSession) -> str | None:
    """取走并清除待提示语（回复组装时调用一次，避免重复追加）。"""
    raw = dict(_raw_state(session))
    hint = raw.pop(_HINT_KEY, None)
    if raw.get("v") == STATE_VERSION:
        drama = dict(raw.get("drama") or {})
        hint = drama.pop(_HINT_KEY, None) or hint
        raw["drama"] = drama
        session.workflow_state = raw
    elif hint:
        session.workflow_state = raw
    return hint


# 通用取消词（与 review_confirmation.CANCEL_RE 同口径，另加『退出 / 停止这个』）。
# 带对象的说法（『取消第3镜的生成』『取消导出任务』）不是通用取消。
_CANCEL_RE = re.compile(r"取消|算了|不做了|先不(?:做|弄)了|不要了|不用了|退出|停止这个")
_CANCEL_TARGET_RE = re.compile(
    r"(?:取消|停止|放弃).{0,6}(?:第\s*[0-9一二三四五六七八九十百]+\s*(?:镜|场|集|个)"
    r"|任务|生成|重做|解析|合成|导出)"
)

# 查询 / 导航类表述：在问风格、问来源阶段出现时说明用户不是在回答当前问题
_QUERY_RE = re.compile(
    r"进度|怎么样了?|到哪(?:一步|了)|查一下|查询|什么状态|为什么(?:失败|没|会)|报错|失败了?"
)
_NAV_RE = re.compile(
    r"(?:去|打开|进入|跳到|切换到|回到).{0,8}(?:分镜|资产库|剧本|合成|导出|看板|工作台|项目)"
)


def is_cancel_request(text: str) -> bool:
    """本条消息是否为「结束当前挂起流程」的通用取消。"""
    content = (text or "").strip()
    if not content or not _CANCEL_RE.search(content):
        return False
    return not _CANCEL_TARGET_RE.search(content)


def is_non_answer(text: str, stage: str) -> bool:
    """在问风格 / 问来源阶段，本条消息是否明显不是在回答该问题。

    命中查询、导航或镜头级锚点时交给后续步骤处理，避免工作流把新请求
    当成风格/来源选择而反复追问（RS1 的『出不去』修复）。
    """
    if stage not in (STAGE_ASK_STYLE, STAGE_ASK_SOURCE):
        return False
    content = (text or "").strip()
    if not content:
        return False
    return bool(_QUERY_RE.search(content) or _NAV_RE.search(content) or _SHOT_SCOPED_RE.search(content))


# 镜头级表述（分镜/镜头/第N镜/sht_ ID）：这类请求依赖项目上下文，不是新故事名。
# 例如『生成第二个分镜图视频』会把『第二个分镜图』误当故事名去新建项目，
# 表现为 agent 反复追问风格/画幅、完全丢掉当前项目上下文。
_SHOT_SCOPED_RE = re.compile(
    r"(?:第\s*[0-9一二三四五六七八九十]+\s*(?:个)?\s*(?:分镜|镜|镜头)"
    r"|(?:本|该|这|上|下)\s*(?:镜|镜头|分镜)"
    r"|(?:分镜图|分镜视频|镜头视频|镜头图)"
    r"|sht_)"
)


def extract_story_name(text: str) -> str | None:
    """从『生成一个小马过河的视频/剧本』类消息中提取故事名（如『小马过河』）。"""
    if _SHOT_SCOPED_RE.search(text or ""):
        return None
    m = re.search(
        r"(?:生成|制作|做|拍|写)(?:一部|一个|个)?(.{2,20}?)(?:的视频|视频|的短片|短片|的动画|动画|的影片|影片|的剧本|剧本)",
        text,
    )
    if m:
        name = m.group(1).strip()
        # 去掉『关于』『有关于』等前缀词
        name = re.sub(r"^(关于|有关于|有关)", "", name).strip()
        # 剥离『第一集/第2期/第一季』这类分集编号：它们是集数表达而非故事名。
        # 否则『生成第一集剧本』会把项目命名成『第一集』，后续剧本也围绕错误主题生成。
        # 镜/场 同理：『生成第1镜的视频』是镜头级生成请求，不是新故事，
        # 剥离后故事名为空，交回主流程走镜头生成审批，而不是新建项目。
        name = re.sub(
            r"第\s*[0-9一二三四五六七八九十百]+\s*(集|期|季|话|章|回|节|镜|场)$", "", name
        ).strip(" ，,、")
        if 2 <= len(name) <= 20:
            return name
    return None


def is_bare_script_request(text: str) -> bool:
    """识别无故事名的『生成剧本』类请求（如『帮我生成剧本』『写个剧本』）。

    这类请求没有故事名，无法直接进入工作流；由调用方友好询问想创作什么故事，
    避免落入流程操作路由报『未注册的流程操作』。
    """
    return bool(re.search(r"(生成|写|创作|编)(一个|一部|个)?剧本", text))


def find_project_by_name(db: Session, name: str) -> Project | None:
    """按项目名查找未删除的已有项目（精确匹配优先）。"""
    stmt = select(Project).where(Project.deleted_at.is_(None), Project.name == name)
    p = db.scalars(stmt).first()
    if p:
        return p
    # 次选：『XX项目』命名变体
    stmt = select(Project).where(
        Project.deleted_at.is_(None), Project.name.in_([f"{name}项目", f"{name}"])
    )
    return db.scalars(stmt).first()


def detect_orientation(text: str) -> str | None:
    """识别用户对画幅的选择：9:16（竖屏）/ 16:9（横屏）。

    显式比例声明优先于『手机/竖屏』等弱线索：剧本正文里『手机』常作为道具出现，
    不能因为剧情提到手机，就把已声明 16:9 的横屏剧本误判成竖屏。
    """
    if re.search(r"9\s*[:：]\s*16", text):
        return "9:16"
    if re.search(r"16\s*[:：]\s*9", text):
        return "16:9"
    if re.search(r"竖屏|竖版|竖着", text):
        return "9:16"
    if re.search(r"横屏|横版|横着|电影", text):
        return "16:9"
    if re.search(r"手机", text):
        return "9:16"
    return None


def detect_style(text: str) -> str | None:
    """识别用户对剧本风格的描述（自由文本，未提及返回 None）。"""
    # 剧本正文里的显式声明优先：『风格：阳光清新、松弛氛围感』→ 阳光清新。
    # 关键词表会把正文中的『治愈』等词误判成风格，必须先看显式风格行。
    m = re.search(r"风格\s*[:：]\s*([^\n｜|]{2,20})", text)
    if m:
        value = re.split(r"[，,、。；;]", m.group(1))[0].strip()
        if value:
            return value
    # 常见风格关键词映射（命中即取，供剧本生成与项目描述使用）
    style_map = [
        (r"童话|寓言|亲子|儿童", "童话寓言"),
        (r"动画|卡通|二次元", "动画"),
        (r"真人|实拍|写实", "真人实拍"),
        (r"喜剧|搞笑|幽默|轻松", "喜剧"),
        (r"教育|科普|益智", "教育科普"),
        (r"冒险|热血|动作", "冒险"),
        (r"温情|治愈|暖心", "温情治愈"),
        (r"古风|国风|水墨", "古风国风"),
    ]
    for pattern, label in style_map:
        if re.search(pattern, text):
            return label
    # 未命中关键词：取『风格是XX / XX风格』中的自由描述
    m = re.search(r"(?:风格(?:是|为)?|想要|希望)(.{2,12}?)(?:风格|的剧本|$)", text)
    if m:
        return m.group(1).strip("，。的 ")
    return None


def detect_style_and_orientation(text: str) -> tuple[str | None, str | None]:
    """识别风格与画幅选择，返回 (style, orientation)。"""
    return detect_style(text), detect_orientation(text)


def detect_script_source_choice(text: str) -> str | None:
    """识别用户对剧本来源的选择：user（自己输入）/ web（agent 搜索网页生成）。
    支持三种回复形式（与提示语『请回复 1 或 2』对齐）：
    - 纯数字/序号：『1』『2』『选2』『第2个』
    - 选项关键词：『自己输入』『搜索』等
    - 完整句子：『我选择网络搜索』等
    """
    stripped = text.strip()
    # 纯数字/序号优先（提示语明确让用户回复 1 或 2，必须能识别）
    num_match = re.fullmatch(r"[选第]?\s*([12])\s*[个条]?\s*[.。,，!！]?\s*", stripped)
    if num_match:
        return "user" if num_match.group(1) == "1" else "web"
    if re.search(r"自己|我来|我输|我自己|自己写|自己输入|我来写|我来提供", text):
        return "user"
    if re.search(r"搜索|网页|网上|资料|你来|你搜|帮我找|自动生成|你来写|你生成|联网", text):
        return "web"
    return None


_SCRIPT_SCENE_RE = re.compile(
    r"第\s*[0-9一二三四五六七八九十百]+\s*[场幕]|场景\s*[:：]|内景|外景|"
    r"INT\.?\s|EXT\.?\s|旁白\s*[:：]|画外音|字幕\s*[:：]"
)
# 「角色：台词」结构（允许中英文冒号），用于识别对白体剧本
_SCRIPT_DIALOGUE_RE = re.compile(r"^\s*[\u4e00-\u9fa5A-Za-z0-9_]{1,12}\s*[：:]\s*\S", re.M)


def looks_like_script(text: str) -> bool:
    """判断用户消息是否已经是剧本正文，而不是「1/2」这类选项回复或提问。

    ASK_SOURCE 阶段用户直接把剧本贴进来时，不能再重复询问来源；
    这里用场次标题、对白结构、长文本三条线索识别，避免只认数字选项。
    """
    stripped = text.strip()
    # 结构线索优先：短剧本（一两句对白）也应识别，不能只看长度
    if _SCRIPT_SCENE_RE.search(stripped):
        return True
    if len(_SCRIPT_DIALOGUE_RE.findall(stripped)) >= 2:
        return True
    # 无结构线索时只有明显长文本才按剧本处理，避免把长提问误吞成剧本
    return len(stripped) >= 200


_HEADING_LINE_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+(\S.*)$")


def strip_script_lead_in(text: str) -> str:
    """去掉剧本正文前的口头引导语（如『生成视频：对应剧本是：』）。

    用户常写成『生成视频：对应剧本是：# 标题…』，引导语既不是故事名也不是正文。
    优先从首个 Markdown 标题行截取；没有标题时按『剧本是：/如下：』切口。
    """
    stripped = text.strip()
    m = _HEADING_LINE_RE.search(stripped)
    if m and m.start() <= 40:
        return stripped[m.start():].strip()
    m = re.search(r"剧本(?:是|如下|内容为)?\s*[:：]\s*", stripped)
    if m and m.start() <= 40:
        return stripped[m.end():].strip()
    return stripped


def extract_script_title(text: str) -> str | None:
    """从剧本正文的标题行提取项目名（『# 30s海滩情侣短视频剧本｜9:16竖屏』→『30s海滩情侣』）。"""
    m = _HEADING_LINE_RE.search(text or "")
    if m is None:
        return None
    title = re.split(r"[｜|]", m.group(1))[0].strip()
    title = re.sub(r"(?:短视频|短剧|微短剧)?剧本$", "", title).strip(" 《》\"'")
    return title or None


def strip_source_choice_prefix(text: str) -> str:
    """去掉用户在同一句里先写下的来源选择（如「1.」「选1」「第1个」）。

    只有数字后跟标点或空白才剥离，避免把「1980 年…」这类正文开头的数字误删。
    """
    return re.sub(
        r"^\s*(?:选\s*|第\s*)?[1１]\s*(?:[个条]\s*)?(?:[.、,，:：)）]\s*|\s+)",
        "",
        text,
        count=1,
    )


def detect_script_confirmation(text: str) -> str | None:
    """识别用户对剧本草稿的确认：ok（可以，保存）/ revise（提出改进建议）。

    判定顺序：否定与修改诉求优先，再做肯定确认。
    『不可以』『不行』这类否定词内含『可以』『行』，若先判肯定会被误判为保存，
    若都没命中则会落到调用方的兜底追问，导致用户的驳回被无视。
    """
    stripped = text.strip()
    # 1. 否定或明确修改诉求（优先于肯定确认）
    if re.search(
        r"不可以|不行|不合适|不通过|不同意|不满意|不好|不对|不准确|有误|错误|"
        r"改一下|修改|调整|再改|重新写|重写|重来|重新生成|建议|太长|太短|"
        r"换个|换一|增加|删掉|去掉|补充",
        text,
    ):
        return "revise"
    # 2. 肯定确认：句首为肯定词（『不可以』等否定已被上一步拦下）
    if re.search(
        r"^(可以|可以了|行|好的|没问题|确认|确认保存|同意|通过|保存|ok|OK|Ok|保存吧|就这样|就这个)",
        stripped,
    ):
        return "ok"
    return None


def search_web_materials(story_name: str, deadline: float | None = None) -> tuple[str, list[str]]:
    """搜索故事网页资料，返回（整理后的资料文本, 引用 URL 列表）。

    抓取策略：百科类页面优先（内容结构化、正文密度高）；失败不阻断，
    返回空资料由调用方决定降级（提示用户改为自己提供素材）。
    deadline：RS0 预算下沉——monotonic 绝对时间点，每次抓取的超时取
    min(单次上限, 剩余预算)，避免多源抓取累计突破请求预算。
    """
    import time as _time

    import httpx

    def _req_timeout() -> float:
        if deadline is None:
            return _WEB_TIMEOUT
        return max(1.0, min(_WEB_TIMEOUT, deadline - _time.monotonic()))

    urls: list[str] = []
    snippets: list[str] = []
    # 候选资料源：中文百科/故事站（按优先级尝试，取前 2 个成功结果）
    candidates = [
        f"https://baike.baidu.com/item/{story_name}",
        f"https://zh.wikipedia.org/wiki/{story_name}",
    ]
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
        )
    }
    with httpx.Client(timeout=_req_timeout(), headers=headers, follow_redirects=True) as client:
        for url in candidates:
            if len(snippets) >= 2:
                break
            try:
                resp = client.get(url)
                if resp.status_code != 200:
                    continue
                # 粗提取正文：去标签、压缩空白，截取有效片段
                body = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", resp.text)
                body = re.sub(r"<[^>]+>", " ", body)
                body = re.sub(r"\s+", " ", body).strip()
                if len(body) < 200:
                    continue
                snippets.append(body[:4000])
                urls.append(url)
            except httpx.HTTPError:
                continue
    # 降级：百科被反爬拦截（403）或无词条时，改用搜索引擎结果页抓取资料摘要
    # （bing/so.com 结果页含标题与摘要文本，可作剧本生成素材）
    if not snippets:
        search_urls = [
            f"https://www.bing.com/search?q={story_name}",
            f"https://www.so.com/s?q={story_name}",
        ]
        with httpx.Client(timeout=_req_timeout(), headers=headers, follow_redirects=True) as client:
            for surl in search_urls:
                if len(snippets) >= 2:
                    break
                try:
                    resp = client.get(surl)
                    if resp.status_code != 200:
                        continue
                    body = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", resp.text)
                    body = re.sub(r"<[^>]+>", " ", body)
                    body = re.sub(r"\s+", " ", body).strip()
                    # 跳过搜索页导航噪音：优先按结果区标记截取，其次从故事名出现处截取
                    cut_pos = -1
                    for marker in ("为您推荐", "条相关结果", "个结果"):
                        m_pos = body.find(marker)
                        if 0 < m_pos < len(body) // 2:
                            cut_pos = m_pos + len(marker)
                            break
                    if cut_pos < 0:
                        pos = body.find(story_name, 10)
                        cut_pos = pos if pos > 0 else 0
                    body = body[cut_pos:]
                    if len(body) < 500:
                        continue
                    snippets.append(body[:4000])
                    urls.append(surl)
                except httpx.HTTPError:
                    continue
    if not snippets:
        return "", []
    return "\n\n---\n\n".join(snippets), urls


def generate_script_from_materials(
    story_name: str,
    materials: str,
    style: str | None = None,
    orientation: str | None = None,
    timeout: float | None = None,
) -> str:
    """基于网页资料调用 LLM 生成短剧剧本（复用剧本创作提示词体系）。

    style/orientation：用户在风格询问阶段选择的剧本风格与画幅，带入生成约束。
    timeout：RS0 预算下沉——由调用方传入「本请求剩余预算」，避免处理器内
    裸用 LLMClient() 的默认 600s 把 /chat 拖过前端 180s 超时。
    """
    from app.integrations.llm import LLMClient
    from app.services.prompt_store import get_prompt

    system = get_prompt("script_create_system")
    orient_desc = "9:16 竖屏（手机短视频）" if orientation == "9:16" else (
        "16:9 横屏（横版播放）" if orientation == "16:9" else "9:16 竖屏"
    )
    style_desc = f"剧本风格为{style}，" if style else ""
    user = (
        f"请根据以下关于『{story_name}』的网页资料，创作一部适合短视频呈现的短剧剧本。\n"
        f"要求：{style_desc}面向{orient_desc}呈现，忠于原故事主线与人物，"
        "补全场次、动作与对白，单集体量精简。\n\n网页资料：\n" + materials
    )
    client = LLMClient(timeout=timeout) if timeout is not None else LLMClient()
    return client.chat(system, user, json_mode=False).strip()


def revise_script(
    story_name: str,
    draft: str,
    advice: str,
    style: str | None = None,
    orientation: str | None = None,
    timeout: float | None = None,
) -> str:
    """按用户改进建议修改剧本草稿（保留主线，仅按建议调整，维持风格与画幅约束）。"""
    from app.integrations.llm import LLMClient

    system = (
        "你是专业短剧编剧。用户会提供一份剧本草稿和改进建议，"
        "请在保留故事主线与人物的前提下，严格按照建议修改剧本。"
        "只输出修改后的完整剧本正文，不输出修改说明。"
    )
    constraint = ""
    if style:
        constraint += f"剧本风格保持{style}；"
    if orientation:
        constraint += f"画幅保持{orientation}（竖屏 9:16 / 横屏 16:9）；"
    user = (
        f"故事：{story_name}\n\n剧本草稿：\n{draft}\n\n改进建议：\n{advice}\n\n"
        f"{constraint}请按建议修改后输出完整剧本。"
    )
    client = LLMClient(timeout=timeout) if timeout is not None else LLMClient()
    return client.chat(system, user, json_mode=False).strip()
