"""数字人口播时间线装配：把分镜（DigitalShot）+ 主播片段 + 素材合成成片。

方案 §9.3：
- 视频轨：presenter（H3 片段按镜头区间裁剪）/ broll_image（静态图 Ken Burns）/
  title_card（程序化文字卡）；
- 主音轨：用户完整音频，只在最后 mux 一次；
- 字幕：按时间戳用 libass 烧录（可选）。

本模块不做模型调用，只负责「给定素材 → 成片」，便于单测与失败重跑（只重跑合成）。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from app.mv import caption_render, timeline
from app.mv import media as mv_media

logger = logging.getLogger(__name__)

FPS = mv_media.FPS
# 允许的时长误差（沿用现有成片校验口径）
DURATION_TOLERANCE_MS = 200


def trim_video(
    source: Path,
    out: Path,
    *,
    start_ms: int,
    end_ms: int,
    width: int,
    height: int,
    fps: int = FPS,
    timeout: float = 600.0,
) -> Path:
    """按镜头区间裁剪并归一化一段视频（无声，统一画幅/帧率/像素格式）。"""
    source = Path(source)
    out = Path(out)
    duration = max(0.05, (int(end_ms) - int(start_ms)) / 1000.0)
    out.parent.mkdir(parents=True, exist_ok=True)
    started = max(0.0, int(start_ms) / 1000.0)
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},fps={fps},setsar=1"
    )
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-ss", f"{started:.3f}", "-t", f"{duration:.3f}", "-i", str(source),
        "-an", "-vf", vf,
        "-c:v", "libx264", "-preset", "fast", "-crf", "16", "-pix_fmt", "yuv420p",
        str(out),
    ]
    mv_media._run_ffmpeg(command, timeout=timeout, action="镜头裁剪")
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("镜头裁剪产物为空")
    return out


def _placeholder_text(shot: dict) -> str:
    return (
        str(shot.get("caption_text") or shot.get("script_text") or "").strip()
        or f"第 {shot.get('seq') or ''} 镜"
    )


def _placeholder_item(shot: dict, *, start_ms: int, end_ms: int, subtitle: str) -> dict:
    return {
        "kind": "placeholder",
        "shot_seq": shot.get("seq"),
        "start_ms": start_ms,
        "end_ms": end_ms,
        "duration_ms": end_ms - start_ms,
        "text": _placeholder_text(shot),
        "subtitle": subtitle,
    }


def build_clip_plan(
    shots: list[dict],
    presenter_segments: list[dict] | None = None,
    *,
    allow_placeholder: bool = False,
) -> list[dict]:
    """由分镜计划生成时间线片段清单（纯函数，不做 IO）。

    presenter 镜头：挑与之重叠的 H3 片段，记录每段裁剪区间；
    broll_image：使用镜头 image_path；
    title_card：用镜头文本程序化渲染（不需要素材）。
    allow_placeholder=True 时，缺素材的镜头不报错，改为生成字幕占位卡（片段 kind=placeholder），
    主播镜头只覆盖部分区间时也会用占位卡补齐空档，保证总时长与音频一致。
    """
    segments = list(presenter_segments or [])
    plan: list[dict] = []
    for shot in sorted(shots, key=lambda item: (int(item["start_ms"]), int(item["end_ms"]))):
        start_ms = int(shot["start_ms"])
        end_ms = int(shot["end_ms"])
        shot_type = str(shot.get("shot_type") or "presenter")
        if shot_type == "presenter":
            pieces: list[dict] = []
            for seg in segments:
                seg_start = int(seg.get("start_ms") or 0)
                seg_end = int(seg.get("end_ms") or 0)
                overlap_start = max(start_ms, seg_start)
                overlap_end = min(end_ms, seg_end)
                if overlap_end - overlap_start < 50:
                    continue
                pieces.append(
                    {
                        "path": str(seg["path"]),
                        "trim_start_ms": overlap_start - seg_start,
                        "trim_end_ms": overlap_end - seg_start,
                        "duration_ms": overlap_end - overlap_start,
                        "abs_start_ms": overlap_start,
                        "abs_end_ms": overlap_end,
                    }
                )
            # 必须按时间线绝对位置排序：镜头跨段时后一段的 trim_start 往往为 0，按 trim_start 会把后段排到前段前面，误判出空档并打乱拼接顺序
            pieces.sort(key=lambda item: item["abs_start_ms"])
            if not pieces:
                if allow_placeholder:
                    plan.append(
                        _placeholder_item(
                            shot, start_ms=start_ms, end_ms=end_ms, subtitle="素材缺失 · 字幕占位"
                        )
                    )
                    continue
                raise ValueError(f"主播镜头 {start_ms}–{end_ms}ms 没有可用 H3 片段")
            gaps: list[dict] = []
            if allow_placeholder:
                cursor = start_ms
                for piece in pieces:
                    if piece["abs_start_ms"] - cursor >= 50:
                        gaps.append(
                            {
                                "start_ms": cursor,
                                "end_ms": piece["abs_start_ms"],
                                "duration_ms": piece["abs_start_ms"] - cursor,
                            }
                        )
                    cursor = max(cursor, piece["abs_end_ms"])
                if end_ms - cursor >= 50:
                    gaps.append(
                        {"start_ms": cursor, "end_ms": end_ms, "duration_ms": end_ms - cursor}
                    )
            plan.append(
                {
                    "kind": "presenter",
                    "shot_seq": shot.get("seq"),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "duration_ms": end_ms - start_ms,
                    "text": _placeholder_text(shot),
                    "pieces": pieces,
                    "gaps": gaps,
                }
            )
        elif shot_type == "broll_image":
            image = shot.get("image_path")
            if not image:
                if allow_placeholder:
                    plan.append(
                        _placeholder_item(
                            shot, start_ms=start_ms, end_ms=end_ms, subtitle="图片缺失 · 字幕占位"
                        )
                    )
                    continue
                raise ValueError(f"B-roll 镜头 {shot.get('seq')} 缺少图片素材")
            plan.append(
                {
                    "kind": "image",
                    "shot_seq": shot.get("seq"),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "duration_ms": end_ms - start_ms,
                    "path": str(image),
                    "motion": str(shot.get("motion") or "zoom_in"),
                }
            )
        elif shot_type == "title_card":
            text = str(shot.get("caption_text") or shot.get("script_text") or "").strip()
            plan.append(
                {
                    "kind": "title_card",
                    "shot_seq": shot.get("seq"),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "duration_ms": end_ms - start_ms,
                    "text": text,
                    "subtitle": str(shot.get("visual_brief") or "").strip() or None,
                }
            )
        elif shot_type == "broll_video":
            video = shot.get("video_path") or shot.get("path")
            if not video:
                if allow_placeholder:
                    plan.append(
                        _placeholder_item(
                            shot, start_ms=start_ms, end_ms=end_ms, subtitle="视频缺失 · 字幕占位"
                        )
                    )
                    continue
                raise ValueError(f"B-roll 视频镜头 {shot.get('seq')} 缺少视频素材")
            plan.append(
                {
                    "kind": "video",
                    "shot_seq": shot.get("seq"),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "duration_ms": end_ms - start_ms,
                    "path": str(video),
                }
            )
        else:
            raise ValueError(f"镜头类型暂不支持时间线合成：{shot_type}")
    return plan


def assemble_digital_timeline(
    shots: list[dict],
    *,
    presenter_segments: list[dict] | None,
    audio: Path,
    audio_duration_ms: int,
    out: Path,
    work_dir: Path,
    width: int,
    height: int,
    captions: list[dict] | None = None,
    fps: int = FPS,
    burn_captions: bool = True,
    allow_placeholder: bool = False,
    timeout: float = 1800.0,
    progress: Callable[[int, str], None] | None = None,
) -> Path:
    """按分镜装配成片：各镜头归一化 → 顺序拼接 → mux 完整主音轨 → 烧字幕。

    allow_placeholder=True 时，缺素材的镜头用「字幕占位卡」顶替（仍按镜头区间占满时长），
    其余镜头照常拼接，让素材不全时也能先出带字幕的成片。
    progress(percent, stage) 用于向合成任务上报阶段进度（0-100）。
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    plan = build_clip_plan(shots, presenter_segments, allow_placeholder=allow_placeholder)
    total_ms = sum(item["duration_ms"] for item in plan)
    if abs(total_ms - int(audio_duration_ms)) > DURATION_TOLERANCE_MS:
        raise ValueError(
            f"分镜总时长 {total_ms}ms 与音频 {audio_duration_ms}ms 不一致（容差 {DURATION_TOLERANCE_MS}ms）"
        )

    def report(percent: int, stage: str) -> None:
        if progress is not None:
            progress(max(0, min(100, int(percent))), stage)

    report(3, "准备镜头素材")
    clips: list[dict] = []
    shot_total = max(1, len(plan))
    for index, item in enumerate(plan, start=1):
        report(3 + int(45 * (index - 1) / shot_total), f"处理镜头 {index}/{shot_total}")
        if item["kind"] == "presenter":
            part_paths: list[Path] = []
            for piece_index, piece in enumerate(item["pieces"], start=1):
                part = work_dir / f"clip_{index:03d}_{piece_index:02d}.mp4"
                trim_video(
                    Path(piece["path"]), part,
                    start_ms=piece["trim_start_ms"], end_ms=piece["trim_end_ms"],
                    width=width, height=height, fps=fps, timeout=timeout,
                )
                part_paths.append(part)
            gaps = item.get("gaps") or []
            if gaps:
                # 有素材空档：按时间顺序把「片段」与「字幕占位卡」依次接入时间线
                entries: list[dict] = [
                    {
                        "abs_start_ms": piece["abs_start_ms"],
                        "kind": "video",
                        "path": str(part),
                        "duration_ms": piece["duration_ms"],
                    }
                    for piece, part in zip(item["pieces"], part_paths)
                ]
                for gap_index, gap in enumerate(gaps, start=1):
                    card = work_dir / f"card_{index:03d}_gap_{gap_index:02d}.png"
                    caption_render.render_title_card(
                        card,
                        title=item.get("text") or f"第 {item.get('shot_seq') or ''} 镜",
                        subtitle="素材缺失 · 字幕占位",
                        width=width,
                        height=height,
                    )
                    entries.append(
                        {
                            "abs_start_ms": gap["start_ms"],
                            "kind": "image",
                            "path": str(card),
                            "duration_ms": gap["duration_ms"],
                            "motion": "zoom_in",
                        }
                    )
                entries.sort(key=lambda entry: entry["abs_start_ms"])
                for entry in entries:
                    entry.pop("abs_start_ms", None)
                    clips.append(entry)
            elif len(part_paths) == 1:
                clips.append({"kind": "video", "path": str(part_paths[0]), "duration_ms": item["duration_ms"]})
            else:
                # 多段拼接成该镜头的一整段，交给时间线统一拼接
                joined = work_dir / f"clip_{index:03d}.mp4"
                mv_media.concat_videos(part_paths, joined, timeout=timeout)
                clips.append({"kind": "video", "path": str(joined), "duration_ms": item["duration_ms"]})
        elif item["kind"] == "video":
            clip = work_dir / f"clip_{index:03d}.mp4"
            trim_video(
                Path(item["path"]), clip,
                start_ms=0, end_ms=item["duration_ms"],
                width=width, height=height, fps=fps, timeout=timeout,
            )
            actual = mv_media.probe_duration_ms(clip)
            if actual + DURATION_TOLERANCE_MS < item["duration_ms"]:
                raise ValueError(
                    f"B-roll 视频镜头 {item['shot_seq']} 素材仅 {actual}ms，短于镜头 {item['duration_ms']}ms"
                )
            clips.append({"kind": "video", "path": str(clip), "duration_ms": item["duration_ms"]})
        elif item["kind"] == "image":
            clips.append({
                "kind": "image", "path": item["path"], "duration_ms": item["duration_ms"],
                "motion": item.get("motion") or "zoom_in",
            })
        else:
            card = work_dir / f"card_{index:03d}.png"
            caption_render.render_title_card(
                card, title=item["text"], subtitle=item.get("subtitle"),
                width=width, height=height,
            )
            clips.append({
                "kind": "image", "path": str(card), "duration_ms": item["duration_ms"],
                "motion": "zoom_in",
            })

    silent = work_dir / "timeline_silent.mp4"
    report(48, "合成时间线视频")
    timeline.compose_timeline(
        clips, Path(audio), silent,
        audio_duration_ms=audio_duration_ms, width=width, height=height,
        work_dir=work_dir, fps=fps, timeout=timeout,
        progress=lambda fraction, stage: report(48 + int(38 * fraction), stage),
    )
    if burn_captions and captions:
        report(88, "烧录字幕")
        caption_render.burn_captions(
            silent, Path(out), captions, width=width, height=height,
            work_dir=work_dir, timeout=timeout,
        )
        report(98, "校验成片")
        return Path(out)
    report(98, "校验成片")
    return silent
