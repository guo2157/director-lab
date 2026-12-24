"""P0：数字人母版工作流必须按选择画幅出图，且图片槽位与提示词 <imageN> 一一对应。

现状缺陷（重构前）：
- 双图融合走通用 MV 关键帧路径（`build_keyframe_workflow`），画布固定 1792×1024，
  9:16 / 1:1 仍出横屏母版；
- `build_digital_keyframe_workflow` 把 negative 写进 `negative_prompt` 键，
  而模板声明的是 `$negative.negative_prompt`（参数名 `negative`），负向词从未注入。
"""
from __future__ import annotations

import pytest

from app.mv.workflow import (
    DIGITAL_MASTER_SIZES,
    build_digital_keyframe_workflow,
    build_digital_master_workflow,
    build_digital_segment_prompt,
    digital_master_size,
)


def _node(wf: dict, class_type: str) -> dict:
    return next(n for n in wf.values() if n.get("class_type") == class_type)


def _load_image_names(wf: dict) -> list[str]:
    return [
        n["inputs"]["image"]
        for n in wf.values()
        if n.get("class_type") == "LoadImage"
    ]


@pytest.mark.parametrize(
    "ratio,expected",
    [("16:9", (1792, 1024)), ("9:16", (1024, 1792)), ("1:1", (1344, 1344))],
)
def test_master_workflow_injects_aspect_canvas(ratio: str, expected: tuple[int, int]):
    wf, out = build_digital_master_workflow(
        portrait_name="person.png", scene_name="scene.png", aspect_ratio=ratio, seed=11
    )
    latent = _node(wf, "EmptyLatentImage")["inputs"]
    assert (latent["width"], latent["height"]) == expected
    assert out == "12"
    assert digital_master_size(ratio) == expected
    assert DIGITAL_MASTER_SIZES[ratio] == expected


def test_master_workflow_keeps_scene_and_portrait_slots_in_declaration_order():
    wf, _ = build_digital_master_workflow(
        portrait_name="person.png", scene_name="scene.png", aspect_ratio="9:16", seed=3
    )
    # 模板声明顺序：场景 image_1、人物 image_2；压缩后图序不变
    assert _load_image_names(wf) == ["scene.png", "person.png"]
    text_node = _node(wf, "TextEncodeQwenImage21")["inputs"]
    assert "<image1>" in text_node["prompt"] and "<image2>" in text_node["prompt"]
    assert "场景" in text_node["prompt"] and "人物" in text_node["prompt"]
    # 负向词必须真的写进 negative_prompt（旧实现写成参数名 negative_prompt，被静默丢弃）
    assert text_node["negative_prompt"]
    assert "文字" in text_node["negative_prompt"]
    # 9:16 画幅在提示词里显式声明，避免模型自己改构图
    assert "9:16" in text_node["prompt"]


def test_master_workflow_single_portrait_uses_image1_only():
    wf, _ = build_digital_master_workflow(
        portrait_name="person.png", scene_name=None, aspect_ratio="1:1", seed=5
    )
    assert _load_image_names(wf) == ["person.png"]
    prompt = _node(wf, "TextEncodeQwenImage21")["inputs"]["prompt"]
    assert "<image1>" in prompt and "<image2>" not in prompt
    assert "场景图" not in prompt


def test_master_workflow_injects_avatar_appearance():
    wf, _ = build_digital_master_workflow(
        portrait_name="person.png",
        scene_name="scene.png",
        aspect_ratio="9:16",
        seed=7,
        appearance="短发、米色针织衫",
    )
    prompt = _node(wf, "TextEncodeQwenImage21")["inputs"]["prompt"]
    assert "短发、米色针织衫" in prompt
    assert "以人物图为准" in prompt

    # 留空时不追加外观约束，旧行为不变
    plain, _ = build_digital_master_workflow(
        portrait_name="person.png", scene_name="scene.png", aspect_ratio="9:16", seed=7
    )
    assert "人物外观补充" not in _node(plain, "TextEncodeQwenImage21")["inputs"]["prompt"]


def test_digital_segment_prompt_locks_avatar_appearance():
    base = build_digital_segment_prompt(expression_style="natural")
    assert "人物外观固定" not in base
    assert "<lang>Chinese</lang>" in base

    prompt = build_digital_segment_prompt(
        appearance="短发、米色针织衫",
        expression_style="smile",
        is_last_segment=True,
    )
    assert "人物外观固定：短发、米色针织衫" in prompt
    assert "以参考画面为准" in prompt
    assert "整体表情亲切自然，结尾自然微笑。" in prompt
    assert "本段结尾自然微笑。" in prompt


def test_master_workflow_rejects_unknown_aspect_ratio():
    with pytest.raises(ValueError):
        build_digital_master_workflow(
            portrait_name="person.png", scene_name=None, aspect_ratio="21:9", seed=1
        )
    with pytest.raises(ValueError):
        digital_master_size("4:3")


def test_legacy_digital_keyframe_workflow_is_single_portrait_master():
    wf, out = build_digital_keyframe_workflow(
        reference_name="person.png", seed=5, aspect_ratio="9:16"
    )
    assert out
    assert _load_image_names(wf) == ["person.png"]
    latent = _node(wf, "EmptyLatentImage")["inputs"]
    assert (latent["width"], latent["height"]) == (1024, 1792)
    assert _node(wf, "TextEncodeQwenImage21")["inputs"]["negative_prompt"]


def test_ensure_image_size_normalizes_mismatched_canvas():
    """母版尺寸与目标画布不一致时必须归一化，不允许静默进 H3。"""
    import io

    from PIL import Image

    from app.mv.media import ensure_image_size

    buf = io.BytesIO()
    Image.new("RGB", (1024, 1792), color=(30, 40, 50)).save(buf, format="PNG")
    same = buf.getvalue()
    content, changed = ensure_image_size(same, 1024, 1792)
    assert changed is False and content == same

    buf = io.BytesIO()
    Image.new("RGB", (1792, 1024), color=(30, 40, 50)).save(buf, format="PNG")
    content, changed = ensure_image_size(buf.getvalue(), 1024, 1792)
    assert changed is True
    with Image.open(io.BytesIO(content)) as image:
        assert image.size == (1024, 1792)

    with pytest.raises(ValueError):
        ensure_image_size(b"not an image", 1024, 1792)
