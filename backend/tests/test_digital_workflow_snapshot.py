"""数字人口播重构 Phase 0：基线快照测试（只读，不改行为）。

固化三件事实，后续 Phase 1 改动若把它们带偏，测试会直接报出差异：
1. 三个 Qwen3-TTS 工作流模板实际声明的参数（capabilities 的唯一事实来源）；
2. H3 Ref2VA 模板的图片槽位声明顺序（<Picture N> 编号权威）；
3. Qwen-Image 多参考模板的槽位压缩结果（<imageN> 编号权威）。

同时记录双图融合路径当前的真实画幅行为：Phase 1 修复后此处断言会更新为
按 aspect_ratio 注入 width/height（见 test_digital_master_workflow.py）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.mv import workflow as mv_workflow
from app.services.workflow_inject import compact_qwen_image_slots, parse_workflow

WORKFLOW_DIR = Path(get_settings().workflow_dir)

# 三个 TTS 模板实际用 $tts_* 标记声明的参数（模板里手写的 <param> 占位符不算）。
TTS_DECLARED_PARAMS = {
    "wf_tts_qwen3_custom_voice.json": {"tts_text", "tts_voice", "tts_lang", "tts_emotion", "seed"},
    "wf_tts_qwen3_voice_clone.json": {"tts_voice_ref", "tts_text", "tts_ref_text", "tts_lang", "seed"},
    "wf_tts_qwen3_voice_design.json": {"tts_text", "tts_design_prompt", "tts_lang", "seed"},
}


@pytest.mark.parametrize("filename,expected", sorted(TTS_DECLARED_PARAMS.items()))
def test_tts_workflow_declared_params_snapshot(filename: str, expected: set[str]):
    definition = json.loads((WORKFLOW_DIR / filename).read_text(encoding="utf-8"))
    parsed = parse_workflow(definition)
    assert not parsed.errors, parsed.errors
    assert set(parsed.params) == expected


def test_custom_voice_workflow_has_no_native_speed_param():
    """默认 CustomVoice 模板没有 $tts_speed：独立语速不能对外声称已生效。"""
    definition = json.loads(
        (WORKFLOW_DIR / "wf_tts_qwen3_custom_voice.json").read_text(encoding="utf-8")
    )
    parsed = parse_workflow(definition)
    assert "tts_speed" not in parsed.params
    # 语速只能通过 instruct 文本（$tts_emotion）间接表达
    assert "tts_emotion" in parsed.params


def test_h3_reference_slot_declaration_order_snapshot():
    """H3 图片槽位顺序是 <Picture N> 编号的唯一权威，禁止调整。"""
    slots = [item["param"] for item in mv_workflow._segment_slot_declarations()]
    assert slots == [
        "ref_prev_frame",
        "ref_image",
        "ref_identity",
        "ref_character_2",
        "ref_prop",
        "ref_character_3",
        "ref_character_4",
        "ref_character_5",
        "ref_character_6",
    ]
    assert "ref_audio_0" not in slots  # 音频槽位不是图片槽位


def test_qwen_multi_reference_slot_compaction_snapshot():
    """双图（场景 + 人物）压缩后：场景=image_1、人物=image_2，与提示词 <imageN> 一致。"""
    definition = json.loads(
        (WORKFLOW_DIR / "wf_image_ref_qwen21_multi.json").read_text(encoding="utf-8")
    )
    parsed = parse_workflow(definition)
    assert {"ref_scene", "ref_identity"} <= set(parsed.params)
    from app.services.workflow_inject import prune_unbound_media_inputs

    pruned, _ = prune_unbound_media_inputs(
        definition, {"ref_scene": "scene.png", "ref_identity": "person.png"}
    )
    _wf, mappings = compact_qwen_image_slots(pruned)
    # mappings = {节点 id: {旧序号: 新序号}}；双图压缩后 1→1、2→2
    assert list(mappings.values()) == [{1: 1, 2: 2}]
