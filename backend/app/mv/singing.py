"""唱歌音频分析与演唱动作提示。

使用 FFmpeg 解码后的低采样率音量包络估算 BPM、停顿和段落能量；
歌词时间轴按已知歌词长度与停顿位置估算，不宣称是 ASR 逐字识别。
"""
from __future__ import annotations

import math
import subprocess
from array import array
from pathlib import Path


def _envelope(path: Path) -> tuple[list[float], int]:
    rate = 8000
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"],
        capture_output=True, timeout=120, check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise ValueError("无法解码歌曲音频")
    samples = array("f")
    samples.frombytes(proc.stdout[: len(proc.stdout) // 4 * 4])
    hop = rate // 10
    return [
        math.sqrt(sum(value * value for value in samples[start:start + hop]) / max(1, len(samples[start:start + hop])))
        for start in range(0, len(samples), hop)
    ], 10


def _estimate_bpm(energy: list[float], fps: int) -> int:
    if len(energy) < fps * 4:
        return 0
    flux = [max(0.0, energy[i] - energy[i - 1]) for i in range(1, len(energy))]
    mean = sum(flux) / max(1, len(flux))
    centered = [value - mean for value in flux]
    lo, hi = max(2, int(fps * 60 / 180)), min(len(centered) // 2, int(fps * 60 / 60))
    scores = []
    for lag in range(lo, hi + 1):
        score = sum(centered[i] * centered[i - lag] for i in range(lag, len(centered)))
        scores.append((score, lag))
    if not scores or max(scores)[0] <= 0:
        return 0
    bpm = round(60 * fps / max(scores)[1])
    while bpm < 70:
        bpm *= 2
    while bpm > 180:
        bpm //= 2
    return bpm


def _pause_ranges(energy: list[float], fps: int, duration_ms: int) -> list[dict]:
    ordered = sorted(energy)
    baseline = ordered[max(0, int(len(ordered) * 0.35) - 1)] if ordered else 0.0
    threshold = max(0.002, baseline * 0.65)
    quiet = [value <= threshold for value in energy]
    ranges = []
    start = None
    for index, is_quiet in enumerate([*quiet, False]):
        if is_quiet and start is None:
            start = index
        elif not is_quiet and start is not None:
            if index - start >= max(2, fps // 4):
                ranges.append({"start_ms": round(start * 1000 / fps), "end_ms": round(index * 1000 / fps)})
            start = None
    return [item for item in ranges if item["end_ms"] < duration_ms]


def _lyric_slices(lyrics: str, plan: list[dict]) -> list[str]:
    lines = [line.strip() for line in lyrics.splitlines() if line.strip()]
    if not lines:
        return [""] * len(plan)
    total_ms = max(1, plan[-1]["end_ms"])
    weights = [max(1, len(line)) for line in lines]
    total_weight = sum(weights)
    slices = []
    for item in plan:
        midpoint = (item["start_ms"] + item["end_ms"]) / 2
        target = midpoint / total_ms * total_weight
        cursor = 0
        index = len(lines) - 1
        for i, weight in enumerate(weights):
            cursor += weight
            if target <= cursor:
                index = i
                break
        slices.append(lines[index])
    return slices


def analyze_song(path: Path, plan: list[dict], lyrics: str) -> dict:
    energy, fps = _envelope(path)
    bpm = _estimate_bpm(energy, fps)
    pauses = _pause_ranges(energy, fps, plan[-1]["end_ms"])
    lyric_slices = _lyric_slices(lyrics, plan)
    segment_energy = []
    for index, item in enumerate(plan):
        values = energy[round(item["start_ms"] * fps / 1000):round(item["end_ms"] * fps / 1000)]
        level = sum(values) / max(1, len(values))
        segment_energy.append(level)
        item["lyric_text"] = lyric_slices[index]
        item["pause_before"] = any(
            abs(pause["end_ms"] - item["start_ms"]) <= 800 for pause in pauses
        )
    high = max(segment_energy) if segment_energy else 0.0
    for index, item in enumerate(plan):
        ratio = segment_energy[index] / high if high else 0.0
        position = (index + 1) / len(plan)
        if ratio >= 0.88 and position >= 0.35:
            section = "高潮"
        elif ratio >= 0.7:
            section = "副歌"
        elif ratio <= 0.25:
            section = "停顿"
        else:
            section = "主歌"
        item["section"] = section
        item["energy"] = round(segment_energy[index], 5)
    return {"bpm": bpm, "bpm_estimated": True, "pauses": pauses, "lyrics_estimated": bool(lyrics.strip())}


_STYLE_PROMPTS = {
    "pop": "流行歌曲的舞台演唱方式，节拍清晰，动作利落",
    "folk": "民谣式克制自然的演唱方式，姿态放松",
    "rock": "摇滚演唱方式，节奏有力，舞台表现有冲击力",
    "rnb": "R&B 演唱方式，律动流畅，身体随节拍自然摆动",
    "bel_canto": "美声与抒情演唱方式，气息稳定，仪态舒展端庄",
}
_MOOD_PROMPTS = {
    "gentle": "温柔自然，眼神柔和，浅微笑，细腻换气",
    "happy": "欢快活泼，笑容明亮，表情灵动",
    "sad": "伤感深情，眼神内敛，眉宇与嘴角表达克制情绪",
    "passionate": "激情投入，表情饱满，重拍时情绪明显上扬",
}
_MOTION_PROMPTS = {
    "subtle": "仅轻微点头、呼吸带动肩部起伏，身体基本稳定",
    "moderate": "随节拍自然点头并小幅摆肩，高潮时适度抬手",
    "large": "头部、肩部与上半身随节拍明显律动，高潮时配合有力的舞台动作",
}


def performance_prompt(*, style: str, mood: str, motion: str, item: dict, bpm: int) -> str:
    section = item.get("section") or "主歌"
    energy = item.get("energy") or 0.0
    beat = f"约 {bpm} BPM，" if bpm else ""
    pause = "本段开头有停顿，先自然换气再进入演唱。" if item.get("pause_before") else ""
    return (
        f"{_STYLE_PROMPTS[style]}；{_MOOD_PROMPTS[mood]}；{_MOTION_PROMPTS[motion]}。"
        f"歌曲结构为{section}，{beat}本段音量包络强度 {energy:.4f}，动作与重拍、音量变化和高潮同步。"
        f"{pause}保持同一人物、同一服装和同一场景，不改变镜头空间，不新增人物。"
    )
