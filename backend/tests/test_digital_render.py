"""时间线装配（Phase 4）：分镜 + 主播片段 + B-roll 图 + 标题卡 + 字幕 → 成片。

全部用真实 ffmpeg 小尺寸短片验证时长/音轨/像素变化，不 mock。
"""
from __future__ import annotations

import subprocess

import pytest
from PIL import Image

from app.mv import digital_render, timeline
from app.mv import media as mv_media


def _png(path, color=(20, 40, 60), size=(320, 240)):
    Image.new("RGB", size, color=color).save(path)
    return path


def _silent_video(path, seconds, color=(120, 40, 40)):
    still = _png(path.with_suffix(".png"), color=color)
    timeline.compose_kenburns_clip(still, path, duration_ms=int(seconds * 1000), width=320, height=240)
    return path


def _wav(path, seconds):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "pcm_s16le", str(path)],
        check=True, capture_output=True, timeout=60,
    )
    return path


def _shots():
    return [
        {"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 2000,
         "script_text": "开场", "caption_text": "开场"},
        {"seq": 2, "shot_type": "broll_image", "start_ms": 2000, "end_ms": 4000,
         "script_text": "示意图", "caption_text": "示意图"},
        {"seq": 3, "shot_type": "title_card", "start_ms": 4000, "end_ms": 6000,
         "script_text": "第一章", "caption_text": "第一章 原子结构"},
    ]


def test_build_clip_plan_trims_presenter_segments(tmp_path):
    shots = _shots()
    shots[1]["image_path"] = str(tmp_path / "a.png")
    segments = [
        {"seq": 1, "path": "seg1.mp4", "start_ms": 0, "end_ms": 1200},
        {"seq": 2, "path": "seg2.mp4", "start_ms": 1200, "end_ms": 4000},
    ]
    plan = digital_render.build_clip_plan(shots, segments)
    assert [item["kind"] for item in plan] == ["presenter", "image", "title_card"]
    pieces = plan[0]["pieces"]
    assert len(pieces) == 2
    assert pieces[0]["trim_start_ms"] == 0 and pieces[0]["trim_end_ms"] == 1200
    assert pieces[1]["trim_start_ms"] == 0 and pieces[1]["trim_end_ms"] == 800
    assert sum(piece["duration_ms"] for piece in pieces) == 2000
    assert plan[2]["text"] == "第一章 原子结构"


def test_build_clip_plan_orders_pieces_by_absolute_time():
    """镜头跨分段时，后段 trim_start 为 0 不应排到前段前面，否则会误判空档并打乱拼接顺序。"""
    shot = {"seq": 1, "shot_type": "presenter", "start_ms": 500, "end_ms": 2000, "caption_text": "整段"}
    segments = [
        {"seq": 1, "path": "seg1.mp4", "start_ms": 0, "end_ms": 1000},
        {"seq": 2, "path": "seg2.mp4", "start_ms": 1000, "end_ms": 2000},
    ]
    plan = digital_render.build_clip_plan([shot], segments, allow_placeholder=True)
    item = plan[0]
    assert item["gaps"] == []
    assert [piece["abs_start_ms"] for piece in item["pieces"]] == [500, 1000]
    assert [piece["trim_start_ms"] for piece in item["pieces"]] == [500, 0]
    assert sum(piece["duration_ms"] for piece in item["pieces"]) == 1500


def test_build_clip_plan_rejects_missing_material(tmp_path):
    shots = [{"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 2000, "caption_text": "x"}]
    with pytest.raises(ValueError, match="没有可用 H3 片段"):
        digital_render.build_clip_plan(shots, [])
    broll = [{"seq": 2, "shot_type": "broll_image", "start_ms": 0, "end_ms": 2000, "caption_text": "x"}]
    with pytest.raises(ValueError, match="缺少图片素材"):
        digital_render.build_clip_plan(broll, [])


def test_build_clip_plan_placeholder_for_missing_material():
    shots = [
        {"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 1000, "caption_text": "开场"},
        {"seq": 2, "shot_type": "broll_image", "start_ms": 1000, "end_ms": 2000, "caption_text": "插图"},
    ]
    plan = digital_render.build_clip_plan(shots, [], allow_placeholder=True)
    assert [item["kind"] for item in plan] == ["placeholder", "placeholder"]
    assert plan[0]["text"] == "开场" and plan[0]["duration_ms"] == 1000
    assert plan[1]["text"] == "插图" and plan[1]["subtitle"] == "图片缺失 · 字幕占位"


def test_build_clip_plan_placeholder_fills_presenter_gap():
    shot = {"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 2000, "caption_text": "整段"}
    segments = [{"seq": 1, "path": "seg.mp4", "start_ms": 0, "end_ms": 1000}]
    plan = digital_render.build_clip_plan([shot], segments, allow_placeholder=True)
    assert plan[0]["kind"] == "presenter"
    assert [gap["duration_ms"] for gap in plan[0]["gaps"]] == [1000]
    assert sum(p["duration_ms"] for p in plan[0]["pieces"]) + sum(
        g["duration_ms"] for g in plan[0]["gaps"]
    ) == 2000


def test_assemble_placeholder_mode_with_captions(tmp_path):
    audio = _wav(tmp_path / "voice.wav", 2.0)
    out = tmp_path / "placeholder.mp4"
    shots = [
        {"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 1000, "caption_text": "开场"},
        {"seq": 2, "shot_type": "broll_image", "start_ms": 1000, "end_ms": 2000, "caption_text": "插图"},
    ]
    captions = [
        {"text": "开场", "start_ms": 0, "end_ms": 1000, "enabled": True},
        {"text": "插图", "start_ms": 1000, "end_ms": 2000, "enabled": True},
    ]
    result = digital_render.assemble_digital_timeline(
        shots,
        presenter_segments=[],
        audio=audio,
        audio_duration_ms=2000,
        out=out,
        work_dir=tmp_path / "work",
        width=320,
        height=240,
        captions=captions,
        allow_placeholder=True,
    )
    assert result == out and out.is_file()
    assert abs(mv_media.probe_duration_ms(out) - 2000) <= 200


def test_assemble_digital_timeline_full_mix(tmp_path):
    seg = _silent_video(tmp_path / "seg.mp4", 2.0, color=(110, 30, 30))
    audio = _wav(tmp_path / "voice.wav", 6.0)
    shots = _shots()
    shots[1]["image_path"] = str(_png(tmp_path / "broll.png", color=(30, 110, 30)))

    out = tmp_path / "final.mp4"
    captions = [
        {"text": "开场", "start_ms": 0, "end_ms": 2000, "enabled": True},
        {"text": "示意图", "start_ms": 2000, "end_ms": 4000, "enabled": True},
        {"text": "第一章", "start_ms": 4000, "end_ms": 6000, "enabled": True},
    ]
    result = digital_render.assemble_digital_timeline(
        shots,
        presenter_segments=[{"seq": 1, "path": str(seg), "start_ms": 0, "end_ms": 2000}],
        audio=audio,
        audio_duration_ms=6000,
        out=out,
        work_dir=tmp_path / "work",
        width=320,
        height=240,
        captions=captions,
    )
    assert result == out and out.is_file()
    assert abs(mv_media.probe_duration_ms(out) - 6000) <= 200
    streams = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, timeout=60, check=False,
    ).stdout.split()
    assert streams.count("audio") == 1 and streams.count("video") == 1
    # 标题卡与字幕都画上了亮像素（原片是暗色）
    frame = tmp_path / "frame.png"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", "5", "-i", str(out), "-frames:v", "1", str(frame)],
        check=True, capture_output=True, timeout=60,
    )
    with Image.open(frame) as im:
        bright = sum(1 for value in im.convert("L").getdata() if value > 150)
    assert bright > 200


def test_assemble_reports_progress_stages(tmp_path):
    seg = _silent_video(tmp_path / "seg.mp4", 2.0)
    audio = _wav(tmp_path / "voice.wav", 2.0)
    events: list[tuple[int, str]] = []
    out = tmp_path / "progress.mp4"
    digital_render.assemble_digital_timeline(
        [{"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 2000, "caption_text": "口播"}],
        presenter_segments=[{"seq": 1, "path": str(seg), "start_ms": 0, "end_ms": 2000}],
        audio=audio,
        audio_duration_ms=2000,
        out=out,
        work_dir=tmp_path / "work",
        width=320,
        height=240,
        captions=[{"text": "口播", "start_ms": 0, "end_ms": 2000, "enabled": True}],
        progress=lambda percent, stage: events.append((percent, stage)),
    )
    percents = [percent for percent, _ in events]
    assert percents[0] <= 5
    assert percents == sorted(percents)
    assert percents[-1] >= 98
    assert any(stage == "烧录字幕" for _, stage in events)


def test_assemble_without_captions_returns_silent_timeline(tmp_path):
    seg = _silent_video(tmp_path / "seg.mp4", 2.0)
    audio = _wav(tmp_path / "voice.wav", 2.0)
    out = tmp_path / "no_caption.mp4"
    result = digital_render.assemble_digital_timeline(
        [{"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 2000, "caption_text": "开场"}],
        presenter_segments=[{"seq": 1, "path": str(seg), "start_ms": 0, "end_ms": 2000}],
        audio=audio,
        audio_duration_ms=2000,
        out=out,
        work_dir=tmp_path / "work",
        width=320,
        height=240,
        captions=[],
        burn_captions=False,
    )
    assert result.name == "timeline_silent.mp4" and result.is_file()
    assert not out.exists()


def test_assemble_rejects_duration_mismatch(tmp_path):
    seg = _silent_video(tmp_path / "seg.mp4", 1.0)
    audio = _wav(tmp_path / "voice.wav", 3.0)
    with pytest.raises(ValueError, match="不一致"):
        digital_render.assemble_digital_timeline(
            [{"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 2000, "caption_text": "x"}],
            presenter_segments=[{"seq": 1, "path": str(seg), "start_ms": 0, "end_ms": 2000}],
            audio=audio,
            audio_duration_ms=3000,
            out=tmp_path / "x.mp4",
            work_dir=tmp_path / "work",
            width=320,
            height=240,
            captions=None,
        )


def test_broll_video_shot_is_trimmed_into_timeline(tmp_path):
    seg = _silent_video(tmp_path / "seg.mp4", 2.0, color=(110, 30, 30))
    broll = _silent_video(tmp_path / "broll_video.mp4", 2.0, color=(20, 80, 140))
    audio = _wav(tmp_path / "voice.wav", 4.0)
    shots = [
        {"seq": 1, "shot_type": "presenter", "start_ms": 0, "end_ms": 2000, "caption_text": "口播"},
        {"seq": 2, "shot_type": "broll_video", "start_ms": 2000, "end_ms": 4000,
         "caption_text": "演示", "video_path": str(broll)},
    ]
    out = tmp_path / "final.mp4"
    result = digital_render.assemble_digital_timeline(
        shots,
        presenter_segments=[{"seq": 1, "path": str(seg), "start_ms": 0, "end_ms": 2000}],
        audio=audio,
        audio_duration_ms=4000,
        out=out,
        work_dir=tmp_path / "work",
        width=320,
        height=240,
        captions=None,
        burn_captions=False,
    )
    assert abs(mv_media.probe_duration_ms(result) - 4000) <= 200


def test_broll_video_shot_too_short_is_rejected(tmp_path):
    broll = _silent_video(tmp_path / "short.mp4", 1.0)
    audio = _wav(tmp_path / "voice.wav", 2.0)
    with pytest.raises(ValueError, match="短于镜头"):
        digital_render.assemble_digital_timeline(
            [{"seq": 1, "shot_type": "broll_video", "start_ms": 0, "end_ms": 2000,
              "caption_text": "演示", "video_path": str(broll)}],
            presenter_segments=[],
            audio=audio,
            audio_duration_ms=2000,
            out=tmp_path / "x.mp4",
            work_dir=tmp_path / "work",
            width=320,
            height=240,
            captions=None,
            burn_captions=False,
        )
