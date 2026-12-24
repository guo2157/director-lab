"""唱歌提示词结构化构建（P1）回归。

锁定 singing.build_singing_prompt / singing_prompt_fields 的固定字段、
<Picture 1> / <Audio 1> 引用口径、音频参考语义与歌词「估算上下文」标注；
同时锁定 performance_prompt 旧接口不变（api.py 既有调用继续可用）。
"""
import pytest

from app.mv import singing


def _item(**overrides):
    item = {
        "section": "副歌",
        "energy": 0.42,
        "pause_before": True,
        "lyric_text": "第一句歌词",
    }
    item.update(overrides)
    return item


def test_fields_cover_all_required_sections():
    fields = singing.singing_prompt_fields(
        style="pop", mood="happy", motion="moderate", item=_item(), bpm=118
    )
    assert set(fields) == {
        "task",
        "subject_definition",
        "audio_reference",
        "scene_and_framing",
        "singing_performance",
        "emotion_and_energy",
        "lyric_context",
        "motion_constraints",
        "continuity_constraints",
        "negative_constraints",
    }
    assert "<Picture 1>" in fields["subject_definition"]
    assert "<Audio 1>" in fields["audio_reference"]
    assert "3/4" in fields["scene_and_framing"] and "嘴部完整可见" in fields["scene_and_framing"]
    # 乐段 / BPM 只写成估算，不伪装成逐字时间轴
    assert "副歌" in fields["emotion_and_energy"] and "118 BPM" in fields["emotion_and_energy"]
    assert "（估算）" in fields["emotion_and_energy"]
    assert "换气" in fields["emotion_and_energy"]
    assert "估算" in fields["lyric_context"] and "不是逐字时间轴" in fields["lyric_context"]
    assert "不新增人物" in fields["negative_constraints"]
    assert "字幕" in fields["negative_constraints"]


def test_prompt_joins_fields_in_fixed_order_and_never_mentions_other_pictures():
    prompt = singing.build_singing_prompt(
        style="rock", mood="passionate", motion="large", item=_item(), bpm=140
    )
    positions = [prompt.index(fields) for fields in (
        "任务：", "人物定义：", "音频参考：", "镜头构图：", "演唱表演：",
        "情绪与能量：", "歌词上下文", "动作约束：", "连续性：", "禁止：",
    )]
    assert positions == sorted(positions)
    # 单图 + 单段音频路线：不得引用 <Picture 2..> / <Audio 2..>
    for marker in ("<Picture 2>", "<Picture 3>", "<Audio 2>", "<Audio 3>"):
        assert marker not in prompt
    # 风格 / 情绪 / 动作幅度文案真实生效
    assert singing._STYLE_PROMPTS["rock"] in prompt
    assert singing._MOOD_PROMPTS["passionate"] in prompt
    assert singing._MOTION_PROMPTS["large"] in prompt


def test_lyrics_absent_does_not_fabricate_timeline():
    fields = singing.singing_prompt_fields(
        style="folk", mood="gentle", motion="subtle",
        item=_item(lyric_text="", pause_before=False), bpm=0,
    )
    assert "lyric_context" not in fields
    assert "BPM" not in fields["emotion_and_energy"]
    assert "换气再进入" not in fields["emotion_and_energy"]


@pytest.mark.parametrize(
    "role,expect",
    [
        ("reference", "不整段复刻"),
        ("fully_copy", "完整使用"),
        ("partially_copy", "部分时间线"),
        ("weak_reference", "大致相似度"),
    ],
)
def test_audio_role_semantics_selectable(role, expect):
    fields = singing.singing_prompt_fields(
        style="pop", mood="happy", motion="moderate", item=_item(), bpm=100, audio_role=role
    )
    assert expect in fields["audio_reference"]
    assert "<Audio 1>" in fields["audio_reference"]


def test_default_audio_role_is_reference():
    fields = singing.singing_prompt_fields(
        style="pop", mood="happy", motion="moderate", item=_item(), bpm=100
    )
    assert singing.AUDIO_ROLES["reference"] in fields["audio_reference"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"style": "jazz"},
        {"mood": "angry"},
        {"motion": "extreme"},
        {"audio_role": "copy_whatever"},
    ],
)
def test_invalid_options_raise_value_error(kwargs):
    params = {"style": "pop", "mood": "happy", "motion": "moderate", "item": _item(), "bpm": 100}
    params.update(kwargs)
    with pytest.raises(ValueError):
        singing.singing_prompt_fields(**params)


def test_character_name_used_in_subject_definition():
    fields = singing.singing_prompt_fields(
        style="pop", mood="happy", motion="moderate", item=_item(), bpm=100, character_name="林夏"
    )
    assert "林夏" in fields["subject_definition"]


def test_performance_hint_and_theme_roundtrip():
    fields = singing.singing_prompt_fields(
        style="rock", mood="passionate", motion="large", item=_item(), bpm=0,
        performance_hint="歌曲结构为副歌，约 120 BPM",
    )
    assert "乐段与表演提示（估算）" in fields["performance_hint"]
    assert "副歌" in fields["performance_hint"]
    without_hint = singing.singing_prompt_fields(
        style="rock", mood="passionate", motion="large", item=_item(), bpm=0
    )
    assert "performance_hint" not in without_hint

    theme = singing.singing_theme("rock", "passionate", "large")
    assert theme == "唱歌视频｜rock｜passionate｜large"
    assert singing.parse_singing_theme(theme) == ("rock", "passionate", "large")
    # 旧任务 / 非法 theme 回落默认值，不抛异常
    assert singing.parse_singing_theme("唱歌视频") == ("pop", "gentle", "subtle")
    assert singing.parse_singing_theme(singing.singing_theme("jazz", "x", "y")) == ("pop", "gentle", "subtle")


def test_performance_prompt_unchanged_for_existing_callers():
    item = _item()
    prompt = singing.performance_prompt(style="pop", mood="happy", motion="large", item=item, bpm=120)
    assert "120 BPM" in prompt
    assert "同一人物、同一服装和同一场景" in prompt
    assert singing._STYLE_PROMPTS["pop"] in prompt


def test_task_orientation_follows_aspect_ratio():
    # 默认 16:9 保持旧文案；9:16/1:1 不得再写「16:9 横向」（真实 9:16 样片曾踩到）
    base = singing.singing_prompt_fields(style="pop", mood="gentle", motion="subtle", item=_item(), bpm=0)
    assert base["task"] == "任务：生成一段16:9 横向的唱歌视频镜头。"
    portrait = singing.singing_prompt_fields(
        style="pop", mood="gentle", motion="subtle", item=_item(), bpm=0, aspect_ratio="9:16"
    )
    assert portrait["task"] == "任务：生成一段9:16 竖屏的唱歌视频镜头。"
    assert "16:9" not in portrait["task"]
    square = singing.singing_prompt_fields(
        style="pop", mood="gentle", motion="subtle", item=_item(), bpm=0, aspect_ratio="1:1"
    )
    assert "1:1 方形" in square["task"]
    odd = singing.singing_prompt_fields(
        style="pop", mood="gentle", motion="subtle", item=_item(), bpm=0, aspect_ratio="4:3"
    )
    assert odd["task"] == "任务：生成一段4:3 画幅的唱歌视频镜头。"
    built = singing.build_singing_prompt(
        style="pop", mood="gentle", motion="subtle", item=_item(), bpm=0, aspect_ratio="9:16"
    )
    assert "9:16 竖屏" in built and "16:9" not in built
