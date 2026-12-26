"""口播字幕切分与音频停顿对齐（不调用模型、不访问数据库）。

目标：
1. 把口播文案切成适合屏幕显示的短句（而不是按镜头整段铺一条字幕）；
2. 优先分析 TTS 音频的能量停顿得到发声片段，再用动态规划把字幕短句按字符权重
   对齐到发声片段，使字幕在对应语句开口时出现、说完时消失；
3. 音频不可用、解码失败或片段过少时退回字符占比估算（保底仍按短句顺序显示）。
"""
from __future__ import annotations

import logging
import math
import re
import subprocess
import unicodedata
from array import array
from pathlib import Path

from app.mv import storyboard

logger = logging.getLogger(__name__)

# 单条字幕上限（按画幅给默认值；超出该值的句子按标点/空格继续切分）
DEFAULT_MAX_CAPTION_CHARS = 16
MAX_CHARS_BY_ASPECT = {"16:9": 20, "9:16": 16, "1:1": 16}

_TRAIL_CHARS = " \t\r\n，,。.！!？?；;：:、…—-\"'“”‘’"
_SENTENCE_RE = re.compile(r"[^。！？!?…]+[。！？!?…]*")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[，,；;：:、])")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")

# 音频能量分析参数（16k 单声道，20ms 一帧）
_SAMPLE_RATE = 16000
_HOP_MS = 20
_MIN_SPEECH_MS = 60
_MERGE_GAP_MS = 80
_SPEECH_THRESHOLD_RATIO = 0.05
_MIN_THRESHOLD = 0.0015
# 字幕消失略晚于语音结束，避免尾音被切掉
_END_PAD_MS = 120
# 超过该时长的组内停顿视为句间停顿，不倾向合并进同一条字幕
_GROUP_MAX_INTERNAL_GAP_MS = 350


def max_chars_for_aspect(aspect_ratio: str | None) -> int:
    return MAX_CHARS_BY_ASPECT.get(str(aspect_ratio or ""), DEFAULT_MAX_CAPTION_CHARS)


def _display_len(text: str) -> int:
    return sum(1 for char in str(text or "") if not char.isspace())


def _speech_weight(text: str) -> int:
    """估算朗读权重：汉字/其他文字按 1 字，英文数字按约 3 字符 1 个音节。"""
    total = 0
    for token in re.findall(r"[A-Za-z0-9]+|[^\s]", str(text or "")):
        if _ASCII_TOKEN_RE.fullmatch(token):
            total += max(1, round(len(token) / 3))
            continue
        if unicodedata.category(token).startswith(("P", "S")):
            continue
        total += 1
    return max(1, total)


def _balanced_split(text: str, max_chars: int) -> list[str]:
    """把无标点长串按上限均衡切开，避免出现「12 字 + 1 字」的难看尾巴。"""
    length = _display_len(text)
    if length <= max_chars:
        return [text]
    parts = math.ceil(length / max_chars)
    target = math.ceil(length / parts)
    chunks: list[str] = []
    current = ""
    for char in text:
        if not char.isspace() and _display_len(current) >= target:
            chunks.append(current.strip())
            current = ""
        current += char
    if current.strip():
        chunks.append(current.strip())
    return chunks


def _split_long_clause(text: str, max_chars: int) -> list[str]:
    """长句优先级：空格/连接号断句，其次按字数均衡硬切（保留英文单词尽量完整）。"""
    text = text.strip()
    if _display_len(text) <= max_chars:
        return [text]
    tokens = [token for token in re.split(r"(\s+|——|—)", text) if token]
    chunks: list[str] = []
    current = ""
    for token in tokens:
        if token.isspace() or token in {"——", "—"}:
            if current:
                current += token
            continue
        if _display_len(token) > max_chars:
            if current.strip(_TRAIL_CHARS):
                chunks.append(current.strip(_TRAIL_CHARS))
                current = ""
            chunks.extend(_balanced_split(token, max_chars))
            continue
        if current and _display_len(current + token) > max_chars:
            chunks.append(current.strip(_TRAIL_CHARS))
            current = token
        else:
            current += token
    if current.strip(_TRAIL_CHARS):
        chunks.append(current.strip(_TRAIL_CHARS))
    return [chunk for chunk in chunks if chunk]


def split_caption_units(
    text: str | None, *, max_chars: int = DEFAULT_MAX_CAPTION_CHARS
) -> list[str]:
    """把口播文案切成短句字幕单元：先按句末标点/换行，再按逗号等标点合并成不超过上限的短句。"""
    raw = (text or "").strip()
    if not raw:
        return []
    units: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        for match in _SENTENCE_RE.finditer(line):
            sentence = match.group(0).strip().strip(_TRAIL_CHARS)
            if not sentence:
                continue
            if _display_len(sentence) <= max_chars:
                units.append(sentence)
                continue
            buffer = ""
            for token in _CLAUSE_SPLIT_RE.split(sentence):
                token = token.strip()
                if not token:
                    continue
                if _display_len(token) > max_chars:
                    if buffer.strip(_TRAIL_CHARS):
                        units.append(buffer.strip(_TRAIL_CHARS))
                        buffer = ""
                    units.extend(_split_long_clause(token, max_chars))
                    continue
                if buffer and _display_len(buffer + token) > max_chars:
                    units.append(buffer.strip(_TRAIL_CHARS))
                    buffer = token
                else:
                    buffer += token
            if buffer.strip(_TRAIL_CHARS):
                units.append(buffer.strip(_TRAIL_CHARS))
    cleaned = [unit.strip() for unit in units if unit and unit.strip()]
    return cleaned


def detect_speech_chunks(audio_path: str | Path) -> list[dict]:
    """用 ffmpeg 解码音频能量，返回非静音发声片段列表 [{start_ms, end_ms}]。"""
    path = Path(audio_path)
    if not path.is_file():
        return []
    proc = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-nostdin", "-i", str(path),
            "-ac", "1", "-ar", str(_SAMPLE_RATE), "-f", "f32le", "-",
        ],
        capture_output=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    samples = array("f")
    byte_len = len(proc.stdout) // 4 * 4
    samples.frombytes(proc.stdout[:byte_len])
    hop = _SAMPLE_RATE * _HOP_MS // 1000
    envelope: list[float] = []
    for offset in range(0, len(samples), hop):
        frame = samples[offset : offset + hop]
        if not frame:
            continue
        envelope.append(math.sqrt(sum(value * value for value in frame) / len(frame)))
    if not envelope:
        return []
    ordered = sorted(envelope)
    p90 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]
    threshold = max(_MIN_THRESHOLD, p90 * _SPEECH_THRESHOLD_RATIO)
    chunks: list[dict] = []
    start: int | None = None
    for index, value in enumerate([*envelope, 0.0]):
        active = index < len(envelope) and value > threshold
        if active and start is None:
            start = index
        elif not active and start is not None:
            duration = (index - start) * _HOP_MS
            if duration >= _MIN_SPEECH_MS:
                chunks.append({"start_ms": start * _HOP_MS, "end_ms": index * _HOP_MS})
            start = None
    merged: list[dict] = []
    for chunk in chunks:
        if merged and chunk["start_ms"] - merged[-1]["end_ms"] < _MERGE_GAP_MS:
            merged[-1]["end_ms"] = chunk["end_ms"]
        else:
            merged.append(dict(chunk))
    return merged


def align_units_to_chunks(
    units: list[str],
    chunks: list[dict],
    duration_ms: int,
    *,
    end_pad_ms: int = _END_PAD_MS,
) -> list[dict] | None:
    """把字幕短句按字符权重对齐到发声片段（DP 分区，最小化时长偏差）。

    仅在发声片段数不少于字幕短句数时可用；返回带 source="tts" 的字幕列表。
    """
    if not units or not chunks or duration_ms <= 0:
        return None
    count_units = len(units)
    count_chunks = len(chunks)
    if count_chunks < count_units:
        return None
    weights = [_speech_weight(unit) for unit in units]
    total_weight = sum(weights)
    durations = [max(1, int(c["end_ms"]) - int(c["start_ms"])) for c in chunks]
    total_speech = sum(durations)
    expected = [total_speech * weight / total_weight for weight in weights]
    prefix = [0]
    for duration in durations:
        prefix.append(prefix[-1] + duration)
    # 长停顿（>350ms，通常发生在句间）不应被合并进同一条字幕：跨停顿分组加惩罚
    pause_prefix = [0.0] * (count_chunks + 1)
    for index in range(1, count_chunks):
        gap = int(chunks[index]["start_ms"]) - int(chunks[index - 1]["end_ms"])
        pause_prefix[index + 1] = pause_prefix[index] + (
            max(0.0, (gap - _GROUP_MAX_INTERNAL_GAP_MS) / 1000.0) if gap > _GROUP_MAX_INTERNAL_GAP_MS else 0.0
        )
    # pause_prefix[t] 表示 chunk 0..t-1 内部停顿惩罚累计；分组 [p,j) 内部停顿惩罚 = prefix_span
    inf = float("inf")
    dp = [[inf] * (count_chunks + 1) for _ in range(count_units + 1)]
    back = [[-1] * (count_chunks + 1) for _ in range(count_units + 1)]
    dp[0][0] = 0.0
    for k in range(1, count_units + 1):
        target = max(expected[k - 1], 1.0)
        max_j = count_chunks - (count_units - k)
        for j in range(k, max_j + 1):
            best = inf
            best_p = -1
            for p in range(k - 1, j):
                previous = dp[k - 1][p]
                if previous == inf:
                    continue
                span = prefix[j] - prefix[p]
                cost = abs(span - target) / target
                # chunks[p..j) 内部停顿：pen[p+1] + ... + pen[j-1]（pen[q] 为 chunk q-1 与 q 的停顿）
                pause_cost = pause_prefix[j] - pause_prefix[p + 1]
                total = previous + cost + pause_cost
                if total < best:
                    best = total
                    best_p = p
            dp[k][j] = best
            back[k][j] = best_p
    if dp[count_units][count_chunks] == inf:
        return None

    ranges: list[tuple[int, int]] = []
    cursor = count_chunks
    for k in range(count_units, 0, -1):
        previous = back[k][cursor]
        if previous < 0:
            return None
        ranges.append((previous, cursor))
        cursor = previous
    ranges.reverse()

    raw_spans = [
        (int(chunks[a]["start_ms"]), int(chunks[b - 1]["end_ms"])) for a, b in ranges
    ]
    captions: list[dict] = []
    for index, (unit, (start_ms, end_ms)) in enumerate(zip(units, raw_spans)):
        next_start = raw_spans[index + 1][0] if index + 1 < count_units else duration_ms
        start = max(0, min(start_ms, duration_ms - 1))
        end = min(duration_ms, max(end_ms, start + 1) + end_pad_ms, next_start)
        if end <= start:
            end = min(duration_ms, start + 1)
        captions.append(
            {
                "text": unit,
                "start_ms": start,
                "end_ms": end,
                "source": "tts",
            }
        )
    return captions


def _active_to_wall(active_ms: float, chunks: list[dict]) -> int:
    """把「有效发声时间轴」上的位置映射回实际音频时间（跳过停顿）。"""
    remaining = max(0.0, active_ms)
    for chunk in chunks:
        start = int(chunk["start_ms"])
        end = int(chunk["end_ms"])
        span = max(1, end - start)
        if remaining <= span:
            return start + round(remaining)
        remaining -= span
    return int(chunks[-1]["end_ms"])


def map_units_on_active_timeline(
    units: list[str], chunks: list[dict], duration_ms: int
) -> list[dict] | None:
    """发声片段比字幕短句少时的保底：按发声总时长占比在片段内部定位切分点。"""
    if not units or not chunks or duration_ms <= 0:
        return None
    weights = [_speech_weight(unit) for unit in units]
    total_weight = sum(weights)
    total_speech = sum(max(1, int(c["end_ms"]) - int(c["start_ms"])) for c in chunks)
    boundaries = [int(chunks[0]["start_ms"])]
    consumed_weight = 0
    for weight in weights[:-1]:
        consumed_weight += weight
        active_ms = total_speech * consumed_weight / total_weight
        boundaries.append(_active_to_wall(active_ms, chunks))
    boundaries.append(min(duration_ms, int(chunks[-1]["end_ms"]) + _END_PAD_MS))
    captions: list[dict] = []
    for index, unit in enumerate(units):
        start = max(0, min(boundaries[index], duration_ms - 1))
        end = min(duration_ms, max(boundaries[index + 1], start + 1))
        if end <= start:
            end = min(duration_ms, start + 1)
        captions.append({"text": unit, "start_ms": start, "end_ms": end, "source": "tts"})
    return captions


def build_aligned_captions(
    script_text: str | None,
    duration_ms: int,
    audio_path: str | Path | None = None,
    *,
    max_chars: int = DEFAULT_MAX_CAPTION_CHARS,
) -> list[dict]:
    """口播字幕主入口：切短句 + 音频停顿对齐，失败时退回字符占比估算。"""
    units = split_caption_units(script_text, max_chars=max_chars)
    if not units or duration_ms <= 0:
        return []
    chunks: list[dict] = []
    if audio_path:
        try:
            chunks = detect_speech_chunks(audio_path)
        except Exception as exc:  # noqa: BLE001 - 音频分析失败不能阻断分镜/合成
            logger.warning("口播字幕音频停顿分析失败，退回字符占比估算: %s", exc)
            chunks = []
    aligned = align_units_to_chunks(units, chunks, duration_ms) if chunks else None
    if aligned is None and chunks:
        aligned = map_units_on_active_timeline(units, chunks, duration_ms)
    if aligned:
        return aligned
    return storyboard.estimate_sentence_timings(units, duration_ms)
