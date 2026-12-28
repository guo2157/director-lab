"""唱歌成片音轨回归（计划 §8.2）：段内 H3 音轨必须剥离，成片音轨来自原始完整歌曲。

- normalize_segment_video：-an 剥离段内音轨，并把视频裁剪到音频切片时长
  （H3 合法帧数向上取整产生的尾部多余帧被裁掉，不把额外静音带进成片）；
- concat_videos：标准化分段流复制拼接；
- mux_audio：只取拼接后视频流 + 原始完整歌曲音轨，-t 锁定歌曲总时长。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from app.mv import media as mv_media


def _ffprobe(path: Path) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=60, check=True,
    )
    return json.loads(proc.stdout)


def _streams(path: Path) -> list[str]:
    return [item["codec_type"] for item in _ffprobe(path)["streams"]]


def _duration(path: Path) -> float:
    return float(_ffprobe(path)["format"]["duration"])


def _clip_with_audio(path: Path, seconds: float) -> None:
    """构造带 H3 段内音轨的源视频（模拟：视频帧数比音频切片略长）。"""
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=24:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=880:duration={seconds}",
            "-r", "24", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True, capture_output=True, timeout=300,
    )


def _song(path: Path, seconds: float) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", f"sine=frequency=330:duration={seconds}",
            "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(path),
        ],
        check=True, capture_output=True, timeout=300,
    )


def test_normalize_strips_segment_audio_and_trims_to_slice_duration(tmp_path):
    source = tmp_path / "raw.mp4"
    _clip_with_audio(source, 6.583)  # 158 帧 = H3 合法帧数（124+17*2）
    assert sorted(_streams(source)) == ["audio", "video"]

    out = tmp_path / "normalized.mp4"
    mv_media.normalize_segment_video(
        source, out, duration_seconds=6.0, width=320, height=180
    )
    # 段内 H3 音轨已剥离；时长裁到音频切片 6.0s，尾部多余帧不进成片
    assert _streams(out) == ["video"]
    assert _duration(out) == pytest.approx(6.0, abs=0.1)


def test_segment_video_url_version_changes_when_audio_replacement_finishes(monkeypatch, tmp_path):
    from app.mv import service

    class Segment:
        id = "mvs_1"
        task_id = "mv_1"
        seq = 1
        start_ms = 0
        end_ms = 10_000
        target_frames = 243
        description = ""
        lyric_text = None
        keyframe_path = None
        video_path = "videos/segment_001.mp4"
        status = "succeeded"
        attempts = 0
        error_code = None
        error_message = None
        prompt_id = None
        finished_at = None

    seg = Segment()
    first = service.serialize_segment(seg, "sing")
    assert first["video_updated_at"] is None

    monkeypatch.setattr(service, "stored_path", lambda value: tmp_path / Path(value))
    video = tmp_path / seg.video_path
    video.parent.mkdir(parents=True)
    video.write_bytes(b"original-audio")
    second = service.serialize_segment(seg, "sing")
    assert second["video_updated_at"]
    assert second["video_updated_at"] != first["video_updated_at"]
    assert first["video_url"] == second["video_url"]


def test_final_mux_uses_original_song_track(tmp_path):
    parts = []
    for index, duration in ((1, 6.0), (2, 4.0)):
        source = tmp_path / f"raw_{index}.mp4"
        frames_duration = 6.583 if index == 1 else 4.25  # 合法帧数向上取整的余量
        _clip_with_audio(source, frames_duration)
        part = tmp_path / f"norm_{index}.mp4"
        mv_media.normalize_segment_video(
            source, part, duration_seconds=duration, width=320, height=180
        )
        parts.append(part)

    merged = tmp_path / "merged.mp4"
    mv_media.concat_videos(parts, merged)
    assert _streams(merged) == ["video"]
    assert _duration(merged) == pytest.approx(10.0, abs=0.15)

    song = tmp_path / "song.wav"
    _song(song, 9.8)
    final = tmp_path / "mv.mp4"
    mv_media.mux_audio(merged, song, final, duration_seconds=9800 / 1000)
    assert sorted(_streams(final)) == ["audio", "video"]
    info = _ffprobe(final)
    audio = next(item for item in info["streams"] if item["codec_type"] == "audio")
    assert audio["codec_name"] == "aac"
    # 成片时长跟随原始歌曲总时长（9.8s），不跟随分段视频拼接后的 10.0s
    assert _duration(final) == pytest.approx(9.8, abs=0.15)
    assert mv_media.probe_duration_ms(final) == pytest.approx(9800, abs=200)
