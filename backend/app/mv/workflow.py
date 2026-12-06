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
from app.services import reference_layout
from app.services.workflow_inject import (
    compact_qwen_image_slots,
    compact_reference_slots,
    find_output_nodes,
    inject_params,
    parse_workflow,
    prune_unbound_media_inputs,
    remap_picture_refs,
)

T2I_TEMPLATE = "wf_image_t2i_qwen21_turbo.json"
REF_TEMPLATE = "wf_image_ref_qwen21_multi.json"

# 分段视频复用现成 H3 Ref2VA 模板，运行时注入 length（15s=362 / 尾部 124）
SEGMENT_TEMPLATE = "wf_video_h3_ref2va_quality_10s.json"
SEGMENT_WIDTH = 1312
SEGMENT_HEIGHT = 736

# MV 画面为 16:9 横构图
KEYFRAME_WIDTH = 1280
KEYFRAME_HEIGHT = 720
MAX_REFERENCE_IMAGES = 3

# 与多参考模板声明顺序一致；参考图数量不足时后续槽位会被剔除并压缩
REFERENCE_SLOTS = ("ref_identity", "ref_character_2", "ref_character_3")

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


def build_keyframe_prompt(theme: str, description: str, reference_count: int) -> str:
    """拼接单段关键帧提示词；参考图存在时按压缩后的图序引用。"""
    lines = [
        f"画面主题：{theme}",
        f"本段画面：{description}",
        "要求：16:9 横向电影画面，单一完整构图，画面中不出现文字、字幕、水印或 logo；"
        "与同一支 MV 的其他镜头保持统一的色调、质感与美术风格，不要直接复现参考图的背景。",
    ]
    if reference_count > 0:
        tags = "、".join(f"<image{i}>" for i in range(1, reference_count + 1))
        lines.append(
            f"人物形象以 {tags} 为参考，保持面部特征、发型、服装、体型与配饰一致，"
            "禁止替换为其他人物。"
        )
    return "\n".join(lines)


def build_keyframe_workflow(
    *,
    prompt: str,
    seed: int,
    reference_names: list[str],
) -> tuple[dict, str]:
    """构建可直接提交 ComfyUI 的关键帧工作流，返回 (工作流, 输出节点 ID)。

    reference_names 为已上传到 ComfyUI 的参考图文件名，顺序即参考图顺序。
    """
    # 标记名是 `$negative.negative_prompt`，参数名为 negative（WORKFLOW.md §2）
    values: dict = {
        "prompt": prompt,
        "negative": _KEYFRAME_NEGATIVE,
        "width": KEYFRAME_WIDTH,
        "height": KEYFRAME_HEIGHT,
    }
    if reference_names:
        wf = _load_template(REF_TEMPLATE)
        slot_values = dict(zip(REFERENCE_SLOTS, reference_names))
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


def build_segment_prompt(theme: str, description: str, active_slots: list[str]) -> str:
    """拼接单段视频提示词；图序取自模板声明，压缩后由执行器统一重写。

    active_slots 是本次确实会注入的槽位（首帧 + 已上传的形象参考图）。
    ref_prev_frame 永不注入，保证段与段之间是跳切（文档 §3.1.1）。
    """
    numbers = reference_layout.static_numbers(_segment_slot_declarations())
    active = {slot: numbers[slot] for slot in active_slots if slot in numbers}
    lines = [
        f"画面主题：{theme}",
        f"本段画面：{description}",
        "要求：16:9 横向电影画面，单一连续镜头，画面中不出现文字、字幕、水印或 logo；"
        "本段是独立镜头，与前后镜头为跳切关系，不要延续上一镜的机位、构图或场景。",
    ]
    block = reference_layout.build_duty_block(active, _SEGMENT_SLOT_NAMES, "picture")
    if block:
        lines += [""] + block
    return "\n".join(lines)


def build_segment_workflow(
    *,
    prompt: str,
    seed: int,
    target_frames: int,
    keyframe_name: str,
    reference_names: list[str],
) -> tuple[dict, str, str]:
    """构建单个视频段的 H3 Ref2VA 工作流。

    keyframe_name / reference_names 为已上传到 ComfyUI 的图片文件名；
    返回 (工作流, 输出节点 ID, 压缩重写后的提示词)。
    """
    if len(reference_names) > MAX_REFERENCE_IMAGES:
        raise ValueError("形象参考图超过 3 张")
    slot_values: dict = {"ref_image": keyframe_name}
    slot_values.update(dict(zip(REFERENCE_SLOTS, reference_names)))

    wf = _load_template(SEGMENT_TEMPLATE)
    # 剔除未注入的槽位（prev_frame / prop / character_4..6 / 音频）→ 0..N-1 压缩
    wf, _pruned = prune_unbound_media_inputs(wf, slot_values)
    wf, mappings = compact_reference_slots(wf)
    # 提示词里的 <Picture N> 按同一映射重排，删掉被剔除槽位的整行描述
    final_prompt, _dropped, _removed = remap_picture_refs(prompt, mappings)

    values = {
        "prompt": final_prompt,
        "length": int(target_frames),
        "width": SEGMENT_WIDTH,
        "height": SEGMENT_HEIGHT,
        **slot_values,
    }
    injected, _snapshot = inject_params(wf, values, seed=seed)
    node_id = find_output_nodes(injected).get("clip")
    if not node_id:
        raise ValueError("视频工作流缺少 $output.clip 输出标记")
    return injected, node_id, final_prompt
