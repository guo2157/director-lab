"""Phase 4 基础：时间线合成（静态 B-roll 运镜 + 主播片段 + 一次性主音轨）。

用真实 FFmpeg 跑小尺寸短片验证产物时长 / 画幅 / 音轨（不 mock）。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PIL import Image

from app.mv import media as mv_media
from app.mv import timeline


def _png(path: Path, color=(20, 40, 60), size=(640, 360)) -> Path:
    Image.new("RGB", size, color=color).save(path)
    return path


def _wav(path: Path, seconds: float) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "pcm_s16le", str(path)],
        check=True, capture_output=True, timeout=120,
    )
    return path


def test_kenburns_filter_expressions_differ_by_motion():
    zoom_in = timeline.kenburns_filter(width=320, height=240, frames=24, motion="zoom_in")
    zoom_out = timeline.kenburns_filter(width=320, height=240, frames=24, motion="zoom_out")
    pan = timeline.kenburns_filter(width=320, height=240, frames=24, motion="pan_right")
    assert "zoompan=" in zoom_in and "s=320x240" in zoom_in and "d=24" in zoom_in
    assert "min(1.0+" in zoom_in
    assert "max(" in zoom_out
    assert "(iw-iw/zoom)*on/" in pan
    # 未知运动回落 zoom_in，不报错
    assert timeline.kenburns_filter(width=320, height=240, frames=24, motion="shake") == zoom_in


def test_compose_kenburns_clip_produces_video_without_audio(tmp_path):
    image = _png(tmp_path / "stills.png")
    out = tmp_path / "broll.mp4"
    timeline.compose_kenburns_clip(
        image, out, duration_ms=1000, width=320, height=240, fps=24, motion="zoom_in"
    )
    assert out.is_file() and out.stat().st_size > 0
    duration = mv_media.probe_duration_ms(out)
    assert abs(duration - 1000) <= 250
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert probe.stdout.strip().startswith("320,240")
    audio = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
         "stream=index", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert audio.stdout.strip() == ""


def test_compose_timeline_concatenates_clips_and_muxes_audio_once(tmp_path):
    clip_a = _png(tmp_path / "a.png", color=(200, 10, 10))
    clip_b = _png(tmp_path / "b.png", color=(10, 200, 10))
    audio = _wav(tmp_path / "voice.wav", 2.0)
    out = tmp_path / "final.mp4"
    timeline.compose_timeline(
        [
            {"kind": "image", "path": str(clip_a), "duration_ms": 1000, "motion": "zoom_in"},
            {"kind": "image", "path": str(clip_b), "duration_ms": 1000, "motion": "pan_right"},
        ],
        audio,
        out,
        audio_duration_ms=2000,
        width=320,
        height=240,
        work_dir=tmp_path / "work",
    )
    assert out.is_file() and out.stat().st_size > 0
    duration = mv_media.probe_duration_ms(out)
    assert abs(duration - 2000) <= 200
    audio_streams = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
         "stream=index", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert audio_streams.stdout.strip() == "1"  # 0=视频流，1=主音轨


def _bright_pixels_bottom(path: Path, width: int = 320, height: int = 240) -> int:
    frame = path.with_suffix(".png")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", "0.3", "-i", str(path),
         "-frames:v", "1", str(frame)],
        check=True, capture_output=True, timeout=60,
    )
    with Image.open(frame) as im:
        region = im.convert("L").crop((0, height - 90, width, height))
        return sum(1 for value in region.getdata() if value > 150)


def test_compose_timeline_burns_captions_after_mux(tmp_path):
    clip = _png(tmp_path / "a.png", color=(30, 30, 30))
    audio = _wav(tmp_path / "voice.wav", 2.0)
    out = tmp_path / "final.mp4"
    timeline.compose_timeline(
        [{"kind": "image", "path": str(clip), "duration_ms": 2000, "motion": "zoom_in"}],
        audio, out, audio_duration_ms=2000, width=320, height=240, work_dir=tmp_path / "work",
        captions=[
            {"text": "今天我们来认识原子的基本结构", "start_ms": 0, "end_ms": 1500, "enabled": True},
            {"text": "被禁用的字幕", "start_ms": 1500, "end_ms": 2000, "enabled": False},
        ],
    )
    assert out.is_file() and out.stat().st_size > 0
    assert abs(mv_media.probe_duration_ms(out) - 2000) <= 250
    audio_streams = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
         "stream=index", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert audio_streams.stdout.strip() == "1"  # 字幕烧录后主音轨仍在
    # 烧字幕前底部无亮像素；烧录后底部出现白色字幕像素
    assert _bright_pixels_bottom(tmp_path / "work" / "timeline_muxed.mp4") == 0
    assert _bright_pixels_bottom(out) > 50
    assert (tmp_path / "work" / "timeline_captioned.ass").is_file()


def test_compose_timeline_skips_caption_burn_when_all_disabled(tmp_path):
    clip = _png(tmp_path / "a.png", color=(30, 30, 30))
    audio = _wav(tmp_path / "voice.wav", 1.0)
    out = tmp_path / "final.mp4"
    work = tmp_path / "work"
    timeline.compose_timeline(
        [{"kind": "image", "path": str(clip), "duration_ms": 1000}],
        audio, out, audio_duration_ms=1000, width=320, height=240, work_dir=work,
        captions=[{"text": "隐藏字幕", "start_ms": 0, "end_ms": 1000, "enabled": False}],
    )
    assert out.is_file()
    assert _bright_pixels_bottom(out) == 0
    assert not list(work.glob("*.ass"))  # 没有有效字幕就不生成 ASS


def test_compose_timeline_rejects_empty_or_missing(tmp_path):
    audio = _wav(tmp_path / "voice.wav", 1.0)
    with pytest.raises(ValueError):
        timeline.compose_timeline([], audio, tmp_path / "x.mp4", audio_duration_ms=1000,
                                  width=320, height=240, work_dir=tmp_path / "w")
    with pytest.raises(FileNotFoundError):
        timeline.compose_timeline(
            [{"kind": "image", "path": str(tmp_path / "missing.png"), "duration_ms": 1000}],
            audio, tmp_path / "x.mp4", audio_duration_ms=1000, width=320, height=240,
            work_dir=tmp_path / "w",
        )
