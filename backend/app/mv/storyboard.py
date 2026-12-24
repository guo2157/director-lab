"""数字人口播语义分镜（DigitalShot / 时间线）的确定性核心逻辑。

方案 §7 / §12 要求：LLM 只负责「讲什么 → 什么镜头」，毫秒时间与结构合法性必须由
程序校验；LLM 失败或输出不合法时回退到安全模板（整段主播口播），不阻断成片。

本模块不访问数据库、不调用模型，只做：
- 文案切句（TTS 模式的语义来源）；
- 句级时间估算（明确标 source="estimated"，不作为精确字幕时间）；
- 分镜结构校验与归一化（shot_type / 时间范围 / 越界 / 重叠 / 数量上限）；
- 安全回退分镜；
- 字幕轨道校验（越界、重叠、负时长）。
"""
from __future__ import annotations

import re
from typing import NoReturn

from app.services.errors import biz_error

SHOT_TYPES = ("presenter", "broll_image", "broll_video", "title_card")
# 单条口播的语义镜头数量上限（超出视为模型失控，截断后校验）
MAX_SHOTS = 60
# 常见镜头时长参考（不作为硬规则，只用于校验明显异常）
MIN_SHOT_MS = 800
MAX_SHOT_MS = 60_000
CAPTION_SOURCE = ("tts", "asr", "manual", "estimated")

_SENTENCE_RE = re.compile(r"[^。！？!?…\n]+[。！？!?…]*")
_TRIM_CHARS = " \t\r\n，,。.！!？?；;：:、"


def split_script_sentences(text: str | None) -> list[str]:
    """把口播文案切成句子，保持原文顺序；空句丢弃。"""
    raw = (text or "").strip()
    if not raw:
        return []
    parts: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        for match in _SENTENCE_RE.finditer(line):
            piece = match.group(0).strip().strip(_TRIM_CHARS)
            if piece:
                parts.append(piece)
    return parts


def estimate_sentence_timings(
    sentences: list[str], duration_ms: int
) -> list[dict]:
    """按字符占比把句子铺到音频时长上——只是**初始估算**，不是精确字幕时间。

    返回项带 `source="estimated"`，前端必须提示需要校对（方案 §7.1 禁止把估算
    时间伪装成精确对齐结果）。句数或时长非法时返回空列表。
    """
    items = [s for s in (sentences or []) if s and s.strip()]
    if not items or duration_ms <= 0:
        return []
    weights = [max(1, len(item)) for item in items]
    total_weight = sum(weights)
    cursor = 0
    result: list[dict] = []
    for index, (text, weight) in enumerate(zip(items, weights)):
        if index == len(items) - 1:
            end = int(duration_ms)
        else:
            end = min(int(duration_ms), cursor + int(round(duration_ms * weight / total_weight)))
        if end <= cursor:
            end = min(int(duration_ms), cursor + 1)
        result.append(
            {
                "text": text,
                "start_ms": cursor,
                "end_ms": end,
                "source": "estimated",
            }
        )
        cursor = end
    return result


def _fail(code: str, message: str) -> NoReturn:
    raise biz_error(code=code, http=422, message=message)


def validate_shots(shots: list[dict], duration_ms: int) -> list[dict]:
    """校验并归一化语义镜头列表，返回按 start_ms 排序的新列表。

    规则：shot_type 合法、start<end、落在 [0, duration_ms] 内、镜头之间不重叠、
    数量 ≤ MAX_SHOTS、单镜头时长在 [MIN_SHOT_MS, MAX_SHOT_MS] 内。
    """
    if not isinstance(shots, list) or not shots:
        _fail("digital_shots_required", "分镜计划不能为空")
    if duration_ms <= 0:
        _fail("digital_timeline_invalid", "音频时长缺失，无法校验分镜时间线")
    if len(shots) > MAX_SHOTS:
        _fail("digital_shots_too_many", f"分镜镜头数超过上限（{MAX_SHOTS}）")

    normalized: list[dict] = []
    for index, item in enumerate(shots, start=1):
        if not isinstance(item, dict):
            _fail("digital_shot_invalid", f"第 {index} 个镜头格式非法")
        shot_type = str(item.get("shot_type") or "").strip()
        if shot_type not in SHOT_TYPES:
            _fail("digital_shot_invalid", f"第 {index} 个镜头类型不支持：{shot_type or '空'}")
        try:
            start_ms = int(item.get("start_ms"))
            end_ms = int(item.get("end_ms"))
        except (TypeError, ValueError):
            _fail("digital_timeline_invalid", f"第 {index} 个镜头时间不是整数毫秒")
        if start_ms < 0 or end_ms <= start_ms:
            _fail("digital_timeline_invalid", f"第 {index} 个镜头时长非法（{start_ms}→{end_ms}）")
        if end_ms > duration_ms:
            _fail("digital_timeline_out_of_range", f"第 {index} 个镜头超出音频时长")
        span = end_ms - start_ms
        if span < MIN_SHOT_MS:
            _fail("digital_shot_too_short", f"第 {index} 个镜头过短（{span}ms < {MIN_SHOT_MS}ms）")
        if span > MAX_SHOT_MS:
            _fail("digital_shot_too_long", f"第 {index} 个镜头过长（{span}ms > {MAX_SHOT_MS}ms）")
        normalized.append(
            {
                "seq": len(normalized) + 1,
                "shot_type": shot_type,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "script_text": str(item.get("script_text") or "").strip(),
                "visual_brief": str(item.get("visual_brief") or "").strip(),
                "caption_text": str(item.get("caption_text") or item.get("script_text") or "").strip(),
                "asset_requests": [
                    {
                        "asset_type": str(req.get("asset_type") or "illustration"),
                        "name": str(req.get("name") or ""),
                        "description": str(req.get("description") or ""),
                    }
                    for req in (item.get("asset_requests") or [])
                    if isinstance(req, dict)
                ],
                "reason": str(item.get("reason") or "").strip(),
            }
        )

    normalized.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
    for previous, current in zip(normalized, normalized[1:]):
        if current["start_ms"] < previous["end_ms"]:
            _fail(
                "digital_timeline_overlap",
                f"镜头时间重叠：第 {previous['seq']} 镜结束 {previous['end_ms']}ms，"
                f"第 {current['seq']} 镜开始 {current['start_ms']}ms",
            )
    for index, item in enumerate(normalized, start=1):
        item["seq"] = index
    return normalized


def fallback_storyboard(script_text: str | None, duration_ms: int) -> list[dict]:
    """LLM 失败/输出不合法时的安全模板：整段一个主播镜头。"""
    if duration_ms <= 0:
        return []
    return [
        {
            "seq": 1,
            "shot_type": "presenter",
            "start_ms": 0,
            "end_ms": int(duration_ms),
            "script_text": (script_text or "").strip(),
            "visual_brief": "",
            "caption_text": (script_text or "").strip(),
            "asset_requests": [],
            "reason": "回退模板：整段主播出镜",
        }
    ]


def validate_captions(captions: list[dict], duration_ms: int) -> list[dict]:
    """字幕轨道校验：时间合法、不越界、同轨不重叠；返回按开始时间排序的新列表。"""
    if not captions:
        return []
    if duration_ms <= 0:
        _fail("digital_timeline_invalid", "音频时长缺失，无法校验字幕时间线")
    result: list[dict] = []
    for index, item in enumerate(captions, start=1):
        if not isinstance(item, dict):
            _fail("digital_caption_invalid", f"第 {index} 条字幕格式非法")
        text = str(item.get("text") or "").strip()
        if not text:
            _fail("digital_caption_invalid", f"第 {index} 条字幕文本为空")
        try:
            start_ms = int(item.get("start_ms"))
            end_ms = int(item.get("end_ms"))
        except (TypeError, ValueError):
            _fail("digital_caption_invalid", f"第 {index} 条字幕时间不是整数毫秒")
        if start_ms < 0 or end_ms <= start_ms:
            _fail("digital_timeline_invalid", f"第 {index} 条字幕时长非法")
        if end_ms > duration_ms:
            _fail("digital_timeline_out_of_range", f"第 {index} 条字幕超出音频时长")
        source = str(item.get("source") or "manual").strip().lower()
        if source not in CAPTION_SOURCE:
            source = "manual"
        result.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
                "source": source,
                "enabled": bool(item.get("enabled", True)),
                "style_json": item.get("style_json") if isinstance(item.get("style_json"), dict) else {},
            }
        )
    result.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
    for previous, current in zip(result, result[1:]):
        if current["start_ms"] < previous["end_ms"]:
            _fail(
                "digital_caption_overlap",
                f"字幕时间重叠：{previous['end_ms']}ms 与 {current['start_ms']}ms",
            )
    return result


def to_srt(captions: list[dict]) -> str:
    """生成 SRT 文本（导出独立字幕文件用）。"""

    def _ts(ms: int) -> str:
        ms = max(0, int(ms))
        hours, rem = divmod(ms, 3_600_000)
        minutes, rem = divmod(rem, 60_000)
        seconds, millis = divmod(rem, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"

    lines: list[str] = []
    for index, item in enumerate(captions, start=1):
        lines.append(str(index))
        lines.append(f"{_ts(item['start_ms'])} --> {_ts(item['end_ms'])}")
        lines.append(str(item["text"]))
        lines.append("")
    return "\n".join(lines).strip() + "\n" if lines else ""


def map_shots_to_segments(shots: list[dict], segments: list[dict]) -> list[dict]:
    """把语义镜头映射到 H3 技术片段（方案 §2.6：两层解耦，一个镜头可跨多段）。

    返回每段对应的镜头摘要：[{seq, shot_seq, shot_type, offset_ms, shot_duration_ms}]。
    仅用于渲染阶段决定该技术片段应呈现什么，不修改 H3 分段本身。
    """
    result: list[dict] = []
    for seg in segments:
        seg_start = int(seg.get("start_ms") or 0)
        seg_end = int(seg.get("end_ms") or 0)
        midpoint = (seg_start + seg_end) // 2
        chosen = None
        for shot in shots:
            if int(shot["start_ms"]) <= midpoint < int(shot["end_ms"]):
                chosen = shot
                break
        if chosen is None and shots:
            chosen = shots[-1]
        result.append(
            {
                "segment_seq": seg.get("seq"),
                "shot_seq": chosen.get("seq") if chosen else None,
                "shot_type": chosen.get("shot_type") if chosen else None,
                "offset_ms": max(0, seg_start - int(chosen["start_ms"])) if chosen else 0,
                "shot_duration_ms": int(chosen["end_ms"]) - int(chosen["start_ms"]) if chosen else 0,
            }
        )
    return result
