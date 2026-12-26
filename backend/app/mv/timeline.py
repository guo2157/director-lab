"""数字人口播时间线渲染（首期：主播片段 + 静态 B-roll 缓慢运动 + 完整主音轨）。

方案 §9.2 / §9.3：
- B-roll 首期不引入第二个视频模型：Qwen-Image 静态图经 FFmpeg 轻微推拉/平移成动态镜头；
- 全部片段先归一化到同一画幅 / 帧率 / 像素格式再顺序拼接（复用 `mv_media`）；
- 主音轨只用用户完整 TTS / 上传音频，最后 mux 一次，绝不拼接分段生成音轨。
"""
from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from app.mv import caption_render
from app.mv import media as mv_media

logger = logging.getLogger(__name__)

FPS = mv_media.FPS
# B-roll 静态图可选的轻微运动（Ken Burns）
KENBURNS_MOTIONS = ("zoom_in", "zoom_out", "pan_right", "pan_left")
DEFAULT_ZOOM = 1.10


def _kenburns_expression(motion: str, frames: int, zoom: float) -> tuple[str, str, str]:
    """返回 (z, x, y) 三个 zoompan 表达式；帧数从 on=0 起算。"""
    span = max(1, frames - 1)
    step = (zoom - 1.0) / span
    center_x = "'iw/2-(iw/zoom/2)'"
    center_y = "'ih/2-(ih/zoom/2)'"
    if motion == "zoom_out":
        return f"'max({zoom:.4f}-{step:.6f}*on,1.0)'", center_x, center_y
    if motion == "pan_right":
        return f"'{zoom:.4f}'", f"'(iw-iw/zoom)*on/{span}'", center_y
    if motion == "pan_left":
        return f"'{zoom:.4f}'", f"'(iw-iw/zoom)*(1-on/{span})'", center_y
    return f"'min(1.0+{step:.6f}*on,{zoom:.4f})'", center_x, center_y


def kenburns_filter(
    *,
    width: int,
    height: int,
    frames: int,
    fps: int = FPS,
    motion: str = "zoom_in",
    zoom: float = DEFAULT_ZOOM,
) -> str:
    """构造「静态图 → 轻微运动视频」的 FFmpeg 滤镜链。

    先把图 cover 放大到 2 倍画布避免 zoompan 抖动，再用 zoompan 产出正好 frames 帧。
    """
    if motion not in KENBURNS_MOTIONS:
        motion = "zoom_in"
    frames = max(2, int(frames))
    z, x, y = _kenburns_expression(motion, frames, max(1.0, float(zoom)))
    pre = (
        f"scale={width * 2}:{height * 2}:force_original_aspect_ratio=increase,"
        f"crop={width * 2}:{height * 2}"
    )
    return (
        f"{pre},zoompan=z={z}:x={x}:y={y}:d={frames}:s={width}x{height}:fps={fps},setsar=1"
    )


def compose_kenburns_clip(
    image: Path,
    out: Path,
    *,
    duration_ms: int,
    width: int,
    height: int,
    fps: int = FPS,
    motion: str = "zoom_in",
    zoom: float = DEFAULT_ZOOM,
    timeout: float = 600.0,
) -> None:
    """把一张静态图渲染成指定时长 / 画幅 / 帧率的无声 B-roll 片段。"""
    duration = max(0.1, duration_ms / 1000.0)
    frames = max(2, round(duration * fps))
    out.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-i", str(image),
        "-vf", kenburns_filter(
            width=width, height=height, frames=frames, fps=fps, motion=motion, zoom=zoom
        ),
        "-frames:v", str(frames),
        "-an",
        "-c:v", "libx264", "-preset", "fast", "-crf", "16", "-pix_fmt", "yuv420p",
        str(out),
    ]
    mv_media._run_ffmpeg(command, timeout=timeout, action="B-roll 静态图运镜")
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("B-roll 片段产物为空")


def compose_timeline(
    clips: list[dict],
    audio: Path,
    out: Path,
    *,
    audio_duration_ms: int,
    width: int,
    height: int,
    work_dir: Path,
    fps: int = FPS,
    timeout: float = 1800.0,
    captions: list[dict] | None = None,
    caption_style: dict | None = None,
    progress: Callable[[float, str], None] | None = None,
) -> Path:
    """按时间线顺序合成成片。

    `clips` 每项：{kind: "video"|"image", path, duration_ms, motion?}，顺序即时间线顺序，
    总时长应等于音频时长（由调用方用 storyboard 校验保证）。
    `captions` 每项：{text, start_ms, end_ms, enabled?}；有有效字幕时在 mux 主音轨之后
    用 libass 烧录（`-c:a copy` 保留主音轨），无字幕/全部禁用时跳过烧录直接 mux。返回成片路径。
    """
    if not clips:
        raise ValueError("时间线没有可渲染的片段")
    if audio_duration_ms <= 0:
        raise ValueError("主音轨时长缺失")
    work_dir.mkdir(parents=True, exist_ok=True)

    def report(fraction: float, stage: str) -> None:
        if progress is not None:
            progress(max(0.0, min(1.0, fraction)), stage)

    normalized: list[Path] = []
    total_clips = max(1, len(clips))
    for index, clip in enumerate(clips, start=1):
        report((index - 1) / total_clips * 0.75, f"合成镜头 {index}/{total_clips}")
        kind = str(clip.get("kind") or "image")
        source = Path(str(clip["path"]))
        duration_ms = int(clip.get("duration_ms") or 0)
        if not source.is_file():
            raise FileNotFoundError(f"时间线片段缺失：{source}")
        if duration_ms <= 0:
            raise ValueError(f"第 {index} 个时间线片段时长非法")
        part = work_dir / f"timeline_{index:03d}.mp4"
        if kind == "image":
            compose_kenburns_clip(
                source, part, duration_ms=duration_ms, width=width, height=height,
                fps=fps, motion=str(clip.get("motion") or "zoom_in"),
            )
        else:
            mv_media.normalize_segment_video(
                source, part, duration_seconds=duration_ms / 1000.0,
                width=width, height=height, timeout=timeout,
            )
        normalized.append(part)

    report(0.78, "拼接镜头片段")
    merged = work_dir / "timeline_merged.mp4"
    mv_media.concat_videos(normalized, merged, timeout=timeout)
    active_captions = [
        caption for caption in (captions or [])
        if caption.get("enabled") is not False and str(caption.get("text") or "").strip()
    ]
    if not active_captions:
        report(0.86, "混合主音轨")
        mv_media.mux_audio(
            merged, audio, out, duration_seconds=audio_duration_ms / 1000.0, timeout=timeout
        )
        report(1.0, "时间线合成完成")
        return out
    report(0.86, "混合主音轨")
    muxed = work_dir / "timeline_muxed.mp4"
    mv_media.mux_audio(
        merged, audio, muxed, duration_seconds=audio_duration_ms / 1000.0, timeout=timeout
    )
    report(0.93, "烧录字幕")
    burned = work_dir / "timeline_captioned.mp4"
    caption_render.burn_captions(
        muxed, burned, active_captions, width=width, height=height,
        style=caption_style, work_dir=work_dir, timeout=timeout,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    shutil.move(str(burned), str(out))
    report(1.0, "时间线合成完成")
    return out
