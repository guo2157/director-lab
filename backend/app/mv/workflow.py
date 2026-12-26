"""MV 关键帧工作流：复用仓库现有 Qwen-Image 模板，运行时切到 16:9 画布。

- 无参考图：`wf_image_t2i_qwen21_turbo.json` 文生图；
- 有参考图：`wf_image_ref_qwen21_multi.json` 多参考编辑，参考图按声明顺序
  注入 `ref_identity` / `ref_character_2` / `ref_character_3`，压缩后对应
  提示词里的 `<image1>`…`<image3>`。

模板不注册进 `workflow` 表，直接从 `settings.workflow_dir` 读取
（docs/music/MV模块开发确认文档.md §3.1）。
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from app.core.config import get_settings
from app.integrations.comfyui import ComfyUIError
from app.services import reference_layout
from app.services.workflow_inject import (
    compact_qwen_image_slots,
    compact_reference_slots,
    find_output_nodes,
    inject_params,
    parse_workflow,
    prune_unbound_media_inputs,
    remap_image_tags,
    remap_picture_refs,
)

T2I_TEMPLATE = "wf_image_t2i_qwen21_turbo.json"
REF_TEMPLATE = "wf_image_ref_qwen21_multi.json"

# 分段视频固定使用 H3 Ref2VA 二采(SelfLift) 模板，运行时注入 length（15s=362 / 尾部 124）
SEGMENT_TEMPLATE = "wf_video_h3_ref2va_quality_10s.json"
SEGMENT_WIDTH = 1920
SEGMENT_HEIGHT = 1088

# 唱歌模式固定使用 8 步 Turbo LoRA + SelfLift 二采模板（SEGMENT_TEMPLATE）。

SELFLIFT_NODE = "SelfLiftH3Sampler"
SELFLIFT_NODE_REPO = "https://github.com/facok/comfyui-SelfLift"
SELFLIFT_MISSING_MESSAGE = (
    "ComfyUI 实例缺少自定义节点 SelfLiftH3Sampler（H3 二采高清采样），"
    "请先安装节点后重启 ComfyUI："
    f"git clone {SELFLIFT_NODE_REPO} ComfyUI/custom_nodes/comfyui-SelfLift"
)
H3_UPSCALER_DIR = "ComfyUI/models/latent_upscale_models"


_NODE_INFO_CACHE: dict[str, dict | None] = {}
_VRAM_CACHE: dict[str, int | None] = {}

# 显存档位：24GB 卡上按产品满分辨率 × 243 帧会 OOM。运行时按实例显存把
# 画布降到产品视频约束内（32 的倍数、短边 384–768、长边 ≤1344）。
VRAM_TIGHT_LIMIT_BYTES = 24 * 1024**3
LOW_VRAM_SCALE = 0.6
SEGMENT_SIZE_STEP = 32
SEGMENT_MIN_SHORT_SIDE = 384
SEGMENT_MAX_SHORT_SIDE = 768
SEGMENT_MAX_LONG_SIDE = 1344


def _node_object_info(client, node_name: str) -> dict | None:
    """查询 ComfyUI 节点定义（/object_info/<node>），按 base_url + 节点名缓存。

    ComfyUI 对未知节点返回 200 + `{}`，节点不存在返回 None。
    """
    base = str(getattr(client, "base_url", "") or id(client))
    key = f"{base}:{node_name}"
    if key in _NODE_INFO_CACHE:
        return _NODE_INFO_CACHE[key]
    try:
        data = client._request("GET", f"/object_info/{node_name}")
    except ComfyUIError:
        raise
    except Exception:  # noqa: BLE001 - 探测失败按节点缺失处理
        data = None
    info = None
    if isinstance(data, dict) and node_name in data:
        node_info = data.get(node_name)
        info = node_info if isinstance(node_info, dict) else {}
    _NODE_INFO_CACHE[key] = info
    return info


def _combo_choices(spec) -> set[str] | None:
    """从 ComfyUI 节点输入声明里取下拉可选项（取不到返回 None，跳过校验）。"""
    if isinstance(spec, (list, tuple)) and spec:
        first = spec[0]
        if isinstance(first, (list, tuple, set)):
            return {str(item) for item in first}
    return None


def _selflift_upscaler_model(wf: dict) -> str | None:
    node = next(
        (n for n in wf.values() if isinstance(n, dict) and n.get("class_type") == SELFLIFT_NODE),
        None,
    )
    if node is None:
        return None
    upscaler = (node.get("inputs") or {}).get("upscaler_model")
    return str(upscaler) if upscaler else None


def validate_segment_template(client, template: str | None = None) -> str:
    """校验实例具备分段模板所需的 SelfLift 节点与二采放大模型，缺失时提示安装。

    分段视频固定使用二采(SelfLift)高清模板；实例缺自定义节点或超分模型时直接抛出
    带安装指引的 ComfyUIError，不再降级到其他模板。
    """
    chosen = template or SEGMENT_TEMPLATE
    wf = _load_template(chosen)
    upscaler_model = _selflift_upscaler_model(wf)
    if upscaler_model is None:
        return chosen
    info = _node_object_info(client, SELFLIFT_NODE)
    if info is None:
        raise ComfyUIError("selflift_node_missing", SELFLIFT_MISSING_MESSAGE)
    if upscaler_model != "none":
        inputs = info.get("input") or {}
        spec = (inputs.get("required") or {}).get("upscaler_model") or (
            inputs.get("optional") or {}
        ).get("upscaler_model")
        choices = _combo_choices(spec)
        if choices is not None and upscaler_model not in choices:
            raise ComfyUIError(
                "h3_upscaler_missing",
                f"ComfyUI 实例缺少 H3 二采放大模型 {upscaler_model}，"
                f"请下载后放入 {H3_UPSCALER_DIR}/ 并重启 ComfyUI",
            )
    return chosen


def segment_vram_first_probe(client) -> int | None:
    """读取实例第一张卡的显存总量（bytes）；探不到返回 None 视为显存充足。"""
    base = str(getattr(client, "base_url", "") or id(client))
    key = f"{base}:vram"
    if key in _VRAM_CACHE:
        return _VRAM_CACHE[key]
    total: int | None = None
    try:
        stats = client._request("GET", "/system_stats")
        devices = stats.get("devices") if isinstance(stats, dict) else None
        first = devices[0] if devices else None
        if isinstance(first, dict) and first.get("vram_total"):
            total = int(first["vram_total"])
    except Exception:  # noqa: BLE001 - 探不到显存时不降档，避免误伤高显存实例
        total = None
    _VRAM_CACHE[key] = total
    return total


def _snap_size(value: float) -> int:
    return max(SEGMENT_SIZE_STEP, int(round(value / SEGMENT_SIZE_STEP)) * SEGMENT_SIZE_STEP)


def _clamp_segment_size(width: int, height: int) -> tuple[int, int]:
    """把 0.6 倍后的画布等比放大到产品 H3 分辨率允许的满画布（不改变长宽比）。"""
    short, long = (width, height) if width <= height else (height, width)
    if short <= 0:
        return int(width), int(height)
    ratio = max(
        SEGMENT_MIN_SHORT_SIDE / short,
        min(SEGMENT_MAX_SHORT_SIDE / short, SEGMENT_MAX_LONG_SIDE / long),
    )
    width, height = _snap_size(width * ratio), _snap_size(height * ratio)
    if width <= height:
        width = min(SEGMENT_MAX_SHORT_SIDE, max(SEGMENT_MIN_SHORT_SIDE, width))
        height = min(SEGMENT_MAX_LONG_SIDE, height)
    else:
        height = min(SEGMENT_MAX_SHORT_SIDE, max(SEGMENT_MIN_SHORT_SIDE, height))
        width = min(SEGMENT_MAX_LONG_SIDE, width)
    return int(width), int(height)


def fit_segment_size(client, width: int, height: int) -> tuple[int, int]:
    """按实例显存收敛画布：≤24GB 卡降到 0.6 倍并夹在产品视频分辨率约束内。"""
    width, height = int(width), int(height)
    total = segment_vram_first_probe(client)
    if total is None or total > VRAM_TIGHT_LIMIT_BYTES:
        return width, height
    return _clamp_segment_size(
        _snap_size(width * LOW_VRAM_SCALE), _snap_size(height * LOW_VRAM_SCALE)
    )


def describe_segment_template(template: str | None = None) -> dict:
    """读取模板实际生效的模型 / LoRA / 采样步数，用于运行日志与验收记录。"""
    name = template or SEGMENT_TEMPLATE
    wf = _load_template(name)
    nodes = [node for node in wf.values() if isinstance(node, dict)]
    unet = next((n for n in nodes if n.get("class_type") == "UNETLoader"), {})
    lora = next((n for n in nodes if n.get("class_type") == "LoraLoaderModelOnly"), None)
    scheduler = next((n for n in nodes if n.get("class_type") == "BasicScheduler"), {})
    self_lift = next((n for n in nodes if n.get("class_type") == SELFLIFT_NODE), None)
    sampler = self_lift or {}
    return {
        "template": name,
        "model": (unet.get("inputs") or {}).get("unet_name"),
        "lora": (lora.get("inputs") or {}).get("lora_name") if lora else None,
        "steps": int((scheduler.get("inputs") or {}).get("steps") or 0),
        "transition_step": (
            int((self_lift.get("inputs") or {}).get("transition_step") or 0) if self_lift else 0
        ),
        "sampler": sampler.get("class_type"),
    }

# MV 画面为 16:9 横构图
KEYFRAME_WIDTH = 1792
KEYFRAME_HEIGHT = 1024
MAX_REFERENCE_IMAGES = 3

# 与多参考模板声明顺序一致；参考图数量不足时后续槽位会被剔除并压缩
# （视频段 H3 Ref2VA 的角色槽位）
REFERENCE_SLOTS = ("ref_identity", "ref_character_2", "ref_character_3")

# 关键帧多参考工作流（wf_image_ref_qwen21_multi.json）的图片槽位声明顺序。
# 序号即 images.image_N（1-based），压缩后提示词 <imageN> 与之一一对应。
# 顺序固定：场景 → 角色1..6（中间插道具），与模板连线一致，禁止调整。
KEYFRAME_SLOT_ORDER = (
    "ref_scene",        # image_1
    "ref_identity",     # image_2
    "ref_character_2",  # image_3
    "ref_character_3",  # image_4
    "ref_character_4",  # image_5
    "ref_prop",         # image_6
    "ref_prop_2",       # image_7
    "ref_character_5",  # image_8
    "ref_character_6",  # image_9
)

# MV 自动资产图实际会使用的关键帧槽位（场景/角色/道具），道具只占首个槽位
KEYFRAME_ASSET_SLOTS = (
    "ref_scene",
    "ref_identity",
    "ref_character_2",
    "ref_character_3",
    "ref_prop",
)

# 资产图（角色定妆/场景基准/道具锚定）画布尺寸：角色竖屏全身、场景横屏、道具方屏
ASSET_SIZE = {
    "character": (1024, 1792),
    "scene": (1792, 1024),
    "prop": (1344, 1344),
}

_KEYFRAME_NEGATIVE = (
    "文字, 字幕, 水印, logo, 分屏, 多格漫画, 边框, 低清晰度, 模糊, "
    "畸形, 多余肢体, 扭曲手部, 面部崩坏"
)


def _load_template(name: str) -> dict:
    path = Path(get_settings().workflow_dir) / name
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"工作流模板缺失: {name}") from exc
    try:
        wf = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"工作流模板非法 JSON: {name}") from exc
    return copy.deepcopy(wf)


_CHARACTER_SLOTS = ("ref_identity", "ref_character_2", "ref_character_3", "ref_character_4", "ref_character_5", "ref_character_6")
_PROP_SLOTS = ("ref_prop", "ref_prop_2")


def build_keyframe_prompt(
    theme: str,
    description: str,
    slot_values: dict[str, str],
    slot_names: dict[str, str] | None = None,
) -> str:
    """拼接单段关键帧提示词（与短剧分镜图提示词逻辑对齐，plan_prompt._keyframe_prompt）。

    按实际注入槽位生成 <imageN> 职责块，并输出「任务 / 参考图职责 / 目标画面 /
    必须保持 / 输出」五段，与短剧分镜图制作口径一致。slot_values 顺序按
    KEYFRAME_SLOT_ORDER 声明，与执行器 compact_qwen_image_slots 压缩后的图序一致。
    """
    names = slot_names or {}
    active = [s for s in KEYFRAME_SLOT_ORDER if slot_values.get(s)]
    numbers = {slot: index for index, slot in enumerate(active, start=1)}

    scene_slot = "ref_scene" if "ref_scene" in numbers else None
    char_slots = [s for s in active if s in _CHARACTER_SLOTS]
    prop_slots = [s for s in active if s in _PROP_SLOTS]

    lines = [
        "任务：生成 MV 的一张完整单帧电影画面。",
    ]
    theme_text = (theme or "").strip()
    if theme_text:
        lines.append(f"整支 MV 画面风格：{theme_text}。")
    lines.append("一个镜头、一个瞬间、一个连续空间，画面铺满整个画布。")
    # 参考图职责段（<imageN> 占位，图序与生成时实际注入的参考图严格一致）
    ref_lines = ["参考图职责："]
    if scene_slot:
        n = numbers[scene_slot]
        ref_lines.append(
            f"- <image{n}>（场景基准图）：@{names.get(scene_slot) or '场景'} —— "
            "仅用作背景的空间结构、地形、植被、光线方向与色调；"
            "不要把它缩小、平铺或原样放进画面。"
        )
    for slot in char_slots:
        n = numbers[slot]
        ref_lines.append(
            f"- <image{n}>（角色定妆图）：@{names.get(slot) or '角色'} —— "
            "仅用作该角色的面部、发型、体型与服装。"
        )
    for slot in prop_slots:
        n = numbers[slot]
        ref_lines.append(
            f"- <image{n}>（道具锚定图）：@{names.get(slot) or '道具'} —— "
            "仅用作该道具的形状、颜色与材质。"
        )
    lines.extend(ref_lines)
    # 目标画面段
    lines.append(f"目标画面：在 @{names.get(scene_slot) or '场景'} 的场景中，{description}")
    # 必须保持段
    keep_items: list[str] = []
    char_names = [names.get(s) for s in char_slots if names.get(s)]
    if char_names:
        if len(char_names) == 1:
            keep_items.append(
                f"画面中只有 {char_names[0]} 一个人物；面部、发型、体型、服装"
                f"与 @{char_names[0]} 的定妆图严格一致"
            )
        else:
            joined = "、".join(char_names)
            keep_items.append(
                f"画面中的人物总数必须严格等于 {len(char_names)} 人（{joined}），"
                "不多不少；每个角色的面部、发型、体型、服装分别与其定妆图严格一致"
            )
    if scene_slot:
        keep_items.append(
            f"场景的空间结构、光线方向与色调与 @{names.get(scene_slot) or '场景'} 的基准图一致。"
            "若各参考图光线不同，以场景基准图的光线为准"
        )
    if keep_items:
        lines.append("必须保持：" + "；".join(keep_items) + "。")
    # 输出段
    lines.append(
        "输出：一张完整画面，所有内容自然连成一个整体，画面只铺满一次画布；"
        "同一个人物在画面中只出现一次，不出现分格线、边框与文字。"
    )
    return "\n".join(lines)


def build_asset_workflow(
    *,
    prompt: str,
    negative: str,
    seed: int,
    asset_type: str,
) -> tuple[dict, str]:
    """构建资产生成（角色定妆/场景基准/道具锚定）的纯文生图工作流。

    复用 T2I 模板，按资产类型注入画布尺寸；返回 (工作流, 输出节点 ID)。
    """
    width, height = ASSET_SIZE.get(asset_type, ASSET_SIZE["scene"])
    values: dict = {
        "prompt": prompt,
        "negative": negative,
        "width": width,
        "height": height,
    }
    wf = _load_template(T2I_TEMPLATE)
    injected, _snapshot = inject_params(wf, values, seed=seed)
    outputs = find_output_nodes(injected)
    node_id = outputs.get("cover")
    if not node_id:
        raise ValueError("资产图工作流缺少 $output.cover 输出标记")
    return injected, node_id


BROLL_NEGATIVE = (
    "文字, 字幕, 水印, logo, 二维码, 人物正面特写, 变形手部, 多余肢体, 模糊, 低清, 噪点"
)


def build_broll_prompt(*, visual_brief: str, script_text: str = "", aspect_ratio: str = "9:16") -> str:
    """B-roll 镜头静态插图的文生图提示词（不含人物出镜要求，避免抢主播）。"""
    brief = (visual_brief or "").strip()
    script = (script_text or "").strip()
    orientation = "竖屏" if aspect_ratio == "9:16" else ("横屏" if aspect_ratio == "16:9" else "方形")
    lines = [f"知识讲解配图，{orientation}构图：{brief}"]
    if script:
        lines.append(f"对应讲解内容（仅作语义参考，不要画成文字）：{script}")
    lines.append("无人物正面出镜、无任何文字/字幕/水印，干净简洁，光线自然，高清细节。")
    return "\n".join(lines)


def build_broll_workflow(
    *,
    visual_brief: str,
    aspect_ratio: str = "9:16",
    script_text: str = "",
    seed: int = 0,
) -> tuple[dict, str]:
    """B-roll 镜头插图：纯文生图（Qwen-Image T2I 模板），画布取母版同尺寸。"""
    width, height = digital_master_size(aspect_ratio)
    values = {
        "prompt": build_broll_prompt(
            visual_brief=visual_brief, script_text=script_text, aspect_ratio=aspect_ratio
        ),
        "negative": BROLL_NEGATIVE,
        "width": width,
        "height": height,
    }
    wf = _load_template(T2I_TEMPLATE)
    injected, _snapshot = inject_params(wf, values, seed=seed)
    node_id = find_output_nodes(injected).get("cover")
    if not node_id:
        raise ValueError("B-roll 插图工作流缺少 $output.cover 输出标记")
    return injected, node_id


def build_keyframe_workflow(
    *,
    prompt: str,
    seed: int,
    slot_values: dict[str, str],
) -> tuple[dict, str]:
    """构建可直接提交 ComfyUI 的关键帧工作流，返回 (工作流, 输出节点 ID)。

    slot_values 为 {槽位: 已上传到 ComfyUI 的参考图文件名}；槽位按
    KEYFRAME_SLOT_ORDER 声明顺序注入，剔除未提供槽位后再压缩 images.image_N。
    """
    values: dict = {
        "prompt": prompt,
        "negative": _KEYFRAME_NEGATIVE,
        "width": KEYFRAME_WIDTH,
        "height": KEYFRAME_HEIGHT,
    }
    if slot_values:
        wf = _load_template(REF_TEMPLATE)
        # 先剔除未提供的参考槽位（含占位图与连线），再压缩 images.image_N 编号，
        # 使模型收到的图序与提示词 <imageN> 编号一致（WORKFLOW.md §5）。
        wf, _pruned = prune_unbound_media_inputs(wf, slot_values)
        wf, _mappings = compact_qwen_image_slots(wf)
        values.update(slot_values)
    else:
        wf = _load_template(T2I_TEMPLATE)

    injected, _snapshot = inject_params(wf, values, seed=seed)
    outputs = find_output_nodes(injected)
    node_id = outputs.get("cover")
    if not node_id:
        raise ValueError("关键帧工作流缺少 $output.cover 输出标记")
    return injected, node_id


_REF_SLOT_KEY_RE = re.compile(r"^ref_images\.ref_image_\d+$")

# 角色槽位的中文名（build_duty_block 用）；首帧槽位由 build_duty_block 固定描述
_SEGMENT_SLOT_NAMES = {
    "ref_identity": "歌手",
    "ref_character_2": "歌手造型参考2",
    "ref_character_3": "歌手造型参考3",
}


def _segment_slot_declarations() -> list[dict]:
    """从 H3 模板解析图片槽位声明，供 reference_layout 计算静态 / 压缩图序。

    直接读模板而不是另写一份槽位表，保证 `<Picture N>` 与执行器
    `compact_reference_slots` 的 0-based 重排使用同一份声明（文档 §3.1.1）。
    槽位的物理位置在消费节点（MiniMaxH3ReferenceToVideo）的
    `ref_images.ref_image_N` 键上，LoadImage 节点自身只声明 `image` 字段，
    因此需要通过连线反查每个 LoadImage 节点占用的槽位键。
    """
    wf = _load_template(SEGMENT_TEMPLATE)
    parsed = parse_workflow(wf)
    if parsed.errors:
        raise ValueError("视频工作流标记校验失败: " + "; ".join(parsed.errors))
    slot_by_node: dict[str, str] = {}
    for node in wf.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict):
            continue
        for key, value in inputs.items():
            if not _REF_SLOT_KEY_RE.match(str(key)):
                continue
            if isinstance(value, list) and value:
                slot_by_node[str(value[0])] = str(key)
    slots = []
    for name, binding in parsed.params.items():
        key = slot_by_node.get(str(binding.node_id))
        if binding.media and key:
            slots.append({"param": name, "input_key": key})
    return slots


def picture_number(slot: str) -> int:
    """模板静态声明的 `<Picture N>` 编号（压缩前）。

    执行器生成的提示词用逻辑编号（首帧固定 <Picture 1>）；提交前需换成模板声明
    编号再由 `build_segment_workflow` 重排回压缩后的连续编号，否则
    `remap_picture_refs` 会把引用未注入槽位的整行删掉。
    """
    numbers = reference_layout.static_numbers(_segment_slot_declarations())
    if slot not in numbers:
        raise ValueError(f"工作流模板未声明图片槽位: {slot}")
    return int(numbers[slot])


def build_segment_prompt(
    theme: str,
    description: str,
    active_slots: list[str],
    character_names: list[str] | None = None,
) -> str:
    """拼接单段视频提示词；图序取自模板声明，压缩后由执行器统一重写。

    active_slots 是本次确实会注入的槽位（首帧 + 已上传的形象参考图）。
    ref_prev_frame 永不注入，保证段与段之间是跳切（文档 §3.1.1）。

    character_names 为本任务已定妆的角色名。H3 在长镜头运动过程中会自行「补」
    出路人/背景人影（实测第 2 段凭空多出一个白裙女性、男主跑出画面），
    因此提示词里显式锁死人物总数。
    """
    numbers = reference_layout.static_numbers(_segment_slot_declarations())
    active = {slot: numbers[slot] for slot in active_slots if slot in numbers}
    lines: list[str] = []
    theme_text = (theme or "").strip()
    if theme_text:
        lines.append(f"画面风格：{theme_text}")
    lines.extend(
        [
            f"本段画面：{description}",
            "要求：16:9 横向电影画面，单一连续镜头，画面中不出现文字、字幕、水印或 logo；"
            "本段是独立镜头，与前后镜头为跳切关系，不要延续上一镜的机位、构图或场景。",
        ]
    )
    names = [name for name in (character_names or []) if name]
    if names:
        lines.append(
            f"人物约束：画面中人物总数必须严格等于 {len(names)} 人（{'、'.join(names)}），"
            "全程只保留本段画面描述中出现的角色；不得出现路人、背景行人、围观者、"
            "倒影或任何额外人影，描述与参考图之外的人物一律不生成；"
            "角色一旦入画必须留在画面内，不得中途跑出画外。"
        )
    # 角色槽位名用本任务真实角色名，避免与人数约束里的名字不一致（模板默认名是短剧的「歌手」）
    slot_names = dict(_SEGMENT_SLOT_NAMES)
    for slot, name in zip(REFERENCE_SLOTS, names):
        slot_names[slot] = name
    block = reference_layout.build_duty_block(active, slot_names, "picture")
    if block:
        lines += [""] + block
    return "\n".join(lines)


# 数字人口播母版画布：按输出画幅出图（只决定母版构图比例，与 H3 视频段尺寸分离）
DIGITAL_MASTER_SIZES = {
    "16:9": (1792, 1024),
    "9:16": (1024, 1792),
    "1:1": (1344, 1344),
}

_DIGITAL_MASTER_SCENE_DUTY = (
    "仅用作背景的空间结构、光线方向与色调；不要把它缩小、平铺或原样贴进画面；"
    "不要把场景图里的其他人物带进画面。"
)
_DIGITAL_MASTER_PORTRAIT_DUTY = "仅用作该人物的面部、五官、发型、体型与服装。"


def digital_master_size(aspect_ratio: str) -> tuple[int, int]:
    """画幅 → 母版画布尺寸；非法画幅直接报错，不回落默认值。"""
    try:
        return DIGITAL_MASTER_SIZES[aspect_ratio]
    except KeyError as exc:
        raise ValueError(f"不支持的画幅: {aspect_ratio}") from exc


def build_digital_master_prompt(*, has_scene: bool, aspect_ratio: str, appearance: str = "") -> str:
    """母版提示词：显式声明每张参考图的职责与画幅。

    编号用模板声明序（场景 image_1、人物 image_2）；未提供场景时由
    `remap_image_tags` 按压缩结果把 <image2> 重写为 <image1>。
    appearance 为数字人档案的外观描述快照（可选）；与人物图冲突时以人物图为准。
    """
    portrait_no = 2
    lines = [
        "任务：生成数字人口播的母版画面——把人物与场景合成一张可直接驱动口型的完整画面。",
        "参考图职责：",
    ]
    if has_scene:
        lines.append(f"- <image1>（场景图）：{_DIGITAL_MASTER_SCENE_DUTY}")
    lines.append(f"- <image{portrait_no}>（人物图）：{_DIGITAL_MASTER_PORTRAIT_DUTY}")
    appearance_text = (appearance or "").strip()
    if appearance_text:
        lines.append(
            f"人物外观补充：{appearance_text}；与 <image{portrait_no}> 的人物图保持一致，"
            "如与人物图冲突以人物图为准。"
        )
    lines.append(
        "目标画面：人物自然置身场景中，正面或轻微侧身看向镜头，中近景，上半身完整，"
        f"头顶预留自然空间，嘴部自然闭合，柔和均匀光线，构图严格适配 {aspect_ratio} 画幅。"
    )
    keep = (
        "必须保持：画面中只有一个人物；面部、五官、发型、体型、服装与 "
        f"<image{portrait_no}> 的人物图严格一致"
    )
    if has_scene:
        keep += (
            "；场景的空间结构、光线方向与色调与 <image1> 的场景图一致，"
            "若各参考图光线不同，以场景图为准"
        )
    lines.append(keep + "。")
    lines.append(
        "输出：一张完整画面，所有内容自然连成一个整体，画面只铺满一次画布；"
        "不出现分格线、边框、文字、字幕与水印。"
    )
    return "\n".join(lines)


def build_digital_master_workflow(
    *,
    portrait_name: str,
    scene_name: str | None = None,
    aspect_ratio: str = "16:9",
    prompt: str | None = None,
    appearance: str = "",
    seed: int = 0,
) -> tuple[dict, str]:
    """数字人口播母版（人物 + 可选场景融合）工作流，画布按 aspect_ratio 决定。

    portrait_name / scene_name 为已上传到 ComfyUI 的图片文件名。
    槽位按模板声明顺序注入（场景 image_1、人物 image_2），剔除未提供槽位后再压缩
    images.image_N，提示词里的 <imageN> 用同一映射重写。
    """
    width, height = digital_master_size(aspect_ratio)
    slots: dict[str, str] = {}
    if scene_name:
        slots["ref_scene"] = scene_name
    slots["ref_identity"] = portrait_name
    text = prompt or build_digital_master_prompt(
        has_scene=bool(scene_name), aspect_ratio=aspect_ratio, appearance=appearance
    )
    wf = _load_template(REF_TEMPLATE)
    wf, _pruned = prune_unbound_media_inputs(wf, slots)
    wf, mappings = compact_qwen_image_slots(wf)
    text, _dropped = remap_image_tags(text, mappings)
    injected, _snapshot = inject_params(
        wf,
        {
            "prompt": text,
            "negative": _KEYFRAME_NEGATIVE,
            "width": width,
            "height": height,
            **slots,
        },
        seed=seed,
    )
    node_id = find_output_nodes(injected).get("cover")
    if not node_id:
        raise ValueError("数字人口播母版工作流缺少 $output.cover 输出标记")
    return injected, node_id


def build_digital_keyframe_workflow(
    *, reference_name: str, seed: int, aspect_ratio: str
) -> tuple[dict, str]:
    """历史入口：单人物参考生成数字人口播母版（等价于无场景的母版工作流）。"""
    return build_digital_master_workflow(
        portrait_name=reference_name,
        scene_name=None,
        aspect_ratio=aspect_ratio,
        seed=seed,
    )


def build_digital_segment_prompt(
    *, appearance: str = "", expression_style: str = "natural", is_last_segment: bool = False
) -> str:
    """数字人口播分段视频提示词（H3 Ref2VA，含首帧照片 + 音频）。

    appearance 为数字人档案外观描述快照（可选），用于在分段生成时锁定外观。
    """
    prompt = (
        "数字人口播。<Picture 2> 是唯一人物参考，严格保持身份、服装、发型与构图。"
        "人物自然看向镜头，根据 <Audio 1> 精确同步嘴型，表情自然，头部与肩部动作轻微稳定，"
        "不新增人物，不切换场景，不生成字幕。"
    )
    appearance_text = (appearance or "").strip()
    if appearance_text:
        prompt += (
            f"人物外观固定：{appearance_text}；与参考画面保持一致，"
            "不得改动发型、服装与配饰，冲突时以参考画面为准。"
        )
    expression_prompts = {
        "smile": "整体表情亲切自然，结尾自然微笑。",
        "surprise_smile": "讲述惊讶、流泪等出人意料的内容时短暂流露惊讶，随后恢复自然。",
    }
    prompt += expression_prompts.get(expression_style, "表情自然，跟随口播内容轻微变化。")
    if is_last_segment:
        prompt += "本段结尾自然微笑。"
    prompt += "<lang>Chinese</lang>"
    return prompt


def build_segment_workflow(
    *,
    prompt: str,
    seed: int,
    target_frames: int,
    keyframe_name: str,
    reference_names: list[str],
    audio_name: str | None = None,
    width: int | None = None,
    height: int | None = None,
    template: str | None = None,
) -> tuple[dict, str, str]:
    """构建单个视频段的 H3 Ref2VA 工作流。

    keyframe_name / reference_names 为已上传到 ComfyUI 的图片文件名；
    template 缺省用默认 8 步 Turbo 二采模板；
    返回 (工作流, 输出节点 ID, 压缩重写后的提示词)。
    """
    if len(reference_names) > MAX_REFERENCE_IMAGES:
        raise ValueError("形象参考图超过 3 张")
    slot_values: dict = {"ref_image": keyframe_name}
    slot_values.update(dict(zip(REFERENCE_SLOTS, reference_names)))
    if audio_name:
        slot_values["ref_audio_0"] = audio_name

    prompt = re.sub(r"\((?:happy|sad|angry|fearful|disgusted|surprised|neutral)\)", "", prompt)
    prompt = re.sub(r"<lang>[^<]+</lang>", "<lang>Chinese</lang>", prompt, flags=re.IGNORECASE)
    wf = _load_template(template or SEGMENT_TEMPLATE)
    # 剔除未注入的槽位（prev_frame / prop / character_4..6 / 音频）→ 0..N-1 压缩
    wf, _pruned = prune_unbound_media_inputs(wf, slot_values)
    wf, mappings = compact_reference_slots(wf)
    # 提示词里的 <Picture N> 按同一映射重排，删掉被剔除槽位的整行描述
    final_prompt, _dropped, _removed = remap_picture_refs(prompt, mappings)

    values = {
        "prompt": final_prompt,
        "length": int(target_frames),
        "width": int(width or SEGMENT_WIDTH),
        "height": int(height or SEGMENT_HEIGHT),
        **slot_values,
    }
    injected, _snapshot = inject_params(wf, values, seed=seed)
    node_id = find_output_nodes(injected).get("clip")
    if not node_id:
        raise ValueError("视频工作流缺少 $output.clip 输出标记")
    return injected, node_id, final_prompt
