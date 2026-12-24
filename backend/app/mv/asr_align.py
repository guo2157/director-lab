"""字幕时间对齐：把文案句子映射到 ASR（语音识别）得到的词段时间轴上。

背景（方案 §8）：现有分镜字幕时间是按字数估算（`source=estimated`），口播实际语速不均，
估算时间会明显漂移。若任务环境能提供 ASR 结果（每段含 text/start_ms/end_ms），
按「字符位置 → 时间」的线性映射给每句文案一个真实时间窗，标 `source=asr`。

本模块是纯函数，不依赖具体 ASR 引擎；ASR 结果由调用方注入（便于用真实音频外的
确定性数据写单测，也便于以后接 faster-whisper / 云端 ASR 而不改对齐逻辑）。
"""
from __future__ import annotations

import re
import unicodedata
from itertools import pairwise

_KEEP = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")


def normalize_text(text: str) -> str:
    """归一化：全角转半角、去标点空白、转小写，只保留文字与数字。"""
    folded = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(ch for ch in folded if _KEEP.match(ch))


def _asr_timeline(asr_segments: list[dict]) -> tuple[str, list[tuple[int, int, int, int]]]:
    """把 ASR 段拼成字符流，并返回每段的 (char_start, char_end, start_ms, end_ms) 表。"""
    chars: list[str] = []
    spans: list[tuple[int, int, int, int]] = []
    for item in sorted(asr_segments, key=lambda seg: (int(seg["start_ms"]), int(seg["end_ms"]))):
        norm = normalize_text(str(item.get("text") or ""))
        if not norm:
            continue
        start_char = len(chars)
        chars.extend(norm)
        spans.append((start_char, len(chars), int(item["start_ms"]), int(item["end_ms"])))
    return "".join(chars), spans


def _time_at(char_index: int, spans: list[tuple[int, int, int, int]], *, is_end: bool) -> int:
    """字符位置 → 毫秒。字符落在某段内时按段内字符数线性插值。"""
    if not spans:
        return 0
    if char_index <= spans[0][0]:
        return spans[0][2]
    if char_index >= spans[-1][1]:
        return spans[-1][3]
    for start_char, end_char, start_ms, end_ms in spans:
        if start_char <= char_index < end_char:
            width = max(1, end_char - start_char)
            fraction = (char_index - start_char) / width
            value = start_ms + (end_ms - start_ms) * fraction
            return int(round(value))
        if char_index == end_char and is_end:
            return end_ms
    return spans[-1][3]


def align_sentences_to_asr(
    sentences: list[str],
    asr_segments: list[dict],
    *,
    duration_ms: int,
) -> list[dict]:
    """按字符占比把文案句子映射到 ASR 时间轴，返回字幕草稿列表。

    返回项：{text, start_ms, end_ms, source: "asr", confidence}
    confidence 为该句命中的 ASR 字符覆盖率（0~1），文字对不上（如 ASR 转写差异大）时偏低。
    时间保证单调不重叠、落在 [0, duration_ms] 内；无 ASR 可用时抛 ValueError 由调用方回退。
    """
    stream, spans = _asr_timeline(asr_segments)
    if not stream:
        raise ValueError("ASR 结果为空，无法对齐字幕时间")
    if duration_ms <= 0:
        raise ValueError("缺少音频时长，无法对齐字幕时间")
    max_ms = int(duration_ms)

    cleaned: list[tuple[str, str]] = []
    for sentence in sentences:
        norm = normalize_text(sentence)
        if norm:
            cleaned.append((sentence.strip(), norm))
    if not cleaned:
        return []

    total_chars = sum(len(norm) for _text, norm in cleaned)
    stream_len = len(stream)
    cursor = 0
    captions: list[dict] = []
    for index, (text, norm) in enumerate(cleaned):
        start_char = round(cursor * stream_len / total_chars)
        cursor += len(norm)
        end_char = round(cursor * stream_len / total_chars)
        if index == len(cleaned) - 1:
            end_char = stream_len
        start_char = min(max(start_char, 0), stream_len)
        end_char = min(max(end_char, start_char + 1), stream_len)

        start_ms = _time_at(start_char, spans, is_end=False)
        end_ms = _time_at(end_char, spans, is_end=True)
        if index == len(cleaned) - 1:
            end_ms = max(end_ms, min(max_ms, spans[-1][3]))
        start_ms = min(max(start_ms, 0), max_ms)
        end_ms = min(max(end_ms, start_ms + 1), max_ms)
        if end_ms <= start_ms:
            end_ms = min(start_ms + 1, max_ms)
            if end_ms <= start_ms:
                start_ms = max(0, end_ms - 1)

        window = stream[start_char:end_char]
        hits = sum(1 for ch in norm if ch in window)
        confidence = round(hits / max(1, len(norm)), 3)
        captions.append(
            {
                "text": text,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "source": "asr",
                "confidence": confidence,
            }
        )

    # 收尾：保证相邻不重叠（估算取整可能让前一条 end 越过下一条 start）
    for previous, current in pairwise(captions):
        if previous["end_ms"] > current["start_ms"]:
            previous["end_ms"] = max(previous["start_ms"] + 1, current["start_ms"])
    return captions


def merge_with_existing(
    aligned: list[dict], existing: list[dict], *, keep_manual: bool = True
) -> list[dict]:
    """把对齐结果与现有字幕合并：手工改过的（source=manual）默认保留，其余替换。"""
    if not keep_manual:
        return list(aligned)
    manual = [item for item in existing if str(item.get("source") or "") == "manual"]
    merged = [*aligned]
    for item in manual:
        merged.append(
            {
                "text": str(item.get("text") or "").strip(),
                "start_ms": int(item["start_ms"]),
                "end_ms": int(item["end_ms"]),
                "source": "manual",
                "enabled": bool(item.get("enabled", True)),
            }
        )
    merged = [item for item in merged if item.get("text")]
    merged.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
    return merged
