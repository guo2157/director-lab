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


def test_default_audio_role_is_fully_copy():
    fields = singing.singing_prompt_fields(
        style="pop", mood="happy", motion="moderate", item=_item(), bpm=100
    )
    assert singing.AUDIO_ROLES["fully_copy"] in fields["audio_reference"]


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


def test_vocal_prompt_requires_lip_sync():
    fields = singing.singing_prompt_fields(
        style="pop", mood="happy", motion="moderate", item=_item(), bpm=100, has_vocal=True
    )
    assert "逐字对应口型" in fields["audio_reference"]
    assert "本段包含人声演唱" in fields["singing_performance"]
    assert "闭唇" not in fields["singing_performance"]
    assert "禁止张嘴演唱" not in fields["negative_constraints"]


def test_instrumental_prompt_forbids_opening_mouth():
    fields = singing.singing_prompt_fields(
        style="pop", mood="happy", motion="moderate", item=_item(lyric_text=""), bpm=100, has_vocal=False
    )
    assert "没有人声演唱" in fields["audio_reference"]
    assert "闭唇" in fields["singing_performance"]
    assert "禁止出现唱歌口型" in fields["singing_performance"]
    assert "禁止张嘴演唱" in fields["negative_constraints"]
    assert "lyric_context" not in fields


def test_vocal_segment_without_explicit_has_vocal_falls_back_to_lyric_text():
    fields = singing.singing_prompt_fields(
        style="pop", mood="happy", motion="moderate", item=_item(lyric_text="第一句"), bpm=100
    )
    assert "逐字对应口型" in fields["audio_reference"]
    assert "lyric_context" in fields


def test_analyze_song_marks_has_vocal_from_lrc_ranges(tmp_path):
    import subprocess

    from app.mv import singing

    source = tmp_path / "song.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:duration=20",
         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(source)],
        check=True, capture_output=True,
    )
    plan = [
        {"seq": 1, "start_ms": 0, "end_ms": 10000, "target_frames": 243},
        {"seq": 2, "start_ms": 10000, "end_ms": 20000, "target_frames": 243},
    ]
    refined, analysis = singing.build_singing_plan(source, plan, "[00:12.00]第二句歌词", adaptive=False)
    assert analysis["lyric_alignment"] == "estimated"
    assert refined[0]["has_vocal"] is False
    assert refined[1]["has_vocal"] is True
    assert refined[0]["lyric_text"] == ""
    assert "第二句歌词" in refined[1]["lyric_text"]


def test_prelude_performance_prompt_never_mentions_lip_sync():
    prelude = singing.performance_prompt(
        style="pop", mood="gentle", motion="subtle",
        item={"section": "主歌", "energy": 0.1, "has_vocal": False, "pause_before": False, "lyric_text": ""},
        bpm=120,
    )
    assert "伴奏段落" in prelude
    assert "换气再进入演唱" not in prelude


def test_analyze_song_vocal_ranges_from_lrc_only_marks_later_segments():
    from app.mv import singing

    plan = [
        {"seq": 1, "start_ms": 0, "end_ms": 10000, "target_frames": 243},
        {"seq": 2, "start_ms": 10000, "end_ms": 20000, "target_frames": 243},
    ]
    lyrics = "[00:12.00]第二句歌词\n[00:16.00]第三句歌词"
    vocal = singing.parse_lrc_captions(lyrics, 20000)
    assert [c["start_ms"] for c in vocal] == [12000, 16000]
    assert any(c["start_ms"] < 10000 for c in vocal) is False
    assert any(c["start_ms"] >= 10000 for c in vocal) is True


def test_parse_lrc_captions_vocal_detection_excludes_prelude_segment():
    from app.mv import singing

    captions = singing.parse_lrc_captions("[00:12.00]第一句", 20000)
    prelude = {"start_ms": 0, "end_ms": 10000}
    vocal_segment = {"start_ms": 10000, "end_ms": 20000}
    def overlaps(item):
        return any(c["start_ms"] < item["end_ms"] and c["end_ms"] > item["start_ms"] for c in captions)
    assert overlaps(prelude) is False
    assert overlaps(vocal_segment) is True
