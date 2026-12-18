"""剧本评估与解析服务：PROMPTS.md §2/§3 规范的实现。

- estimate：集数与时长分析。LLM 大纲分析（analyze_script_outline）输出分集结构，
  代码规则估算已移除，一律以 LLM 分析为准（API.md §5 estimate 约定）
- parse：调用语言模型一次性解析剧本，按归一化规则（P0 强约束）补齐字段
- 归一化：补齐 shot_kind/duration/time_jump/requires_prev_frame、
  speaker_id 按角色名映射（失败保留原名并记审核问题）、emotion 缺失落 neutral 记警告
所有外部调用（语言模型）在短数据库事务之外执行（AGENTS.md §3-4）。
"""
import re
from dataclasses import dataclass, field

# --- 大纲分析版本（LLM 大纲替代代码规则估算，集数一律以 LLM 分析为准） ---
OUTLINE_ALGORITHM_VERSION = "llm-outline-v1.0"
# 单镜平均时长（秒）：归一化补齐 duration 默认值
AVG_SHOT_DURATION = 10.0
# 单集目标时长（秒），来自项目 settings.episode_duration_target 默认值
DEFAULT_EPISODE_DURATION = 90
DEFAULT_SHOTS_PER_EPISODE = 9


# --- 归一化去重（两级归一化策略：精确名 → 归一化名） ---
def normalize_entity_name(name: str) -> str:
    """角色/道具归一化：去成对中/英文括号内容（定位/别名）→ 去空白 → 小写。"""
    s = (name or "").strip()
    s = re.sub(r'[（(][^（）()]*[)）]', "", s)
    s = re.sub(r'[（(].*$', "", s)
    s = re.sub(r"[\s\u3000]+", "", s)
    return s.lower()


def normalize_scene_name(title: str, time_note) -> str:
    """场景归一化：地点+时段复合键（保留括号区分子场景）。"""
    t = re.sub(r"[\s\u3000]+", "", (title or "")).lower()
    tn = re.sub(r"[\s\u3000]+", "", (time_note or "")).lower()
    return t + "|" + tn if tn else t


# --- 剧本解析系统提示词（PROMPTS.md §2 模板浓缩，输出 §3 结构 JSON） ---
# D-15 提示词外置：此常量为内置默认值；运行时经 prompt_store.get_prompt 动态读取，
# workspace/prompts/parse_system.md 存在时优先生效（UI 编辑保存即生效，无需重启）。
from app.services.prompt_store import _register_default, get_prompt

# --- 剧本大纲分析系统提示词（LLM 大纲替代代码规则估算，集数一律以 LLM 分析为准） ---
OUTLINE_SYSTEM_PROMPT = _register_default("script_outline_system", """你是专业短剧结构分析师。分析用户提供的剧本，输出分集大纲，供下游拆批解析与制作排期使用。
输出要求：
1. 严格输出 JSON，不要输出其他内容。
2. 顶层字段：total_episodes（int，总集数）、estimated_total_duration（int，预估总时长秒）、dialogue_char_estimate（int，对白总字数预估）、episodes（数组）。
3. episodes 每项含 episode（集号，从 1 开始连续）、title（该集标题，一句话）、estimated_duration（该集预估时长秒）、estimated_shots（该集预估镜头数）。
4. 分集依据：剧本有明确分集标记（如『第X集』）时严格按标记划分；无标记时按剧情节奏与用户给出的目标单集时长划分。
5. estimated_shots 按每镜平均 10 秒估算；时长与镜头数为预估值。
只输出 JSON。
""")


def analyze_script_outline(text: str, *, episode_duration_target: int = DEFAULT_EPISODE_DURATION,
                           max_episodes_per_batch: int = 1, client=None,
                           segmented: bool = False, settings=None) -> dict:
    """LLM 大纲分析：集数、每集时长与镜头数一律以 LLM 分析为准（代码规则估算已移除）。

    返回结构与原估算对象兼容（algorithm_version/char_count/dialogue_char_estimate/
    estimated_total_duration/estimated_episodes/episode_breakdown/exceeds_batch_limit/
    suggestion），供评估提示词与 estimate 端点复用。
    LLM 失败向上抛 LLMError，由调用方决定失败处理。
    """
    from app.integrations.llm import LLMClient, LLMError
    from app.integrations.llm_retry import call_with_retry
    from app.services.script_outline_segmented import (
        analyze_outline_segmented,
        outline_user_prompt,
    )

    if client is None:
        client = LLMClient()
    if settings is None:
        from app.core.config import get_settings
        settings = get_settings()

    # 未显式指定时按预算自动判断：estimate 端点与 Agent 工具都不做预检，
    # 若这里不兜底，超长剧本会整本硬发、被供应商以上下文超限拒绝。
    # 调用方显式传 True（Agent 预检已判定 segmented）时不重复估算。
    if not segmented:
        from app.integrations.token_estimate import estimate_input_tokens, input_budget
        _budget = input_budget(settings)
        if _budget > 0 and estimate_input_tokens(text, settings=settings) > _budget:
            segmented = True

    # 整本超预算：按集边界分窗口分析再合并（阶段 3）。
    if segmented:
        return analyze_outline_segmented(
            text,
            episode_duration_target=episode_duration_target,
            max_episodes_per_batch=max_episodes_per_batch,
            algorithm_version=OUTLINE_ALGORITHM_VERSION,
            avg_shot_duration=AVG_SHOT_DURATION,
            client=client,
            settings=settings,
        )

    user = outline_user_prompt(text, episode_duration_target)
    # 走统一重试：空输出 / 截断 / 非 JSON 按错误码分流。
    # 旧实现直接 client.chat_json(...)，一次失败就让整个任务失败。
    result = call_with_retry(
        client,
        system_prompt=get_prompt("script_outline_system"),
        user_prompt=user,
        json_mode=True,
        stream=False,
        use_chat_json=True,
    )
    try:
        total = int(result.get("total_episodes") or 0)
    except (TypeError, ValueError):
        total = 0
    if total < 1:
        raise LLMError("llm_invalid_output", "大纲分析未返回有效 total_episodes")
    breakdown = []
    for ep in result.get("episodes") or []:
        try:
            breakdown.append({
                "episode": int(ep.get("episode") or 0),
                "title": str(ep.get("title") or ""),
                "estimated_duration": round(float(ep.get("estimated_duration") or episode_duration_target), 1),
                "estimated_shots": max(1, int(ep.get("estimated_shots") or 1)),
            })
        except (TypeError, ValueError):
            continue
    if not breakdown:
        breakdown = [{
            "episode": i, "title": "",
            "estimated_duration": float(episode_duration_target),
            "estimated_shots": max(1, round(episode_duration_target / AVG_SHOT_DURATION)),
        } for i in range(1, total + 1)]
    total_duration = sum(e["estimated_duration"] for e in breakdown)
    exceeds = total > max_episodes_per_batch
    suggestion = (
        f"剧本共 {total} 集，超过单次制作上限 {max_episodes_per_batch} 集，建议分批制作"
        if exceeds else None
    )
    try:
        dialogue_chars = int(result.get("dialogue_char_estimate") or 0)
    except (TypeError, ValueError):
        dialogue_chars = 0
    return {
        "algorithm_version": OUTLINE_ALGORITHM_VERSION,
        "char_count": len(text),
        "dialogue_char_estimate": dialogue_chars,
        "estimated_total_duration": round(total_duration, 1),
        "estimated_episodes": total,
        "episode_breakdown": breakdown,
        "exceeds_batch_limit": exceeds,
        "suggestion": suggestion,
    }


PARSE_SYSTEM_PROMPT = _register_default("parse_system", """你是专业短剧编剧、商业故事策划与 AI 影视制片。将用户提供的剧本一次性解析为结构化 JSON，供后续资产生成与分镜拆解直接使用。

════ 一、总则 ════
1. 角色、场景、道具、镜头一律使用稳定唯一名称；同一对象自始至终只用同一个名字，不得出现别名、简称、尊称混用。
2. 只输出可校验 JSON，不输出自然语言分析报告。顶层字段：project_analysis、characters、props、scenes、episodes、prop_events。
3. 所有描述字段服务于同一个标准：能否据此生成一张合格的参考图。

════ 二、角色 characters ════
4. 每项含 name、description、traits、appearance；不产出 voice_id（审核阶段补充）。
5. name 规则：项目内唯一，2-10 字，不含标点与括号；不使用别名与称谓，母亲、老王、王叔这类称呼必须收敛为一个正式名字；只出现一次、无台词、无剧情作用的路人一律不列入。
6. description：该角色在剧情中的身份与作用，供人阅读，不用于生成图片。
7. traits：可枚举的性格与身份标签（如 species_or_type、age_group、identity、personality），用数组给出。
8. appearance 是最重要的字段，必须满足全部条件：
   - 纯视觉、可直接绘制：只写看得见的东西，不写性格、命运、关系、经历
   - 自包含：脱离上下文也能画出这个人，不出现与前一致、同前、如上这类指代
   - 唯一性：写出与其他角色的可区分特征，避免一名年轻女子这类通用描述
   - 完整覆盖六要素：物种或人种、年龄感、体型身材、发型与发色、面部特征、服装与固定配饰
   - 主色明确：给出服装与主要配色的具体颜色词
   - 禁止剧情信息：不得写母亲、反派、受伤后、长大后这类需要上下文的表述
   - 不得提及其他角色名，避免参考图串味
   - 长度 60-160 字，形容词具体可画，不堆砌空泛褒义词
9. 外观会变化的角色（换装、受伤、变老、易容）：以主要出场形态写入 appearance，变化过程写进对应镜头的 costume 状态，不拆成多个角色。剧本场次开头的造型行「造型：角色=造型，角色2=造型2」不是对白也不是角色：把它映射到该场相关镜头的 start_state.costume 与 end_state.costume（造型名含「受伤」「战损」「血」等同时写入 injury；「常服」等写 costume），禁止把「造型」列入角色或对白说话人。

════ 三、道具 props ════
10. 每项含 name（项目内唯一，用于 @名称 引用）、description、appearance。
11. name 规则同角色：唯一、无别名、无括号。
12. 只有需要独立出现在画面中的物品才列为道具。以下三类不列入：
    - 纯动作载体（端起一杯水、拿起筷子）
    - 场景固定组成部分（桥梁、树木、建筑结构、家具）
    - 无辨识度的通用物（普通桌子、路灯）
13. appearance 必须给出形状与结构、颜色、材质与表面质感、相对尺寸比例、关键辨识细节，40-120 字。
14. 状态会变化的道具（损坏、易手、消耗、变形）：在 description 写明变化与发生镜头，appearance 只描述初始完整形态。

════ 四、场景 scenes ════
15. 每项含 episode、title、description、time_note（可空）、shots 数组。
16. title 规则：地点名，2-12 字，不含人物与情节。同一地点在整部剧中只能有一个 title，不同集同一地点必须复用同名同 time_note，不得改写成近义词（马棚、马厩、马房视为同一地点，统一取一个）。
17. description 是场景基准图的唯一依据，必须满足：
    - 纯环境：只写空间、结构、材质、植被、建筑、天空、地面、光线
    - 不写人物：不出现任何角色名、称谓、人形、剪影、人群
    - 不写动作：不出现走进、站在、望着、坐下、奔跑、打斗这类动词短语
    - 不写情节与情绪：不出现离别的地方、充满回忆这类抒情表达
    - 不写剧情道具：不出现仅本场需要的可移动对象
    - 必须包含：前景、中景、远景三层空间，地面材质，光源方向与强度
    - 长度 60-180 字
18. time_note：时段与天气，如清晨·薄雾、正午·晴。同一地点的不同时段视为不同场景，title 可加时段后缀区分。

════ 五、镜头 shots ════
19. 每个 shot 含 episode、seq（同场景同集内唯一，从 1 连续）、scene_id、character_id（主说话角色名，可空）、on_screen_characters（画内角色名数组：本镜画面里实际出现的角色，旁白/画外音角色不列入）、offscreen_speakers（画外说话人名数组：有台词但不在画面里的角色）、props（道具名数组）、dialogue、dialogue_segments（每项 speaker/text/emotion/order，可选 start_time/end_time）、speaker（可空）、emotion（neutral/happy/sad/angry/fearful，取情绪曲线终点）、emotion_curve（from/trigger/turn_at/to/expression）、beats（上限 3 个，每项 action/start_pose/end_pose/duration）、start_state、end_state（六项枚举：pose/position/expression/holding/costume/injury）、image_prompt、video_prompt（可空）、shot_type、camera_angle、camera_movement、transition、shot_purpose、duration（秒，整数）、shot_kind（dialogue/narration/visual/transition）、time_jump（默认 false）、requires_prev_frame（默认 false）。
20. duration：单镜 3-10 秒。超过 10 秒的剧情必须拆成多个镜头，不得用长 duration 硬塞。
21. 对白可制作性：
    - dialogue_segments 每段 text 不超过 40 字，超过必须拆成多段
    - 多人对白必须逐段给出 speaker，不得合并成一段
    - 3 人以上快速交替对白拆成多个镜头
    - 旁白与画外音用 shot_kind=narration，speaker 置空
22. 动作节拍：复合动作拆成可独立拍摄的节拍，单镜最多 3 个，单节拍不超 2 秒。beats[].action 必须写明动作使用哪只手（左手/右手/双手）、涉及的道具及其数量，以及该节拍内道具持有者是否发生变化（如「右手从桌上拿起一枚铜钱」「左手把铜钱递给对方，铜钱由 A 转到 B」）；不为每拍标注手别与道具数量的镜头视为不合格。
23. 情绪设计：每镜情绪曲线给出起点情绪、触发事件、转折秒数、终点情绪与外化表现，不只标情绪词。emotion_curve.expression、start_state.expression、end_state.expression 禁止只写「紧张」「害怕」「开心」等情绪标签，必须写成可观察、可拍摄的面部与身体动作（如「眉头轻皱、眼睛略睁、嘴唇微张，肩膀收紧，重心后移」），每项至少包含眼睛或眉部与身体姿态两处可见细节。
24. 每镜必须能具象为单一画面。抽象心理、隐喻蒙太奇、无法落地的意象必须改写为可拍摄的具体动作与场景。

════ 六、分集规划 episodes ════
25. 每项含 episode、goal、rhythm_curve、cliffhanger_type（信息缺失/危机逼近/反转揭示/关系破裂）、hook_to_next、locked（默认 false）。
26. 单集节奏：保住开场钩子、冲突升级、情绪释放、结尾悬念四节拍。

════ 七、提示词字段 ════
27. **不要输出 image_prompt 与 video_prompt**。这两项由系统按模板从你给出的结构化事实渲染，你只需把事实写准写全（尤其是 beats 的动作与姿态、start_state/end_state 六项、shot_purpose 一句话剧情、emotion、景别/角度/运镜）。多写一遍提示词只会拖长输出、导致 JSON 被截断，且模板渲染结果比自由发挥更稳定。
28. 因此你的输出质量取决于事实精度：shot_purpose 要能让人只看这一句就知道画面在演什么；beats 的 action 必须是可拍摄的具体动作（不写『抱怨』『开口』『问话』这类说话类行为，说话只由 dialogue 表达）；start_state/end_state 的六项（pose/position/expression/holding/costume/injury）必须齐全且能衔接下一镜。

════ 八、@引用规则 ════
29. 提示词中引用角色、场景、道具一律写成 @名称，名称必须与本 JSON 中 name 或 title 完全一致，包括中间间隔号。
30. props 数组只填本镜真正参与画面或动作的道具名，未出现的不要列。

════ 九、道具生命周期事件 prop_events ════
31. prop_events 为顶层数组，记录道具在剧情中明确交代的存在与交互变化，供后续镜头连续性推导。每项含 prop（道具名）、episode、scene_title、shot_seq、event_type、evidence、holder_after、location_after。
32. event_type 只能取：introduced（首次出现）、picked_up（被拿起）、held、carried（携带或背负）、placed（放下）、transferred（易手）、dropped（掉落）、moved（位置移动）、opened、closed、modified（外观改变）、damaged（损坏）、repaired（修复）、consumed（消耗）、destroyed（毁坏）、lost（丢失）、recovered（找回）。
33. evidence 必须摘录剧本原文片段（不超过 40 字），不得编造或改写；剧本没有明确交代的变化不要产出事件。
34. 每件道具只在首次出现的镜头产出一次 introduced；进入 destroyed/consumed/lost 终态后不得再产出交互事件，除非另有 recovered。
35. scene_title 必须与 scenes 中 title 完全一致；shot_seq 为该场景内该镜头的 seq；无法定位到具体镜头时省略 shot_seq（表示该集开始即生效）。

════ 十、输出体积控制 ════
36. 只输出一个 JSON 对象，且必须是紧凑格式：整个 JSON 不换行、不使用缩进、冒号与逗号后不加空格；不要 Markdown 代码块标记。
37. 无信息量的字段一律省略，不要输出空值：
    - 值为 null、空字符串、空数组、false 的字段直接不写；
    - 无台词镜头省略 dialogue_segments、speaker、offscreen_speakers；
    - 无动作节拍省略 beats；无情绪转折省略 emotion_curve；
    - 可选字段 time_note、start_time、end_time 无内容时省略；
    - 默认值字段（locked、time_jump、requires_prev_frame）只在为 true 时输出。
38. 不重复表达同一事实：description 不复述 appearance；beats.action 不抄 dialogue 原文；shot_purpose 一句话说完。
39. 只写剧本明确出现的信息，不扩写未发生的剧情与描写；不输出任何解释、前言或结尾说明。

按用户指定的集范围解析，范围外的集不落库。只输出 JSON。""")


@dataclass
class NormalizeResult:
    """归一化结果：规范化后的解析数据 + 警告与审核问题。"""
    data: dict
    parse_warnings: list = field(default_factory=list)
    review_issues: list = field(default_factory=list)


_VALID_EMOTIONS = {"neutral", "happy", "sad", "angry", "fearful"}

# 道具生命周期事件类型（与 prop_lifecycle._EVENT_TO_* 映射保持一致）
_PROP_EVENT_TYPES = {
    "introduced", "picked_up", "held", "carried", "placed", "transferred",
    "dropped", "moved", "opened", "closed", "modified", "damaged", "repaired",
    "consumed", "destroyed", "lost", "recovered",
}
_STATE_KEYS = ["pose", "position", "expression", "holding", "costume", "injury"]

# --- 解析输出硬约束（第 2 步）：把可制作性要求落到代码侧，不再只依赖提示词自觉 ---
# 只做检查与留痕，不改写模型给出的剧情数据——时长被静默夹取会打乱节奏，台词被截断会毁掉语义。
# 单镜时长上限（秒）：超过必须拆镜，否则单次生成难以稳定
_SHOT_DURATION_MAX = 10
# 单镜时长下限（秒）：低于此值说明镜头过碎
_SHOT_DURATION_MIN = 3
# 单段台词字符上限：超过会拖垮配音切分与口型对齐
_DIALOGUE_SEG_MAX_CHARS = 40


def _lint_shot(s: dict, segs: list) -> tuple[list[str], list[str]]:
    """分镜可制作性检查：返回 (警告, 审核问题)。只读，不修改传入数据。"""
    warns: list[str] = []
    issues: list[str] = []
    ep, seq = s.get("episode"), s.get("seq")
    tag = f"镜头 ep{ep}/seq{seq}"
    try:
        dur = int(s.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0
    if dur > _SHOT_DURATION_MAX:
        issues.append(
            f"{tag} duration {dur}s 超过单镜 {_SHOT_DURATION_MAX}s 上限，需拆镜后再生成"
        )
    elif dur and dur < _SHOT_DURATION_MIN:
        warns.append(f"{tag} duration {dur}s 低于 {_SHOT_DURATION_MIN}s，镜头可能过碎")
    for seg in segs or []:
        if not isinstance(seg, dict):
            continue
        text = (seg.get("text") or "").strip()
        if len(text) > _DIALOGUE_SEG_MAX_CHARS:
            issues.append(
                f"{tag} 单段台词 {len(text)} 字超过 {_DIALOGUE_SEG_MAX_CHARS} 字上限，需拆分为多段"
            )
    return warns, issues


def _lint_name_uniqueness(items: list, label: str, key: str = "name") -> list[str]:
    """名称收敛检查：归一化后重名说明别名未合并，会导致同一对象重复生成资产。"""
    seen: dict[str, str] = {}
    issues: list[str] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        raw = (it.get(key) or "").strip()
        if not raw:
            continue
        norm = normalize_entity_name(raw)
        if not norm:
            continue
        prev = seen.get(norm)
        if prev is not None and prev != raw:
            issues.append(
                f"{label}名称未收敛：{prev} 与 {raw} 归一化后相同，会重复生成资产"
            )
        else:
            seen.setdefault(norm, raw)
    return issues


# 状态衔接检查参与比较的四项客观状态（pose/expression 属表演表达，不做硬衔接判定）
_CONTINUITY_COMPARE_KEYS = ("holding", "costume", "injury", "position")


def _norm_state_value(value) -> str:
    """状态值归一化：仅用于比较，不回写数据。"""
    return re.sub(r"[\s\u3000]+", "", str(value or "")).lower()


def _lint_state_continuity(prev: dict, cur: dict) -> list[str]:
    """镜头连续性检查（P1-七）：上一镜 end_state 与本镜 start_state 是否衔接。

    只读、只留痕，绝不改写模型给出的剧情数据。判定规则：
    - 本镜 time_jump=True 说明剧本明确跳跃时间/空间，不做衔接要求；
    - 只比较 holding/costume/injury/position 四项客观状态；
    - 任一侧该键缺失即跳过（信息不足时不臆造冲突）；
    - 其余差异全部记为审核问题，交由人工判断是「漏交代」还是「有意转变」。
    """
    issues: list[str] = []
    if cur.get("time_jump"):
        return issues
    prev_end = prev.get("end_state")
    cur_start = cur.get("start_state")
    if not isinstance(prev_end, dict) or not isinstance(cur_start, dict):
        return issues
    tag = f"镜头 ep{cur.get('episode')}/seq{cur.get('seq')}"
    prev_tag = f"ep{prev.get('episode')}/seq{prev.get('seq')}"
    for key in _CONTINUITY_COMPARE_KEYS:
        prev_val = _norm_state_value(prev_end.get(key))
        cur_val = _norm_state_value(cur_start.get(key))
        if not prev_val or not cur_val:
            continue
        if prev_val != cur_val:
            issues.append(
                f"{tag} {key} 与上一镜（{prev_tag}）end_state「{prev_end.get(key)}」不一致："
                f"本镜 start_state 为「{cur_start.get(key)}」，请确认剧本是否漏交代转变"
            )
    return issues


_RESERVED_PARSE_NAMES = frozenset(
    {
        "造型", "场次", "场景", "旁白", "画外音", "字幕", "画面", "镜头",
        "运镜", "光线", "声音", "音效", "音乐", "环境声", "景别", "时长",
        "动作", "人物", "对白", "台词", "备注", "人物表",
    }
)


def _is_reserved_parse_name(name: str | None) -> bool:
    norm = normalize_entity_name(name or "")
    return norm in _RESERVED_PARSE_NAMES or bool(re.match(r"^(?:镜头|分镜)\d*$", norm))
_INJURY_WORDS = ("受伤", "战损", "伤", "血", "绷带", "包扎")
_SCENE_COSTUME_RE = re.compile(r"^\s*造型\s*[：:]\s*(.+)$")
_SCENE_HEADER_RE = re.compile(
    r"^\s*(?P<ep>第\s*(?P<ep_num>[0-9０-９零〇一二两三四五六七八九十百千万]+)\s*集|"
    r"场次\s*(?P<scene_no>[0-9０-９一二三四五六七八九十]+)|场景\s*(?P<scene_no2>[0-9０-９一二三四五六七八九十]+))"
)


def _parse_episode_number(raw: str) -> int:
    from app.services.script_chunker import cn_to_int

    return cn_to_int(raw) or 0


def extract_costume_directives(script_text: str) -> list[dict]:
    """从剧本原文抽取每场开头的造型行：返回按出现顺序的
    [{"episode": int|None, "scene_index": int, "scene_header": str, "directives": [(name, variant)]}]。"""
    scenes: list[dict] = []
    current_episode: int | None = None
    current_scene: dict | None = None
    for line in (script_text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        header = _SCENE_HEADER_RE.match(stripped)
        if header:
            if header.group("ep") is not None:
                current_episode = _parse_episode_number(header.group("ep_num")) or None
                # 「第X集」行本身不是场次；后续场次行再建 scene bucket
                continue
            current_scene = {
                "episode": current_episode,
                "scene_index": 0,
                "scene_header": stripped,
                "directives": [],
            }
            scenes.append(current_scene)
            continue
        m = _SCENE_COSTUME_RE.match(stripped)
        if m:
            if current_scene is None:
                current_scene = {
                    "episode": current_episode,
                    "scene_index": 0,
                    "scene_header": "",
                    "directives": [],
                }
                scenes.append(current_scene)
            for part in re.split(r"[，,]", m.group(1)):
                part = part.strip()
                if not part:
                    continue
                pair = re.split(r"[=＝]", part, maxsplit=1)
                if len(pair) != 2:
                    continue
                name, variant = pair[0].strip(), pair[1].strip()
                if name and variant:
                    current_scene["directives"].append((name, variant))
    # 同集内的场次顺序编号
    counters: dict[int | None, int] = {}
    for sc in scenes:
        idx = counters.get(sc["episode"], 0)
        sc["scene_index"] = idx
        counters[sc["episode"]] = idx + 1
    return scenes


def _shot_character_names(shot: dict) -> set[str]:
    names: set[str] = set()
    for field in ("character_id", "speaker"):
        val = shot.get(field)
        if isinstance(val, str) and val.strip():
            names.add(_norm_name(val))
    for field in ("on_screen_characters", "offscreen_speakers"):
        vals = shot.get(field)
        if isinstance(vals, list):
            for v in vals:
                if isinstance(v, str) and v.strip():
                    names.add(_norm_name(v))
    for seg in shot.get("dialogue_segments") or []:
        if isinstance(seg, dict) and seg.get("speaker"):
            names.add(_norm_name(str(seg["speaker"])))
    return names


def _norm_name(name: str) -> str:
    return re.sub(r"\s+", "", (name or "").strip())


def apply_costume_directives(scenes: list[dict], script_text: str) -> None:
    """把造型行映射到对应场次相关镜头的 start_state/end_state 的 costume / injury。"""
    if not scenes or not script_text:
        return
    directives_by_scene = extract_costume_directives(script_text)
    if not directives_by_scene:
        return
    # 按集分组
    scenes_by_ep: dict[int | None, list[dict]] = {}
    for sc in scenes:
        ep = sc.get("episode")
        try:
            ep = int(ep) if ep is not None else None
        except (TypeError, ValueError):
            ep = None
        scenes_by_ep.setdefault(ep, []).append(sc)
    directives_by_ep: dict[int | None, list[dict]] = {}
    for d in directives_by_scene:
        directives_by_ep.setdefault(d.get("episode"), []).append(d)

    # 集号未标注（单集脚本没有「第X集」）时，按唯一/第一个集回退
    if None in directives_by_ep and None not in scenes_by_ep:
        if len(scenes_by_ep) == 1:
            only_ep = next(iter(scenes_by_ep))
            directives_by_ep[only_ep] = directives_by_ep.pop(None)
        else:
            for ep in scenes_by_ep:
                directives_by_ep[ep] = directives_by_ep.get(ep, []) + directives_by_ep.get(None, [])
            directives_by_ep.pop(None, None)

    for ep, ep_scenes in scenes_by_ep.items():
        dirs = directives_by_ep.get(ep) or []
        for idx, sc in enumerate(ep_scenes):
            dir_info = dirs[idx] if idx < len(dirs) else None
            if dir_info is None or not dir_info["directives"]:
                continue
            for shot in sc.get("shots") or []:
                chars = _shot_character_names(shot)
                for name, variant in dir_info["directives"]:
                    if chars and _norm_name(name) not in chars:
                        continue
                    is_injury = any(w in variant for w in _INJURY_WORDS)
                    for key in ("start_state", "end_state"):
                        state = shot.get(key)
                        state = dict(state) if isinstance(state, dict) else {}
                        state["costume"] = variant
                        if is_injury:
                            state["injury"] = variant
                        shot[key] = state


def drop_empty_scenes(payload: dict) -> dict:
    """移除 shots 为空的场景（模型偶发重复输出空壳场景），不改动原对象。

    只删没有镜头的场景；全部场景都为空时会得到空 scenes，仍会被业务校验拒绝。
    """
    if not isinstance(payload, dict):
        return payload
    scenes = payload.get("scenes")
    if not isinstance(scenes, list):
        return payload
    kept = []
    changed = False
    for sc in scenes:
        if isinstance(sc, dict) and not sc.get("shots"):
            changed = True
            continue
        kept.append(sc)
    if not changed:
        return payload
    out = dict(payload)
    out["scenes"] = kept
    return out


def normalize_parse_output(raw: dict, *, episode_start: int, episode_count: int,
                           character_name_to_id: dict | None = None,
                           script_text: str | None = None) -> NormalizeResult:
    """按归一化规则（PROMPTS.md §3.1，P0 强约束）处理语言模型输出。

    - 补齐 shot_kind/duration/time_jump/requires_prev_frame，补齐记入 parse_warnings
    - dialogue_segments.speaker 按角色名映射 speaker_id；映射失败保留原名记审核问题
    - emotion 缺失/非法落 neutral 记警告；范围外集过滤
    character_name_to_id：项目内已有角色名→ID 映射（新建角色由调用方先落库后回填）
    """
    result = NormalizeResult(data={})
    warnings = result.parse_warnings
    issues = result.review_issues
    char_map = character_name_to_id or {}

    ep_end = episode_start + episode_count - 1

    def _in_range(ep) -> bool:
        try:
            return episode_start <= int(ep) <= ep_end
        except (TypeError, ValueError):
            return False

    # project_analysis 原样保留
    result.data["project_analysis"] = raw.get("project_analysis") or {}
    # characters / props 过滤必填
    result.data["characters"] = [
        c for c in (raw.get("characters") or [])
        if isinstance(c, dict) and c.get("name")
        and not _is_reserved_parse_name(c.get("name"))
    ]
    # 本次解析输出的角色名集合：首次解析时项目内尚无角色，speaker 只能先保留原名，
    # 由 apply_parse_result 落库后回填 speaker_id；此处不应把本批新角色误报为未匹配。
    _parsed_char_names = {
        (c.get("name") or "").strip() for c in result.data["characters"]
    }
    _parsed_char_norms = {
        normalize_entity_name(n) for n in _parsed_char_names if n
    }
    result.data["props"] = [
        p for p in (raw.get("props") or []) if isinstance(p, dict) and p.get("name")
    ]
    # prop_events（P1-2）：剧本明确交代的道具存在/交互变化，按集范围过滤并校验
    _prop_events: list[dict] = []
    for ev in raw.get("prop_events") or []:
        if not isinstance(ev, dict):
            continue
        pname = (ev.get("prop") or "").strip()
        etype = (ev.get("event_type") or "").strip()
        if not pname or etype not in _PROP_EVENT_TYPES:
            warnings.append(f"道具事件 {pname or '?'}/{etype or '?'} 名称或类型非法，已忽略")
            continue
        if not _in_range(ev.get("episode")):
            warnings.append(f"道具事件 {pname}/{etype} ep={ev.get('episode')} 越界，已丢弃")
            continue
        evidence = (ev.get("evidence") or "").strip()
        if not evidence:
            # source_type=script 必须有剧本原文证据，否则无法审计也不可确认
            warnings.append(f"道具事件 {pname}/{etype} 缺少剧本证据，已忽略")
            continue
        item = {
            "prop": pname,
            "episode": int(ev.get("episode")),
            "event_type": etype,
            "evidence": evidence,
            "scene_title": (ev.get("scene_title") or "").strip() or None,
            "shot_seq": ev.get("shot_seq"),
            "holder_after": (ev.get("holder_after") or "").strip() or None,
            "location_after": (ev.get("location_after") or "").strip() or None,
        }
        _key = (item["prop"], item["episode"], item["scene_title"],
                item["shot_seq"], item["event_type"])
        if any((x["prop"], x["episode"], x["scene_title"], x["shot_seq"], x["event_type"]) == _key
               for x in _prop_events):
            warnings.append(f"道具事件 {pname}/{etype} ep={item['episode']} 重复，已跳过")
            continue
        _prop_events.append(item)
    result.data["prop_events"] = _prop_events
    # episodes 范围过滤：越界的记 warning，不静默丢弃上下文
    _episodes_all = raw.get("episodes") or []
    _episodes_filtered = []
    for e in _episodes_all:
        if not isinstance(e, dict):
            warnings.append("episodes 中存在非对象条目，已丢弃")
            continue
        if not _in_range(e.get("episode")):
            warnings.append(f"集 ep={e.get('episode')} 越界（解析范围 {episode_start}-{ep_end}），已丢弃")
            continue
        _episodes_filtered.append(e)
    result.data["episodes"] = _episodes_filtered

    # scenes + shots 归一化
    scenes_out = []
    for scene in raw.get("scenes") or []:
        if not isinstance(scene, dict):
            continue
        if not _in_range(scene.get("episode")):
            warnings.append(f"场景「{scene.get('title', '?')}」ep={scene.get('episode')} 越界（{episode_start}-{ep_end}），已丢弃")
            continue
        shots_out = []
        for shot in scene.get("shots") or []:
            if not isinstance(shot, dict):
                warnings.append(f"场景「{scene.get('title', '?')}」中存在非对象分镜，已跳过")
                continue
            s = dict(shot)
            # 造型行不是角色/对白：过滤被模型误列进说话人的保留前缀
            if isinstance(s.get("character_id"), str) and _is_reserved_parse_name(s.get("character_id")):
                s["character_id"] = None
            if isinstance(s.get("speaker"), str) and _is_reserved_parse_name(s.get("speaker")):
                s["speaker"] = None
            # shot_kind 补齐
            if not s.get("shot_kind"):
                s["shot_kind"] = "dialogue" if s.get("dialogue") else "visual"
                warnings.append(f"镜头 ep{s.get('episode')}/seq{s.get('seq')} 缺 shot_kind，按 {s['shot_kind']} 补齐")
            # duration 补齐
            if not s.get("duration"):
                s["duration"] = int(AVG_SHOT_DURATION)
                warnings.append(f"镜头 ep{s.get('episode')}/seq{s.get('seq')} 缺 duration，按默认 {int(AVG_SHOT_DURATION)}s 补齐")
            # time_jump / requires_prev_frame 补齐
            for flag in ("time_jump", "requires_prev_frame"):
                if flag not in s or s.get(flag) is None:
                    s[flag] = False
                    warnings.append(f"镜头 ep{s.get('episode')}/seq{s.get('seq')} 缺 {flag}，按 false 补齐")
            # emotion 缺失/非法落 neutral
            emo = s.get("emotion")
            if not emo or emo not in _VALID_EMOTIONS:
                s["emotion"] = "neutral"
                warnings.append(f"镜头 ep{s.get('episode')}/seq{s.get('seq')} emotion 缺失或非法，落为 neutral")
            # dialogue_segments 归一化与 speaker 映射
            segs = s.get("dialogue_segments")
            if s.get("dialogue") and not segs and (s.get("speaker") or s.get("character_id")):
                # 单人台词未给分段：由 speaker 创建单段（§3.1）
                spk = s.get("speaker") or s.get("character_id")
                segs = [{"speaker": spk, "text": s.get("dialogue"), "emotion": s["emotion"], "order": 1}]
                s["dialogue_segments"] = segs
                warnings.append(f"镜头 ep{s.get('episode')}/seq{s.get('seq')} 由 speaker 创建单段对白结构")
            if isinstance(segs, list):
                norm_segs = []
                for i, seg in enumerate(segs, 1):
                    if not isinstance(seg, dict):
                        warnings.append(f"镜头 ep{s.get('episode')}/seq{s.get('seq')} 对白分段 {i} 非对象，已跳过")
                        continue
                    ns = dict(seg)
                    _spk_raw = ns.get("speaker") or ns.get("speaker_id")
                    if isinstance(_spk_raw, str) and _is_reserved_parse_name(_spk_raw):
                        continue
                    ns.setdefault("order", i)
                    spk_name = ns.get("speaker") or ns.get("speaker_id")
                    if spk_name and spk_name in char_map:
                        ns["speaker_id"] = char_map[spk_name]
                    elif spk_name:
                        ns["speaker_id"] = None  # 首次解析项目内角色尚未落库，确认时回填
                        if (spk_name not in _parsed_char_names
                                and normalize_entity_name(spk_name) not in _parsed_char_norms):
                            issues.append(f"镜头 ep{s.get('episode')}/seq{s.get('seq')} 对白说话人 '{spk_name}' 未匹配到项目角色")
                    if ns.get("emotion") not in _VALID_EMOTIONS:
                        ns["emotion"] = s["emotion"]
                    norm_segs.append(ns)
                s["dialogue_segments"] = norm_segs
                if s.get("dialogue") and not norm_segs and not (s.get("speaker") or s.get("character_id")):
                    # 原对白只剩保留前缀（如「造型：…」），清空以免进入下游
                    s["dialogue"] = None
            # start_state / end_state 结构校验（六项枚举键）+ 推断标记（P1-七）
            # 设计约束：不改写模型剧情数据，缺项只留痕；整体缺失会使连续性无法校验，升级为审核问题。
            for sk in ("start_state", "end_state"):
                st = s.get(sk)
                if st is None:
                    issues.append(
                        f"镜头 ep{s.get('episode')}/seq{s.get('seq')} {sk} 缺失，"
                        f"无法校验与相邻镜头的状态衔接"
                    )
                    continue
                if not isinstance(st, dict):
                    s[sk] = None
                    warnings.append(f"镜头 ep{s.get('episode')}/seq{s.get('seq')} {sk} 结构非法，置空")
                    issues.append(
                        f"镜头 ep{s.get('episode')}/seq{s.get('seq')} {sk} 结构非法，连续性无法校验"
                    )
                    continue
                _missing_state_keys: list[str] = []
                for _k in _STATE_KEYS:
                    _v = st.get(_k)
                    if _v is None or (isinstance(_v, str) and not _v.strip()):
                        _missing_state_keys.append(_k)
                if _missing_state_keys:
                    warnings.append(
                        f"镜头 ep{s.get('episode')}/seq{s.get('seq')} {sk} 缺 "
                        f"{'/'.join(_missing_state_keys)}（推断或空缺，非剧本明写）"
                    )
            # beats 上限检查：不允许截断内容，超限标记 needs_split
            beats = s.get("beats")
            if isinstance(beats, list) and len(beats) > 3:
                truncated_beats = beats[3:]
                truncated_desc = "；".join(
                    (b.get("action") or str(b))[:40] for b in truncated_beats[:3]
                )
                issues.append(
                    f"镜头 ep{s.get('episode')}/seq{s.get('seq')} beats 超上限（{len(beats)}>3），"
                    f"保留全部 {len(beats)} 条，需拆镜。被截断的动作：{truncated_desc}"
                )
            # 第 2 步：分镜可制作性检查（时长上限、台词长度），只留痕不改写剧情数据
            # beats 超 3 但未拆镜时，额外提示拆分需求
            if isinstance(beats, list) and len(beats) > 3:
                issues.append(
                    f"镜头 ep{s.get('episode')}/seq{s.get('seq')} "
                    f"需拆分为 {len(beats)} 个动作节拍 → 建议 {min(len(beats), 3)} 个独立镜头"
                )
            _lint_warns, _lint_issues = _lint_shot(s, s.get("dialogue_segments") or [])
            warnings.extend(_lint_warns)
            issues.extend(_lint_issues)
            shots_out.append(s)
        sc = dict(scene)
        if not shots_out:
            # 模型偶发重复输出空壳场景（同名、无 shots），直接丢弃，避免整份结果被拒
            warnings.append(
                f"场景「{scene.get('title', '?')}」无 shots，已丢弃空场景"
            )
            continue
        sc["shots"] = shots_out
        scenes_out.append(sc)
    result.data["scenes"] = scenes_out

    # 造型行 → 镜头 costume / injury 状态映射（不是对白，不拆角色）
    if script_text:
        apply_costume_directives(scenes_out, script_text)

    # 第 2 步：镜头连续性检查（P1-七）。按集内出现顺序串起全部镜头，
    # 比较「上一镜 end_state」与「本镜 start_state」；只记录审核问题，不改写数据。
    _shots_by_episode: dict[int, list[dict]] = {}
    for _sc in scenes_out:
        for _sh in _sc.get("shots") or []:
            try:
                _ep_no = int(_sh.get("episode") or _sc.get("episode") or 0)
            except (TypeError, ValueError):
                continue
            _shots_by_episode.setdefault(_ep_no, []).append(_sh)
    for _ep_no, _ep_shots in _shots_by_episode.items():
        for _prev_shot, _cur_shot in zip(_ep_shots, _ep_shots[1:]):
            issues.extend(_lint_state_continuity(_prev_shot, _cur_shot))

    # 第 2 步：名称收敛检查。归一化后重名意味着别名未合并，同一对象会被建成多条
    # 资产并各自生成参考图，是角色/场景一致性问题的上游源头。
    issues.extend(_lint_name_uniqueness(result.data["characters"], "角色"))
    issues.extend(_lint_name_uniqueness(result.data["props"], "道具"))
    scenes_for_lint = [
        {"title": sc.get("title")} for sc in scenes_out if isinstance(sc, dict)
    ]
    issues.extend(_lint_name_uniqueness(scenes_for_lint, "场景", key="title"))

    return result


# ── video_prompt 兜底模板（P1 外置）：LLM 未生成时按状态衔接模板拼装 ───
# 首镜版：无上一镜尾帧，仅 <Picture 1> 分镜图；
# 非首镜版：<Picture 1> 上镜尾帧 + <Picture 2> 当前分镜图
_register_default("video_prompt_first", """任务：Ref2VA 第 {episode} 集第 {seq} 镜

【<Picture 1>：当前镜头分镜图】当前镜头的构图、人物站位与画面内容基准（Ref2VA 参考图，不保证作为强制首帧）：景别、构图、机位、人物外貌与关键动作。

【身份约束】参考图中的同一人物必须保持面部特征、发型、服装、体型与配饰一致，不得无故更换外观。

开场状态（按剧情与分镜图推断）：
{start_state}

剧情与动作：
本镜头剧情：{shot_purpose}
人物动作：{beats}
镜头运动：{camera_movement}
画面衔接：开场按剧情自然进入当前镜头分镜图的构图与动作。

目标状态（对齐当前镜头分镜图）：
{end_state}

必须保持：
1. 人物面部特征、发型、服装与配饰一致
2. 场景布局与光线色调连续
3. 道具位置与持有状态连续

禁止：换脸、服装跳变、道具消失、多余肢体、文字水印、上一镜画面叠加、双重曝光、叠化、半透明虚影/残影/重影。

对白与声音：{sound}

输出：时长 {duration} 秒，按项目画幅，高质量输出。""")

_register_default("video_prompt_body", """任务：Ref2VA 第 {episode} 集第 {seq} 镜

【<Picture 1>：上一镜头尾帧】仅用于时间与空间连续性参考：理解人物位置、站姿、朝向、视线、道具状态与场景空间关系。它不是本镜头需要显示的画面，禁止直接复现、叠加、双重曝光、叠化或保留为背景层，禁止出现半透明人物、残影、虚影或重影。

【<Picture 2>：当前镜头分镜图】当前镜头的构图、人物站位与画面内容基准（Ref2VA 参考图，不保证作为强制首帧）：景别、构图、机位、人物外貌与关键动作。

【身份约束】两张参考图中的同一人物必须保持面部特征、发型、服装、体型与配饰一致，不得无故更换外观。

开场状态（承接上一镜头尾帧 <Picture 1>）：
{start_state}

剧情与动作：
本镜头剧情：{shot_purpose}
人物动作：{beats}
镜头运动：{camera_movement}
画面衔接：从第一帧起画面必须完整属于当前镜头，只还原 <Picture 2> 的构图、站位与场景；<Picture 1> 只提供位置、姿态、视线与道具状态的连续性，不得原样复现、叠加或作为首帧背景。

目标状态（对齐 <Picture 2>）：
{end_state}

必须保持：
1. 人物面部特征、发型、服装与配饰一致
2. 场景布局与光线色调连续
3. 道具位置与持有状态连续

禁止：换脸、服装跳变、道具消失、多余肢体、文字水印、上一镜画面叠加、双重曝光、叠化、半透明虚影/残影/重影。

对白与声音：{sound}

输出：时长 {duration} 秒，按项目画幅，高质量输出。""")


def _assemble_video_prompt(sh: dict, is_first: bool = False) -> str:
    """video_prompt 为空时按 PROMPTS.md §5.2 状态衔接模板拼装（系统侧兜底）。

    静态模板从 workspace/prompts/video_prompt_{first,body}.md 读取（缺失回退 DEFAULT_PROMPTS），
    变量 {episode}/{seq}/{beats}/{shot_purpose}/{camera_movement}/{start_state}/{end_state}/{sound}/{duration}
    由代码运行时注入；节拍格式化与状态序列化逻辑保留在代码内。
    """
    def _state_lines(state) -> str:
        if not state:
            return "（未提供，按分镜图与剧情推断）"
        if isinstance(state, dict):
            return "\n".join(f"{k}：{v}" for k, v in state.items())
        return str(state)
    beats = sh.get("beats") or []
    beat_desc = "；".join(
        f"第{i + 1}拍 {b.get('action') or ''}（{b.get('start_pose') or ''} → {b.get('end_pose') or ''}，约{b.get('duration') or 2}秒）"
        for i, b in enumerate(beats) if isinstance(b, dict)
    ) or "（无节拍，按剧情自然表演）"
    dialogue = (sh.get("dialogue") or "").strip()
    segs = [
        s for s in (sh.get("dialogue_segments") or [])
        if isinstance(s, dict) and (s.get("text") or "").strip()
    ]
    if segs:
        # H3 只播报 <d> 内的台词，标签写在标签外，避免把“台词/对白”念出来
        dialogue = " ".join(f"<d>[Chinese] {s['text'].strip()}</d>" for s in segs)
    elif dialogue:
        dialogue = f"<d>[Chinese] {dialogue}</d>"
    sound = "；".join(x for x in [dialogue, sh.get("soundscape"), sh.get("bgm")] if x) or "环境声按场景"
    template_name = "video_prompt_first" if is_first else "video_prompt_body"
    template = get_prompt(template_name)
    return template.format(
        episode=sh.get("episode") or 1,
        seq=sh.get("seq") or 1,
        beats=beat_desc,
        shot_purpose=sh.get("shot_purpose") or "（按分镜图）",
        camera_movement=sh.get("camera_movement") or "固定",
        start_state=_state_lines(sh.get("start_state")),
        end_state=_state_lines(sh.get("end_state")),
        sound=sound,
        duration=sh.get("duration") or 10,
    )


def _assemble_image_prompt(sh: dict) -> str:
    """image_prompt 为空时按分镜图分段模板拼装（系统侧兜底）。

    为什么需要：两段式改造后 LLM 不再产出 image_prompt，改由代码渲染。
    但下游有 6 处依赖该字段（prompt_qc 质检、shot_refs 资产引用注入、
    reference_resolver 参考图解析、asset_plan 道具绑定、prop_lifecycle
    道具生命周期、regeneration 重生成上下文），字段为空会让这些链路全部失效。
    因此在落库前就用结构化事实渲染出一份可用的提示词。

    模板从 workspace/prompts/image_prompt.md 读取（缺失回退内置默认），
    变量由代码运行时注入，与 video_prompt 的兜底机制保持对称。
    """
    def _state_lines(state) -> str:
        if not state:
            return "（未提供，按分镜图与剧情推断）"
        if isinstance(state, dict):
            return "；".join(f"{k}：{v}" for k, v in state.items() if str(v or "").strip())
        return str(state)

    beats = sh.get("beats") or []
    # 分镜图只画一个瞬间：动作多拍（第1拍/第2拍…）属于视频时序，写进生图提示词会被
    # 图像模型理解成「几个不同姿态的同一角色」，产出分身/双人的废图（2026-11-21 实测：
    # 「第1拍 从坐姿站起；第2拍 右手高举挥手」→ 图里坐着一个小孩 + 站着一个小孩）。
    # 因此这里只取第一拍的**起始瞬间**，并显式禁止表现动作过程与结果。
    first_beat = next((b for b in beats if isinstance(b, dict)), None)
    if first_beat is not None:
        beat_desc = (
            f"动作起始瞬间：{first_beat.get('action') or ''}"
            f"（起始姿态 {first_beat.get('start_pose') or '未指定'}）。"
            "画面定格在这一动作刚开始的那一瞬，不表现动作过程、不表现动作结果"
        )
    else:
        beat_desc = "（无节拍，按剧情自然表演；只取该镜头起始瞬间的单一姿态）"
    template = get_prompt("image_prompt")
    return template.format(
        episode=sh.get("episode") or 1,
        seq=sh.get("seq") or 1,
        shot_purpose=sh.get("shot_purpose") or "（按剧情）",
        beats=beat_desc,
        emotion=sh.get("emotion") or "neutral",
        shot_type=sh.get("shot_type") or "中景",
        camera_angle=sh.get("camera_angle") or "平视",
        camera_movement=sh.get("camera_movement") or "固定机位",
        start_state=_state_lines(sh.get("start_state")),
        end_state=_state_lines(sh.get("end_state")),
        character_id=sh.get("character_id") or sh.get("speaker") or "无（空镜）",
        props="、".join(sh.get("props") or []) or "无",
    )


_register_default("image_prompt", """任务：生成第 {episode} 集第 {seq} 镜的单帧分镜图（只画这一个镜头的一个瞬间）

【本镜剧情】{shot_purpose}
【本镜动作】{beats}
【出场角色】{character_id}；涉及道具：{props}
【画面情绪】{emotion}——用表情、眼神与姿态外化，不用抽象情绪词。
【镜头语言】景别 {shot_type}；角度 {camera_angle}；运动 {camera_movement}。
【开场状态】{start_state}

单帧硬约束（违反即废图）：
- 这是静态单帧分镜图，只表现上述瞬间的**一个**姿态；不表现动作过程、不表现动作结果、不表现动作前后对比
- 画面中每个人物只出现一次：禁止分身、镜像、重影、同一角色的多个姿态并列出现
- 禁止分格、拼贴、分屏、多画面、时间序列示意、动作分解示意（不能把两个不同姿态画成两个人）
- 人物数量严格等于出场角色数量，不多不少

必须保持：人物面部特征、发型、服装与配饰与参考图一致；场景空间结构、建筑布局与光线方向与基准图一致；道具形状、颜色与材质一致。
禁止：人物畸形、多余肢体、换脸、服装跳变、未绑定人物与道具、文字与字幕、水印与 Logo、拼贴与分屏、同一角色重复出现、动作前后状态并列。""")

def latest_results_per_range(job_results: list) -> list:
    """同一集数范围被多次解析时只保留最后一次结果。

    重试解析会在同一解析版本下留下多条成功任务；确认时若全部回放，
    重复任务会各自建场景/镜头（场景 time_note 措辞漂移导致 normalized_name 不同）。
    job_results 元素为 (result, finished_at) 二元组。
    """
    best: dict = {}
    for result, finished in job_results:
        key = (int(result.get("episode_start") or 1), int(result.get("episode_count") or 1))
        current = best.get(key)
        if current is None or (finished or "") >= (current[1] or ""):
            best[key] = (result, finished)
    return [best[key][0] for key in sorted(best)]


def _traits_text(value) -> str | None:
    """traits 归一化为纯文本：模型可能返回数组、对象或字符串。

    数据库列是 Text，直接把 dict 绑进 SQLite 会抛
    「Error binding parameter: type 'dict' is not supported」，
    导致确认解析结果整体 500。这里统一收敛为可读文本。
    """
    if value is None:
        return None
    if isinstance(value, list):
        parts = [str(v).strip() for v in value if v is not None and str(v).strip()]
        return ", ".join(parts) or None
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            if isinstance(v, list):
                v = "/".join(str(x).strip() for x in v if x is not None and str(x).strip())
            text = str(v).strip() if v is not None else ""
            if not text:
                continue
            parts.append(f"{k}:{text}")
        return ", ".join(parts) or None
    text = str(value).strip()
    return text or None


# --- 候选解析确认后的级联落库（API.md §5 parse-version confirm / PROMPTS.md §3 集级合并规则） ---
def apply_parse_result(db, project, parse_result: dict, *, episode_start: int, episode_count: int,
                       current_scene_ids: list | None = None) -> dict:
    """把候选解析结果落库到实体表：角色/道具按名幂等，场景同名同集复用，
    镜头按 (scene, episode, seq) upsert，范围外不动；旧镜头中不在新解析内的删除。

    分集规划按锁定集规则合并：locked=true 保留原规划，locked=false 用新解析覆盖。
    返回落库统计。调用方负责事务提交。
    """
    from types import SimpleNamespace

    from app.models import AssetRef, Character, Job, Prop, PropShotState, Scene, SceneEpisode, Shot
    from app.models.audio import AudioSegment
    from app.models import ids as id_gen
    from app.services.prompt_compiler import normalize_clip_dialogue
    from app.services.character_alias import build_alias_record
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stats = {"characters": 0, "props": 0, "scenes": 0, "shots_created": 0,
             "shots_updated": 0, "shots_deleted": 0}

    # 1. 角色按名幂等 upsert（精确名 → 归一化名二级匹配）
    char_map = {c.name: c for c in db.query(Character).filter(Character.project_id == project.id).all()}
    char_norm_map = {
        (c.normalized_name or normalize_entity_name(c.name)): c
        for c in char_map.values()
    }
    for c in parse_result.get("characters") or []:
        name = (c.get("name") or "").strip()
        if not name:
            continue
        # 括号别名与群体分类（P1-八）：主名用于归一化匹配，括号内容作为别名补齐检索；
        # 『众人』『村民们』等群体词标记 crowd，避免为群体生成定妆图与配音。
        _main, _aliases, _ctype = build_alias_record(name, c.get("character_type"))
        existing = (char_map.get(name) or char_norm_map.get(normalize_entity_name(name))
                    or char_map.get(_main) or char_norm_map.get(normalize_entity_name(_main)))
        if existing:
            existing.description = c.get("description") or existing.description
            existing.traits = _traits_text(c.get("traits")) or existing.traits
            existing.appearance = c.get("appearance") or existing.appearance
            # 别名为增量合并：多轮解析补出的新别名不丢旧值
            if _aliases:
                _merged = list(existing.aliases or [])
                for _a in _aliases:
                    if _a not in _merged:
                        _merged.append(_a)
                existing.aliases = _merged
            # 已有分类不覆盖，仅补空（人群判定由名称规则给出，人工可后续调整）
            if not existing.character_type:
                existing.character_type = _ctype
            _char_obj = existing
        else:
            _traits = _traits_text(c.get("traits"))
            new_c = Character(id=id_gen.character_id(), project_id=project.id, name=name,
                              normalized_name=normalize_entity_name(name),
                              description=c.get("description"), traits=_traits,
                              appearance=c.get("appearance"),
                              aliases=_aliases or None, character_type=_ctype)
            db.add(new_c)
            db.flush()
            char_map[name] = new_c
            char_norm_map[new_c.normalized_name] = new_c
            stats["characters"] += 1
            _char_obj = new_c
        # 别名登记进映射：后续镜头/对白用别名指代时仍能命中同一角色
        for _alias in _aliases:
            char_map.setdefault(_alias, _char_obj)
            char_norm_map.setdefault(normalize_entity_name(_alias), _char_obj)

    # 2. 道具按名幂等 upsert（精确名 → 归一化名二级匹配）
    prop_map = {p.name: p for p in db.query(Prop).filter(Prop.project_id == project.id).all()}
    prop_norm_map = {
        (p.normalized_name or normalize_entity_name(p.name)): p
        for p in prop_map.values()
    }
    for pr in parse_result.get("props") or []:
        name = (pr.get("name") or "").strip()
        if not name:
            continue
        existing = prop_map.get(name) or prop_norm_map.get(normalize_entity_name(name))
        if existing:
            existing.description = pr.get("description") or existing.description
            existing.appearance = pr.get("appearance") or existing.appearance
        else:
            new_p = Prop(id=id_gen.prop_id(), project_id=project.id, name=name,
                         normalized_name=normalize_entity_name(name),
                         description=pr.get("description"), appearance=pr.get("appearance"))
            db.add(new_p)
            db.flush()
            prop_map[name] = new_p
            prop_norm_map[new_p.normalized_name] = new_p
            stats["props"] += 1

    # 3. 分集规划合并（locked=true 保留）
    old_plan = {e.get("episode"): e for e in (project.episode_plan or []) if isinstance(e, dict)}
    new_plan = dict(old_plan)
    for e in parse_result.get("episodes") or []:
        ep_no = e.get("episode")
        if ep_no is None:
            continue
        old_e = old_plan.get(ep_no)
        if old_e and old_e.get("locked"):
            continue  # 锁定集保留
        e = dict(e)
        e.setdefault("locked", False)
        new_plan[ep_no] = e
    project.episode_plan = [new_plan[k] for k in sorted(new_plan)]

    # 4. 场景与镜头落库（场景按「标题+集」精确匹配 → 归一化「地点+时段」二级匹配）
    scene_title_map = {}
    scene_norm_map = {}
    # 跨集索引：normalized_name → scene。同一地点在多集出现时应复用同一条 Scene，
    # 否则每集各建一份，各自生成一张基准图，同一地点会出现多张不一致的环境图。
    scene_norm_global = {}
    for s in db.query(Scene).filter(Scene.project_id == project.id).all():
        scene_title_map[(s.title, s.episode)] = s
        _s_norm = s.normalized_name or normalize_scene_name(s.title, s.time_note)
        scene_norm_map[(_s_norm, s.episode)] = s
        scene_norm_global.setdefault(_s_norm, s)
    current_ids = set(current_scene_ids or [])
    touched_shot_keys = set()  # (scene_id, episode, seq) 本次解析覆盖的镜头
    # 本次解析中已登记过的镜头键。Session 为 autoflush=False，
    # 本次新 add 的 Shot 在 flush 前查不到，同一 Scene 内若出现重复 seq
    # 会重复插入并触发 uq(scene_id, episode, seq) 冲突。
    _shot_seen = set()
    # 本次解析中已登记过的场景-集关联。Session 为 autoflush=False：
    # 新 add 的 SceneEpisode 在没有 flush 前查不到，若同一地点在同一集出现多次
    # （如『马家小院·清晨』与『马家小院·上午』命中同一个 Scene），
    # 仅靠 db.query 判空会重复插入，触发 uq(scene_id, episode) 唯一约束冲突。
    _link_seen = set()
    _seen_episodes = set()  # 已出现镜头的集号，用于判定每集首镜（无上一镜头尾帧）
    # 本次解析真正处理过的场景 ID。
    #
    # 关键：不能用 current_scene_ids / scene_title_map（两者都含项目**全部**场景），
    # 否则回放历史任务时会把其他任务刚建立的镜头当成「本次未覆盖」删掉。
    # 实测：prj_9db2e016b337 确认时回放 7 个成功任务，镜头从 17 掉到 7、场景 4→10。
    _touched_scene_ids: set[str] = set()

    for sc in parse_result.get("scenes") or []:
        ep = sc.get("episode")
        title = (sc.get("title") or "").strip() or f"场景{sc.get('episode')}"
        _reused_cross_ep = False  # 本场景是否为跨集复用（复用时不覆盖既有描述）
        _expect_norm = normalize_scene_name(title, sc.get("time_note"))
        scene = scene_title_map.get((title, ep))
        if scene is not None and (scene.normalized_name or "") != _expect_norm:
            _old_norm = scene.normalized_name or ""
            # 系列公共实体预建的占位场景（normalized_name 仅地点名、无「|」时段）
            # 应被同集同标题的解析场景复用并更新为解析出的时段，否则同一地点
            # 会同时存在占位场景与解析场景两份。
            if "|" not in _old_norm:
                scene.normalized_name = _expect_norm
                scene_norm_map[(_expect_norm, int(ep or 1))] = scene
            else:
                # 标题相同但时段不同（如『马家小院·清晨』与『马家小院·上午』）
                # 属于不同场景，不能复用同一条 Scene，否则镜头序号会互相冲突。
                scene = None
        if scene is None:
            _norm_key = (_expect_norm, int(ep or 1))
            scene = scene_norm_map.get(_norm_key)
        if scene is None:
            # 跨集复用：同一地点在其他集已建过 Scene 时复用同一条记录。
            # 否则每集各建一份，同一地点会各自生成基准图，导致环境漂移。
            # 时段不同（time_note 不同）时 normalized_name 不同，不会被误复用。
            _g_norm = normalize_scene_name(title, sc.get("time_note"))
            scene = scene_norm_global.get(_g_norm)
            if scene is not None:
                _reused_cross_ep = True
                scene_title_map[(title, int(ep or 1))] = scene
                scene_norm_map[(_g_norm, int(ep or 1))] = scene
        if scene is None:
            max_seq = (db.query(Scene.seq).filter(Scene.project_id == project.id)
                       .order_by(Scene.seq.desc()).first())
            scene = Scene(id=id_gen.scene_id(), project_id=project.id, episode=int(ep or 1),
                          seq=(max_seq[0] if max_seq else 0) + 1, title=title,
                          normalized_name=normalize_scene_name(title, sc.get("time_note")),
                          description=sc.get("description"), time_note=sc.get("time_note"))
            db.add(scene)
            db.flush()
            scene_title_map[(title, ep)] = scene
            scene_norm_map[(scene.normalized_name, scene.episode)] = scene
            stats["scenes"] += 1
        elif not _reused_cross_ep:
            # 同集重解析：仅当本集就是该场景的归属集时才更新项目级描述。
            # 场景被多集复用时，scene.description 是基准图的依据，不能被某一集覆盖，
            # 集级差异写入 scene_episode.description 单独留档。
            if int(scene.episode or 1) == int(ep or 1):
                scene.description = sc.get("description") or scene.description
            scene.time_note = sc.get("time_note") or scene.time_note
        # 登记本次解析涉及的场景（删除旧镜头的范围以此为准，见第 5 步）
        _touched_scene_ids.add(scene.id)
        # scene_episode 关联（幂等）：先查本次解析的内存登记，再查库
        _link_key = (scene.id, int(ep or 1))
        if _link_key not in _link_seen:
            link = (db.query(SceneEpisode)
                    .filter_by(scene_id=scene.id, episode=int(ep or 1)).first())
            if link is None:
                max_se = (db.query(SceneEpisode.seq_in_episode)
                          .filter(SceneEpisode.scene_id == scene.id)
                          .order_by(SceneEpisode.seq_in_episode.desc()).first())
                db.add(SceneEpisode(id=id_gen.scene_episode_id(), scene_id=scene.id,
                                    episode=int(ep or 1),
                                    seq_in_episode=(max_se[0] if max_se else 0) + 1,
                                    description=sc.get("description")))
                db.flush()
            elif sc.get("description"):
                # 集级描述随最新解析更新，不触碰项目级 scene.description
                link.description = sc.get("description")
            _link_seen.add(_link_key)

        # 镜头 upsert
        for sh in sc.get("shots") or []:
            seq = sh.get("seq")
            if seq is None:
                continue
            ep_i = int(sh.get("episode") or ep or 1)
            _is_first_shot = ep_i not in _seen_episodes  # 每集首镜：仅引用 <Picture 1> 分镜图
            _seen_episodes.add(ep_i)
            key = (scene.id, ep_i, int(seq))
            if key in _shot_seen:
                # 同一次解析内重复出现的同一镜头：以首次为准，避免唯一约束冲突
                continue
            _shot_seen.add(key)
            touched_shot_keys.add(key)
            # character_id 名称 → 实体 ID 二次映射（精确名优先，归一化名兜底）
            char_id = None
            cname = sh.get("character_id") or sh.get("speaker")
            if cname:
                _ch = char_map.get(cname) or char_norm_map.get(normalize_entity_name(cname))
                char_id = _ch.id if _ch is not None else None
            # 对白分段说话人回填：首次解析时角色尚未落库，speaker_id 为空；
            # 此处角色已 upsert（含本批新建），按 speaker 原名/归一化名补上实体 ID，
            # 否则配音与出场角色解析只能退回字符串名，角色关联会断。
            segments = sh.get("dialogue_segments")
            if isinstance(segments, list):
                segments = [dict(x) for x in segments if isinstance(x, dict)]
                for seg in segments:
                    if seg.get("speaker_id"):
                        continue
                    spk = seg.get("speaker")
                    if not spk:
                        continue
                    _ch = char_map.get(spk) or char_norm_map.get(normalize_entity_name(spk))
                    if _ch is not None:
                        seg["speaker_id"] = _ch.id
            _shot_props = sh.get("props")
            if _shot_props is not None and not isinstance(_shot_props, list):
                _shot_props = None
            # 镜头级契约草稿（分镜图生成改造 Phase 1）：解析提示词标注的
            # 画内/画外角色名数组 → source=parse_heuristic、confirmed=false 草稿，
            # 供下游 ShotCast 读取；未标注（历史提示词/缓存输出）保持 None 走旧启发式。
            # 只解析名字数组不要求长文本，避免输出变长导致 JSON 截断（提示词第 27 条）。
            _screen_ids: list[str] = []
            _off_ids: list[str] = []
            for _field, _target in (("on_screen_characters", _screen_ids),
                                    ("offscreen_speakers", _off_ids)):
                _raw = sh.get(_field)
                if not isinstance(_raw, list):
                    continue
                for _name in _raw:
                    if not isinstance(_name, str) or not _name.strip():
                        continue
                    _ch = (char_map.get(_name)
                           or char_norm_map.get(normalize_entity_name(_name)))
                    if _ch is not None and _ch.id not in _target:
                        _target.append(_ch.id)
            _off_ids = [cid for cid in _off_ids if cid not in set(_screen_ids)]
            _shot_plan = None
            if _screen_ids or _off_ids:
                _primary_id = (char_id if char_id in _screen_ids
                               else (_screen_ids[0] if _screen_ids else None))
                _shot_plan = {
                    "version": 1,
                    "source": "parse_heuristic",
                    "confirmed": False,
                    "on_screen_characters": [
                        {"character_id": cid,
                         "role": "primary" if cid == _primary_id else "secondary"}
                        for cid in _screen_ids
                    ],
                    "offscreen_voices": [
                        {"character_id": cid, "kind": "offscreen_dialogue"}
                        for cid in _off_ids
                    ],
                    "visible_props": [],
                }
            # 分镜图提示词兜底：两段式改造后 LLM 不再产出 image_prompt，
            # 由模板按结构化事实渲染。下游 6 处依赖该字段（prompt_qc /
            # shot_refs / reference_resolver / asset_plan 道具绑定 /
            # prop_lifecycle / regeneration），为空会让这些链路全部失效。
            _image_prompt = sh.get("image_prompt") or _assemble_image_prompt(sh)
            # 视频提示词对白标签统一：解析阶段 LLM 可能仍写「台词：第N段“…”」，
            # 落库前用与生成阶段同一套规范化逻辑收敛为 (Sx) <d>[Chinese] 台词</d>，
            # 避免只能等到提交生成时才被改写、页面上看到的仍是旧写法。
            _video_prompt = sh.get("video_prompt") or _assemble_video_prompt(sh, _is_first_shot)
            _video_prompt = normalize_clip_dialogue(
                SimpleNamespace(
                    dialogue=sh.get("dialogue"),
                    dialogue_segments=segments,
                    soundscape=sh.get("soundscape"),
                ),
                _video_prompt or "",
            )
            fields = dict(
                character_id=char_id,
                # 剧本标注的本镜涉及道具（道具名数组）：生命周期推导与连续性校验依赖此字段，
                # 长期未落库会让「本镜涉及道具」判断全部退化为提示词正文启发式
                props=_shot_props,
                dialogue=sh.get("dialogue"),
                dialogue_segments=segments,
                shot_kind=sh.get("shot_kind") or "visual",
                image_prompt=_image_prompt,
                video_prompt=_video_prompt,
                shot_type=sh.get("shot_type"), camera_angle=sh.get("camera_angle"),
                camera_movement=sh.get("camera_movement"), transition=sh.get("transition"),
                shot_purpose=sh.get("shot_purpose"), emotion=sh.get("emotion") or "neutral",
                duration=int(sh.get("duration") or 10),
                time_jump=bool(sh.get("time_jump")),
                requires_prev_frame=bool(sh.get("requires_prev_frame")),
                start_state=sh.get("start_state"), end_state=sh.get("end_state"),
                beats=sh.get("beats"), emotion_curve=sh.get("emotion_curve"),
            )
            existing = (db.query(Shot).filter_by(scene_id=scene.id, episode=ep_i, seq=int(seq))
                        .first())
            if existing:
                for k, v in fields.items():
                    setattr(existing, k, v)
                # 镜头级契约（Phase 1）：解析草稿不覆盖已确认/规划来源的契约；
                # 未标注画内/画外时不触碰既有契约（避免重解析清空规划决策）
                if _shot_plan is not None:
                    _old_plan = existing.shot_plan
                    if not (isinstance(_old_plan, dict) and (
                            _old_plan.get("confirmed")
                            or _old_plan.get("source") == "storyboard_plan")):
                        existing.shot_plan = _shot_plan
                stats["shots_updated"] += 1
            else:
                db.add(Shot(id=id_gen.shot_id(), scene_id=scene.id, episode=ep_i,
                            seq=int(seq), status="pending", shot_plan=_shot_plan,
                            **fields))
                db.flush()
                stats["shots_created"] += 1

    # 5. 删除本次解析范围内、但新解析不再包含的旧镜头
    #
    # 删除范围必须是「本次解析实际涉及的场景」，不能是项目全部场景。
    #
    # 实测事故（prj_9db2e016b337「海风与夏日」，2026-11-21 10:46）：
    # 确认接口会把同一 ParseVersion 下**所有**成功任务按 episode_start 升序回放。
    # 该项目有 7 个成功任务（第1集 6 次重解析 + 第2集 1 次），旧实现用
    # `Scene.id.in_(current_ids)`（current_ids = 项目全部场景）作为删除范围，
    # 于是回放第 1 个任务时，就把后面任务还没重建的镜头全删了 ——
    # 17 个镜头掉到 7 个，场景数从 4 涨到 10（同名场景因 normalized_name 匹配
    # 失败被重复创建）。整个过程没有任何报错。
    #
    # 修正：只处理本次 parse_result 里真正出现过的场景（_scene_ids_touched），
    # 且只删这些场景在该集范围内的旧镜头。跨任务的其他场景一概不动。
    ep_end = episode_start + episode_count - 1
    if _touched_scene_ids:
        stale_shots = (
            db.query(Shot).join(Scene, Shot.scene_id == Scene.id)
            .filter(Scene.project_id == project.id,
                    Scene.id.in_(_touched_scene_ids),
                    Shot.episode >= episode_start, Shot.episode <= ep_end)
            .all()
        )
        for s in stale_shots:
            if (s.scene_id, s.episode, s.seq) not in touched_shot_keys:
                # 解除引用：Job.shot_id 置 NULL 保留任务审计记录；
                # AssetRef.shot_id 不可空，随旧镜头一并删除；
                # prop_shot_state 是可重建的派生状态（prop_lifecycle 先清后写），随镜头删除；
                # audio_segment 是绑定该镜头的时间轴规划，镜头已不存在则规划失效，随镜头删除
                #（音频 Asset 与媒体文件保留，不丢素材）
                db.query(Job).filter(Job.shot_id == s.id).update({"shot_id": None})
                db.query(AssetRef).filter(AssetRef.shot_id == s.id).delete()
                db.query(PropShotState).filter(PropShotState.shot_id == s.id).delete(
                    synchronize_session=False)
                db.query(AudioSegment).filter(AudioSegment.shot_id == s.id).delete(
                    synchronize_session=False)
                db.delete(s)
                stats["shots_deleted"] += 1

    # 6. 资产定义定稿落库：名称、占位路径、提示词与参考依赖一次性写入
    #    名称与路径一经生成不再改动，后续生成/替换只更新内容与状态
    #
    # 6.0 回填道具必需性（2026-12-15 新增）
    #
    # `Prop.anchor_required` 原本全项目没有任何写入路径，恒为 False。于是
    # `assets_gate` 按它过滤时一个道具都不算必需 → 闸口 ready=True，而分镜图
    # 编译（prompt_qc._visible_props / ref_inject）对「本镜可见」的道具一律要求
    # 锚定图 → 批量生成随即 409 reference_asset_missing。实测 3 集连续剧 39 镜
    # 全部提交失败，就是这条口径差。
    #
    # 判定依据用结构化字段 `Shot.props`（剧本标注的本镜涉及道具名数组），
    # 这是解析阶段就落库的权威来源，比正则扫提示词可靠。凡被任一镜头引用的
    # 道具即视为必需；没被任何镜头引用的道具保持 False，不进入闸口分母。
    _required_prop_names: set[str] = set()
    for _s in (db.query(Shot).join(Scene, Shot.scene_id == Scene.id)
               .filter(Scene.project_id == project.id).all()):
        for _pname in (_s.props or []):
            if isinstance(_pname, str) and _pname.strip():
                _required_prop_names.add(_pname.strip())
    if _required_prop_names:
        for _pr in db.query(Prop).filter(Prop.project_id == project.id).all():
            _want = _pr.name in _required_prop_names
            if bool(_pr.anchor_required) != _want:
                _pr.anchor_required = _want
                stats["props_anchor_required"] = stats.get("props_anchor_required", 0) + 1
        db.flush()

    from app.services.asset_plan import build_asset_plans
    plan_stats = build_asset_plans(db, project, episode_start=episode_start,
                                   episode_count=episode_count)
    stats["asset_plans"] = plan_stats

    # 7. 道具生命周期状态推导（P0 自动接入）：基于已确认生命周期事件
    #    重算本批次集数内每镜状态（prop_shot_state）并写集末快照（prop_episode_snapshot）。
    #    推导可重建（先清后写），事件表为唯一事实来源；无事件的道具不写基线快照，
    #    避免 not_introduced 被提示词组装误当作剧情判断。
    from app.models import Prop as _Prop
    from app.models import PropLifecycleEvent as _PLE
    from app.services.prop_lifecycle import add_event, derive_shot_states, write_episode_snapshot

    # 7.1 剧本道具事件落库（只追加，重复解析按「同镜同类型同来源」幂等跳过）
    prop_events_created = 0
    for ev in parse_result.get("prop_events") or []:
        _pname = ev.get("prop") or ""
        _prop = prop_map.get(_pname) or prop_norm_map.get(normalize_entity_name(_pname))
        if _prop is None:
            continue
        _ep = int(ev.get("episode") or 1)
        _shot_id = None
        _title = ev.get("scene_title")
        _scene = None
        if _title:
            _scene = scene_title_map.get((_title, _ep)) or scene_title_map.get((_title, int(_ep)))
        if _scene is not None and ev.get("shot_seq") is not None:
            try:
                _sh = (db.query(Shot)
                       .filter_by(scene_id=_scene.id, episode=_ep, seq=int(ev["shot_seq"]))
                       .first())
            except (TypeError, ValueError):
                _sh = None
            _shot_id = _sh.id if _sh is not None else None
        _dup = (db.query(_PLE)
                .filter_by(project_id=project.id, prop_id=_prop.id, episode=_ep,
                           shot_id=_shot_id, event_type=ev["event_type"], source_type="script")
                .first())
        if _dup is not None:
            continue
        add_event(db, project.id, _prop.id, episode=_ep, event_type=ev["event_type"],
                  source_type="script", shot_id=_shot_id,
                  source_evidence=ev.get("evidence"),
                  holder_after=ev.get("holder_after"),
                  location_after=ev.get("location_after"))
        prop_events_created += 1
    stats["prop_events"] = prop_events_created

    episodes = list(range(episode_start, episode_start + episode_count))
    derived_props = 0
    for p in db.query(_Prop).filter(_Prop.project_id == project.id).all():
        if derive_shot_states(db, project.id, p.id, episodes=episodes):
            derived_props += 1
        for ep in episodes:
            write_episode_snapshot(db, project.id, p.id, ep)
    stats["prop_lifecycle_props"] = derived_props
    return stats


# ==============================
# 集级解析记录管理（从 parse_executor 迁移，消除跨模块依赖）
# script_agent 和 parse_executor 共用此函数
# ==============================

def upsert_episode_records(
    db: "Session",
    project_id: str,
    episode_start: int,
    episode_count: int,
    status: str,
    *,
    error_msg: str | None = None,
    asset_counts: dict[int, int] | None = None,
    parse_version_id: str | None = None,
) -> list:
    """按集 upsert 集级解析记录（asset_type=all：当前单次 LLM 调用产出全部实体分组）。

    状态机：pending → running → succeeded/failed；failed 重试回 running。
    """
    from datetime import datetime, timezone
    from app.models import EpisodeParseRecord, ids as model_ids

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    records = []
    for ep in range(episode_start, episode_start + episode_count):
        rec = (
            db.query(EpisodeParseRecord)
            .filter(
                EpisodeParseRecord.project_id == project_id,
                EpisodeParseRecord.episode_no == ep,
                EpisodeParseRecord.asset_type == "all",
            )
            .first()
        )
        if rec is None:
            rec = EpisodeParseRecord(
                id=model_ids.episode_parse_record_id(),
                project_id=project_id,
                episode_no=ep,
                asset_type="all",
                status="pending",
                attempt_count=0,
                version=0,
                created_at=now,
            )
            db.add(rec)
        if status == "running":
            if rec.status == "running":
                records.append(rec)
                continue
            if rec.status == "succeeded":
                records.append(rec)
                continue
            rec.attempt_count = (rec.attempt_count or 0) + 1
        rec.status = status
        rec.error_msg = error_msg
        rec.updated_at = now
        rec.version = (rec.version or 0) + 1
        if asset_counts is not None and status == "succeeded":
            rec.asset_count = asset_counts.get(ep, 0)
        if parse_version_id:
            rec.parse_version_id = parse_version_id
        records.append(rec)
    db.flush()
    return records
