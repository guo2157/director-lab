"""唱歌音频分析与演唱动作提示。

使用 FFmpeg 解码后的低采样率音量包络估算 BPM、停顿和段落能量；
歌词时间轴按已知歌词长度与停顿位置估算，不宣称是 ASR 逐字识别。

同时提供两项只依赖本模块（不引入新模型）的能力：
- 纯 DSP 自适应切点：`refine_segment_plan()` / `build_singing_plan()`，在固定切片
  计划附近寻找停顿、能量谷与节拍位置，找不到可靠候选时回退固定切点；
- 结构化唱歌提示词：`singing_prompt_fields()` / `build_singing_prompt()`，
  固定「人物 / 音频职责 / 镜头 / 演唱 / 能量 / 动作 / 连续性 / 禁止」字段。
"""
from __future__ import annotations

import math
import re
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


def analyze_song(
    path: Path,
    plan: list[dict],
    lyrics: str,
    *,
    envelope: tuple[list[float], int] | None = None,
) -> dict:
    """分析歌曲并给每段写入 lyric_text / pause_before / section / energy。

    envelope 可传入已解码的 (energy, fps)，避免同一次请求重复调用 FFmpeg。
    歌词时间轴始终是估算值（按行长度与片段中点分配），不写回逐字时间戳。
    """
    energy, fps = envelope if envelope is not None else _envelope(path)
    bpm = _estimate_bpm(energy, fps)
    pauses = _pause_ranges(energy, fps, plan[-1]["end_ms"])
    lyric_slices = _lyric_slices(lyrics, plan)
    vocal_captions = parse_lrc_captions(lyrics, plan[-1]["end_ms"]) if lyrics.strip() else []
    segment_energy = []
    for index, item in enumerate(plan):
        values = energy[round(item["start_ms"] * fps / 1000):round(item["end_ms"] * fps / 1000)]
        level = sum(values) / max(1, len(values))
        segment_energy.append(level)
        overlapping = [
            caption["text"] for caption in vocal_captions
            if caption["start_ms"] < item["end_ms"] and caption["end_ms"] > item["start_ms"]
        ]
        if vocal_captions:
            item["lyric_text"] = "\n".join(overlapping) or ""
            item["has_vocal"] = bool(overlapping)
        else:
            item["lyric_text"] = lyric_slices[index]
            item["has_vocal"] = bool(lyric_slices[index])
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
    return {
        "bpm": bpm,
        "bpm_estimated": True,
        "pauses": pauses,
        "lyrics_estimated": bool(lyrics.strip()),
        "lyric_alignment": "estimated",
    }


# ---------------------------------------------------------------------------
# P2：纯 DSP 自适应切点（不引入任何新模型）
# ---------------------------------------------------------------------------

BOUNDARY_SILENCE = "silence_valley"
BOUNDARY_ENERGY = "energy_valley"
BOUNDARY_BEAT = "beat_candidate"
BOUNDARY_FIXED = "fixed_fallback"
BOUNDARY_SOURCES = (BOUNDARY_SILENCE, BOUNDARY_ENERGY, BOUNDARY_BEAT, BOUNDARY_FIXED)

DEFAULT_BOUNDARY_SEARCH_MS = 600
_ANALYSIS_STEP_MS = 100  # 包络 10fps → 每帧 100ms
_MIN_ENERGY_DIP = 0.08
_BEAT_TOLERANCE_MS = 40


def _legal_bounds_ms() -> tuple[int, int]:
    """H3 合法帧数对应的每段时长区间（与 media 模块同一份常量）。"""
    from app.mv import media as mv_media

    min_ms = math.ceil(mv_media.MIN_SEGMENT_FRAMES * 1000 / mv_media.FPS)
    max_ms = math.floor(mv_media.MAX_SEGMENT_FRAMES * 1000 / mv_media.FPS)
    return min_ms, max_ms


def _local_mean(energy: list[float], index: int, radius: int) -> float:
    lo = max(0, index - radius)
    hi = min(len(energy), index + radius + 1)
    values = energy[lo:hi]
    return sum(values) / max(1, len(values))


def _beat_phase_ms(energy: list[float], fps: int, bpm: int) -> float:
    """用能量上升沿（flux）在候选周期内的相位扫描估算节拍起点。"""
    if bpm <= 0 or len(energy) < fps * 2:
        return 0.0
    flux = [0.0, *[max(0.0, energy[i] - energy[i - 1]) for i in range(1, len(energy))]]
    period = 60000.0 / bpm
    best_phase, best_score = 0.0, -1.0
    phase = 0.0
    while phase < period:
        score = 0.0
        k = 0
        while True:
            index = round((phase + k * period) * fps / 1000)
            if index >= len(flux):
                break
            score += flux[index]
            k += 1
        if score > best_score:
            best_phase, best_score = phase, score
        phase += 10.0
    return best_phase % period


def _beat_distance_ms(t_ms: int, bpm: int, phase_ms: float) -> float:
    if bpm <= 0:
        return float("inf")
    period = 60000.0 / float(bpm)
    offset = (t_ms - phase_ms) % period
    return min(offset, period - offset)


def _pick_boundary(
    *,
    nominal_ms: int,
    lo_ms: int,
    hi_ms: int,
    energy: list[float],
    fps: int,
    pauses: list[dict],
    bpm: int,
    beat_phase_ms: float,
    search_ms: int,
) -> tuple[int, str, float]:
    """在 [lo_ms, hi_ms] 内挑选切点，返回 (切点毫秒, 来源, 置信度)。"""
    if lo_ms > hi_ms or not energy:
        return nominal_ms, BOUNDARY_FIXED, 0.0
    first = max(0, trailing_frame(lo_ms, fps))
    last = min(len(energy) - 1, int(hi_ms * fps // 1000))
    if last < first:
        return nominal_ms, BOUNDARY_FIXED, 0.0
    radius = max(1, round(500 * fps / 1000))
    best: tuple[float, int, str, float] | None = None
    for index in range(first, last + 1):
        t_ms = round(index * 1000 / fps)
        if t_ms < lo_ms or t_ms > hi_ms:
            continue
        level = _local_mean(energy, index, 0)
        base = _local_mean(energy, index, radius)
        depth = max(0.0, 1.0 - (level / base)) if base > 0 else 0.0
        in_pause = any(
            pause["start_ms"] - _ANALYSIS_STEP_MS <= t_ms <= pause["end_ms"] + _ANALYSIS_STEP_MS
            for pause in pauses
        )
        on_beat = bpm > 0 and _beat_distance_ms(t_ms, bpm, beat_phase_ms) <= _BEAT_TOLERANCE_MS
        if in_pause:
            source, score, confidence = BOUNDARY_SILENCE, 1.2 + depth, 0.9
        elif on_beat and depth >= _MIN_ENERGY_DIP / 2:
            source = BOUNDARY_BEAT
            score = 0.55 + depth
            confidence = min(0.8, 0.5 + depth)
        elif depth >= _MIN_ENERGY_DIP:
            source, score, confidence = BOUNDARY_ENERGY, depth, min(0.85, 0.4 + depth)
        else:
            continue
        # 越偏离名义切点略微降权，避免无谓漂移
        score -= abs(t_ms - nominal_ms) / max(1, search_ms) * 0.15
        if best is None or score > best[0]:
            best = (score, t_ms, source, confidence)
    if best is None:
        return nominal_ms, BOUNDARY_FIXED, 0.0
    _, chosen_ms, source, confidence = best
    return chosen_ms, source, round(float(confidence), 3)


def trailing_frame(ms: int, fps: int) -> int:
    return math.ceil(ms * fps / 1000)


def _fixed_plan(plan: list[dict]) -> list[dict]:
    """原样复制固定切片计划，补齐切点来源元数据（回退路径）。"""
    result = []
    for item in plan:
        copied = dict(item)
        copied.setdefault("original_start_ms", int(item["start_ms"]))
        copied.setdefault("original_end_ms", int(item["end_ms"]))
        copied["boundary_source"] = BOUNDARY_FIXED
        copied["boundary_confidence"] = 0.0
        copied["boundary_shift_ms"] = 0
        result.append(copied)
    return result


def refine_segment_plan(
    plan: list[dict],
    *,
    envelope: tuple[list[float], int],
    pauses: list[dict] | None = None,
    bpm: int = 0,
    total_duration_ms: int | None = None,
    search_ms: int = DEFAULT_BOUNDARY_SEARCH_MS,
) -> list[dict]:
    """在固定切片计划附近做纯 DSP 切点优化，返回新计划（不修改入参）。

    约束：
    - 只移动相邻段之间的内部切点：首段仍从 0 开始，末段仍在总时长结束；
    - 每段时长必须落在 H3 合法帧数区间内（约 5.167–15.083 秒），否则整体回退固定切点；
    - 找不到可靠候选（无停顿 / 无能量谷 / 无节拍候选）时该切点保持固定切点；
    - 每个切点记录 boundary_source / boundary_confidence / boundary_shift_ms 与原始切点。
    """
    if not plan:
        return []
    energy, fps = envelope
    paused = list(pauses or [])
    if len(plan) == 1 or not energy:
        return _fixed_plan(plan)
    total_ms = int(total_duration_ms if total_duration_ms is not None else plan[-1]["end_ms"])
    min_ms, max_ms = _legal_bounds_ms()
    beat_phase = _beat_phase_ms(energy, fps, bpm)

    boundaries = [0]
    sources = [BOUNDARY_FIXED]
    confidences = [0.0]
    for index in range(1, len(plan)):
        nominal = int(plan[index]["start_ms"])
        prev_chosen = boundaries[-1]
        next_nominal = int(plan[index]["end_ms"]) if index < len(plan) - 1 else total_ms
        # 邻段可能一起移动，窗口按「对方名义值 ± 搜索窗口」保守留出合法余量
        next_min = next_nominal - search_ms if index < len(plan) - 1 else next_nominal
        lo = max(prev_chosen + min_ms, nominal - search_ms)
        hi = min(nominal + search_ms, max(lo, next_min - min_ms))
        if lo > hi:
            boundaries.append(nominal)
            sources.append(BOUNDARY_FIXED)
            confidences.append(0.0)
            continue
        chosen, source, confidence = _pick_boundary(
            nominal_ms=nominal,
            lo_ms=lo,
            hi_ms=hi,
            energy=energy,
            fps=fps,
            pauses=paused,
            bpm=bpm,
            beat_phase_ms=beat_phase,
            search_ms=search_ms,
        )
        boundaries.append(chosen)
        sources.append(source)
        confidences.append(confidence)
    boundaries.append(total_ms)

    durations = [boundaries[i + 1] - boundaries[i] for i in range(len(plan))]
    if any(duration < min_ms or duration > max_ms for duration in durations):
        # 任何一段越出 H3 合法时长 → 整体回退固定切点，不让优化算法阻塞任务
        return _fixed_plan(plan)

    from app.mv import media as mv_media

    result: list[dict] = []
    for index, item in enumerate(plan):
        copied = dict(item)
        original_start = int(item["start_ms"])
        original_end = int(item["end_ms"])
        start_ms = boundaries[index]
        end_ms = boundaries[index + 1]
        duration_ms = end_ms - start_ms
        target_frames = mv_media.legal_frames(duration_ms)
        frames_ms = round(target_frames * 1000 / mv_media.FPS)
        pad_cap = max(int(item.get("pad_ms") or 0), duration_ms)
        copied.update(
            {
                "seq": int(item.get("seq") or index + 1),
                "start_ms": start_ms,
                "end_ms": end_ms,
                "target_frames": target_frames,
                "pad_ms": max(duration_ms, min(frames_ms, pad_cap)),
                "original_start_ms": original_start,
                "original_end_ms": original_end,
                "boundary_source": sources[index],
                "boundary_confidence": confidences[index],
                "boundary_shift_ms": start_ms - original_start,
            }
        )
        result.append(copied)
    return result


def build_singing_plan(
    path: Path,
    plan: list[dict],
    lyrics: str,
    *,
    adaptive: bool = False,
    search_ms: int = DEFAULT_BOUNDARY_SEARCH_MS,
) -> tuple[list[dict], dict]:
    """唱歌切片计划入口：解码一次音频，可选自适应切点，再统一做段落分析。

    返回 (每段切片计划, 分析结果)。adaptive=False 时切点与固定切片完全一致。
    """
    energy, fps = _envelope(path)
    total_ms = int(plan[-1]["end_ms"]) if plan else 0
    if adaptive and len(plan) > 1 and plan:
        preview = analyze_song(path, [dict(item) for item in plan], lyrics, envelope=(energy, fps))
        refined = refine_segment_plan(
            plan,
            envelope=(energy, fps),
            pauses=preview["pauses"],
            bpm=int(preview["bpm"] or 0),
            total_duration_ms=total_ms,
            search_ms=search_ms,
        )
    else:
        refined = _fixed_plan(plan)
    analysis = analyze_song(path, refined, lyrics, envelope=(energy, fps))
    analysis["adaptive"] = bool(adaptive)
    return refined, analysis


# ---------------------------------------------------------------------------
# 演唱风格 / 情绪 / 动作幅度提示
# ---------------------------------------------------------------------------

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
    vocal = bool(item.get("has_vocal"))
    return (
        f"{_STYLE_PROMPTS[style]}；{_MOOD_PROMPTS[mood]}；{_MOTION_PROMPTS[motion]}。"
        f"歌曲结构为{section}，{beat}本段音量包络强度 {energy:.4f}，动作与重拍、音量变化和高潮同步。"
        + (pause if vocal else "本段为人声进入前的伴奏段落。")
        + "保持同一人物、同一服装和同一场景，不改变镜头空间，不新增人物。"
    )


# ---------------------------------------------------------------------------
# P1：结构化唱歌提示词（固定字段，避免与数字人口播提示词互相污染）
# ---------------------------------------------------------------------------

# 与 Comfy-Org MiniMax H3 R2V 文档的音频引用语义对齐：
# reference 只沿用音色/节奏/表达；fully_copy 让参考音频成为完整最终音轨；
# partially_copy 只沿用部分时间线或层次；weak_reference 只保留大致相似。
AUDIO_ROLES: dict[str, str] = {
    "reference": "沿用 <Audio 1> 的音色、节奏与演唱处理，不整段复刻原始信号",
    "fully_copy": "完整使用 <Audio 1> 原音频作为本段演唱声源，逐字逐句贴合其歌词、旋律、节奏、音色与换气",
    "partially_copy": "只沿用 <Audio 1> 的部分时间线或层次，其余由模型补齐",
    "weak_reference": "只保留与 <Audio 1> 的大致相似度",
}
DEFAULT_AUDIO_ROLE = "fully_copy"

_FIELD_ORDER = (
    "task",
    "subject_definition",
    "audio_reference",
    "scene_and_framing",
    "singing_performance",
    "emotion_and_energy",
    "performance_hint",
    "lyric_context",
    "motion_constraints",
    "continuity_constraints",
    "negative_constraints",
)


def singing_theme(style: str, mood: str, motion: str) -> str:
    """唱歌任务统一 theme 串（创建与执行两端共用同一格式）。"""
    return f"唱歌视频｜{style}｜{mood}｜{motion}"


def parse_singing_theme(theme: str) -> tuple[str, str, str]:
    """从任务 theme 还原 (style, mood, motion)；格式不符或取值非法时回落默认值。"""
    parts = [part.strip() for part in str(theme or "").split("｜")]
    if len(parts) == 4 and parts[0] == "唱歌视频":
        style, mood, motion = parts[1], parts[2], parts[3]
        if style in _STYLE_PROMPTS and mood in _MOOD_PROMPTS and motion in _MOTION_PROMPTS:
            return style, mood, motion
    return "pop", "gentle", "subtle"


_ASPECT_PHRASES = {
    "16:9": "16:9 横向",
    "9:16": "9:16 竖屏",
    "1:1": "1:1 方形",
}


def singing_prompt_fields(
    *,
    style: str,
    mood: str,
    motion: str,
    item: dict,
    bpm: int,
    audio_role: str = DEFAULT_AUDIO_ROLE,
    character_name: str = "",
    performance_hint: str = "",
    aspect_ratio: str = "16:9",
    has_vocal: bool | None = None,
) -> dict[str, str]:
    """返回唱歌提示词的固定字段字典；参数非法时抛 ValueError。

    item 至少可含 section / energy / pause_before / lyric_text（均由 analyze_song 写入）。
    lyric_text 只作为「估算歌词上下文」，不会被写成逐字口型时间轴。
    """
    if style not in _STYLE_PROMPTS:
        raise ValueError(f"未知演唱风格: {style}")
    if mood not in _MOOD_PROMPTS:
        raise ValueError(f"未知演唱情绪: {mood}")
    if motion not in _MOTION_PROMPTS:
        raise ValueError(f"未知动作幅度: {motion}")
    if audio_role not in AUDIO_ROLES:
        raise ValueError(f"未知音频参考语义: {audio_role}")
    section = item.get("section") or "主歌"
    beat = f"约 {bpm} BPM；" if bpm else ""
    pause = "本段开头有停顿，先自然换气再进入演唱。" if item.get("pause_before") else ""
    person = (character_name or "").strip() or "该人物"
    aspect = str(aspect_ratio or "16:9").strip()
    orientation = _ASPECT_PHRASES.get(aspect, f"{aspect} 画幅")
    vocal = bool(item.get("lyric_text")) if has_vocal is None else has_vocal
    fields = {
        "task": f"任务：生成一段{orientation}的唱歌视频镜头。",
        "subject_definition": (
            f"人物定义：<Picture 1> 是唯一的身份、发型、服装、妆容与场景参考（{person}）；"
            "严格保持脸型、五官、年龄观感、肤色、发型、服装与配饰一致，不改变人物外观；"
            "画面中只有该人物一人。"
        ),
        "audio_reference": (
            (
                f"音频参考：<Audio 1> 是本段唯一的演唱声源，{AUDIO_ROLES[audio_role]}；"
                "嘴部开合、换气与表情严格跟随 <Audio 1> 歌声中的歌词，逐字对应口型，"
                "不凭空改写歌词、旋律或演唱者。"
            ) if vocal else (
                "音频参考：<Audio 1> 本段为纯乐器伴奏前奏/间奏，没有人声演唱；"
                "保留并跟随伴奏的节奏与情绪律动，本段不产生任何人声、口型或演唱动作。"
            )
        ),
        "scene_and_framing": (
            "镜头构图：中近景（胸口以上），人物正面或轻微 3/4 侧身，嘴部完整可见；"
            "避免麦克风、手、头发、道具遮挡嘴部；背景、光线方向与色调与 <Picture 1> 一致。"
        ),
        "singing_performance": (
            (
                f"演唱表演：本段包含人声演唱，嘴部随 <Audio 1> 歌词自然开合，保留换气与尾音收口；{_STYLE_PROMPTS[style]}；"
                "不要夸张咀嚼、不要持续大张嘴、不要做与节奏无关的说话动作。"
            ) if vocal else (
                f"演唱表演：本段无人声，人物全程闭唇、不张口唱歌，仅随伴奏节奏轻微点头、呼吸带动肩部律动；{_STYLE_PROMPTS[style]}；"
                "禁止出现唱歌口型、张嘴发声或说话动作。"
            )
        ),
        "emotion_and_energy": (
            f"情绪与能量：{_MOOD_PROMPTS[mood]}；歌曲结构为{section}（估算），{beat}"
            f"动作幅度按「{_MOTION_PROMPTS[motion]}」执行。{pause}"
        ),
        "motion_constraints": (
            "动作约束：头部、肩部与上半身动作幅度受控并与节拍、音量变化一致；"
            "避免频繁转头、快速甩头、遮脸或大幅离开镜头。"
        ),
        "continuity_constraints": (
            "连续性：与其他段落保持同一人物、同一服装、同一妆容、同一场景与相近机位；"
            "同一个人物在画面中只出现一次。"
        ),
        "negative_constraints": (
            "禁止：不新增人物、不出现路人或倒影、不出现字幕、歌词文字、水印或 logo、"
            "不切换无关场景、不出现分屏或边框。"
            + ("本段无人声，禁止张嘴演唱、唱歌口型、发声或说话动作。" if not vocal else "")
        ),
    }
    hint = (performance_hint or "").strip()
    if hint:
        fields["performance_hint"] = f"乐段与表演提示（估算）：{hint}"
    lyric = str(item.get("lyric_text") or "").strip()
    if lyric and vocal:
        fields["lyric_context"] = (
            f"歌词上下文（估算，不是逐字时间轴）：{lyric}；嘴型仍以 <Audio 1> 原始声音为依据。"
        )
    return fields


def build_singing_prompt(**kwargs) -> str:
    """按固定字段顺序拼接唱歌提示词。"""
    fields = singing_prompt_fields(**kwargs)
    return "\n".join(fields[key] for key in _FIELD_ORDER if fields.get(key))


_LRC_LINE_RE = re.compile(r"((?:\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\])+)(.*)")
_LRC_TIME_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")


def parse_lrc_captions(text: str | None, duration_ms: int) -> list[dict]:
    """把 LRC 时间轴转为字幕；没有时间轴时返回空列表，不用估算时间冒充对齐。"""
    source = str(text or "").strip()
    if not source or duration_ms <= 0:
        return []
    offset = 0
    offset_match = re.search(r"(?im)^\s*\[offset:\s*([+-]?\d+)\s*\]", source)
    if offset_match:
        offset = int(offset_match.group(1))
    entries = []
    for line in source.splitlines():
        match = _LRC_LINE_RE.match(line.strip())
        if not match:
            continue
        lyric = match.group(2).strip()
        if not lyric:
            continue
        for minute, second, fraction in _LRC_TIME_RE.findall(match.group(1)):
            scale = 100 if len(fraction) == 2 else 1000 if len(fraction) == 3 else 1
            start = (int(minute) * 60 + int(second)) * 1000
            start += round(int(fraction or 0) * 1000 / scale) + offset
            entries.append((max(0, min(start, duration_ms)), lyric))
    entries.sort(key=lambda item: item[0])
    captions = []
    for index, (start, lyric) in enumerate(entries):
        if start >= duration_ms:
            continue
        next_start = entries[index + 1][0] if index + 1 < len(entries) else duration_ms
        captions.append({
            "text": lyric,
            "start_ms": start,
            "end_ms": min(duration_ms, max(start + 1, next_start)),
            "source": "lrc",
            "enabled": True,
        })
    return captions
