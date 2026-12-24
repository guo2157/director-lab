"""数字人口播：文案 → 语义分镜（Phase 3）。

流程（方案 §7）：
1. 文案切句（`storyboard.split_script_sentences`）+ 句级初始时间估算（标 source="estimated"）；
2. 让 LLM 只决定「每句/每段该配什么镜头」，**不输出毫秒时间**；时间由程序按句子顺序对齐；
3. 归一化：按 script_text 对齐到句子区间 → 合并过短镜头 → `storyboard.validate_shots` 校验；
4. 任何一步失败（LLM 不可用 / JSON 非法 / 对齐失败）→ 回退为整段或分段的「主播口播」安全模板，
   绝不因分镜失败阻断用户成片。
"""
from __future__ import annotations

import logging
import re

from app.mv import storyboard

logger = logging.getLogger(__name__)

STORYBOARD_VERSION = 1
# 没有 LLM 时按这个时长把句子合成若干主播镜头（也是回退模板的切分粒度）
FALLBACK_GROUP_MS = 8000
# 短于该时长的镜头会与相邻同类型镜头合并（避免碎镜头）
MERGE_BELOW_MS = storyboard.MIN_SHOT_MS + 400

SYSTEM_PROMPT = """你是口播短视频导演。用户给你一段口播文案，请为它安排镜头。
只返回 JSON，结构如下（不要 markdown 代码块）：
{
  "global_visual_style": "整体画面风格，一句话",
  "shots": [
    {
      "shot_type": "presenter | broll_image | title_card",
      "script_text": "该镜头对应的讲解原文（必须逐字摘抄原文，按顺序、不重复、不遗漏）",
      "visual_brief": "画面意图：主体、动作、构图、镜头运动；presenter 镜头写人物身份保持与语气",
      "caption_text": "字幕文本，通常等于 script_text",
      "asset_requests": [{"asset_type": "illustration|scene|product|prop", "name": "", "description": ""}],
      "reason": "为什么这样安排"
    }
  ]
}
规则：
- 不要输出任何时间/毫秒字段，时间由系统按句子对齐计算。
- 连续讲解不需要切镜时可全部使用 presenter；抽象概念用 broll_image 图解；标题/章节用 title_card。
- asset_requests 只在文案确实提到具体物体、场景、实验器材、产品时才给；没有就给空数组。
- 不要编造原文里没有的事实、数值、专有名词；画面文字由程序渲染，不要要求在图片里写文字。"""

_SENTENCE_PUNCT = re.compile(r"[\s，,。.！!？?；;：:、\"'“”‘’()（）《》<>\[\]【】…—\-]+")


def _norm(text: str | None) -> str:
    return _SENTENCE_PUNCT.sub("", (text or "").strip())


def build_plan_messages(
    sentences: list[str], *, global_style: str | None = None
) -> tuple[str, str]:
    """构造 LLM 分镜消息（system, user）。"""
    lines = [f"{index}. {text}" for index, text in enumerate(sentences, start=1)]
    user = "口播文案（按句切分）：\n" + "\n".join(lines)
    if global_style:
        user += f"\n\n整体视觉风格要求：{global_style}"
    return SYSTEM_PROMPT, user


def _align_shots(raw_shots: list[dict], timings: list[dict]) -> list[dict]:
    """把 LLM 输出（无时间）的镜头按 script_text 对齐到句子时间区间。"""
    aligned: list[dict] = []
    cursor = 0
    for raw in raw_shots or []:
        if not isinstance(raw, dict):
            continue
        target = _norm(raw.get("script_text"))
        if not target:
            continue
        consumed_text = ""
        end_idx = cursor
        while end_idx < len(timings) and len(_norm(consumed_text)) < len(target):
            consumed_text += timings[end_idx]["text"]
            end_idx += 1
        if _norm(consumed_text) != target:
            # 宽松匹配失败（LLM 改写/漏句）→ 该镜头丢弃，后续句由兜底补齐
            logger.warning("分镜对齐失败，丢弃镜头: %s", str(raw.get("script_text"))[:40])
            continue
        start_ms = timings[cursor]["start_ms"]
        end_ms = timings[end_idx - 1]["end_ms"]
        shot = dict(raw)
        shot["start_ms"] = start_ms
        shot["end_ms"] = end_ms
        aligned.append(shot)
        cursor = end_idx
    if aligned and cursor < len(timings):
        # 剩余句子并进最后一个镜头，避免丢文案
        aligned[-1]["end_ms"] = timings[-1]["end_ms"]
    return aligned


def _merge_shots(shots: list[dict]) -> list[dict]:
    """合并过短或相邻同类型的镜头（同类型且相接时合并，保留前一镜的 visual_brief）。"""
    if not shots:
        return []
    ordered = sorted(shots, key=lambda item: (int(item["start_ms"]), int(item["end_ms"])))
    merged: list[dict] = []
    for shot in ordered:
        if not merged:
            merged.append(dict(shot))
            continue
        prev = merged[-1]
        span = int(prev["end_ms"]) - int(prev["start_ms"])
        touching = abs(int(shot["start_ms"]) - int(prev["end_ms"])) <= 1
        short = span < MERGE_BELOW_MS or (int(shot["end_ms"]) - int(shot["start_ms"])) < MERGE_BELOW_MS
        same_type = shot.get("shot_type") == prev.get("shot_type")
        if touching and (same_type or short) and (int(shot["end_ms"]) - int(prev["start_ms"])) <= storyboard.MAX_SHOT_MS:
            prev["end_ms"] = shot["end_ms"]
            prev["script_text"] = (str(prev.get("script_text") or "") + str(shot.get("script_text") or "")).strip()
            prev["caption_text"] = (str(prev.get("caption_text") or "") + str(shot.get("caption_text") or "")).strip()
            if not prev.get("visual_brief") and shot.get("visual_brief"):
                prev["visual_brief"] = shot["visual_brief"]
            prev["asset_requests"] = [
                *(prev.get("asset_requests") or []),
                *(shot.get("asset_requests") or []),
            ]
            continue
        merged.append(dict(shot))
    return merged


def _fallback_shots(sentences: list[str], timings: list[dict], duration_ms: int) -> list[dict]:
    """无 LLM / 失败时的分段主播模板：按 ~8 秒一组把句子合成主播镜头。"""
    if duration_ms <= 0:
        return []
    groups: list[dict] = []
    current: dict | None = None
    for timing in timings:
        if current is None:
            current = {
                "shot_type": "presenter",
                "start_ms": timing["start_ms"],
                "end_ms": timing["end_ms"],
                "script_text": timing["text"],
                "caption_text": timing["text"],
                "visual_brief": "",
                "asset_requests": [],
                "reason": "回退模板：按段落主播出镜",
            }
        else:
            current["end_ms"] = timing["end_ms"]
            current["script_text"] += timing["text"]
            current["caption_text"] += timing["text"]
        if current["end_ms"] - current["start_ms"] >= FALLBACK_GROUP_MS:
            groups.append(current)
            current = None
    if current is not None:
        groups.append(current)
    return groups


def plan_storyboard(
    script_text: str,
    duration_ms: int,
    *,
    llm=None,
    global_style: str | None = None,
) -> dict:
    """生成语义分镜计划。

    返回 {"storyboard_version", "global_visual_style", "shots", "source": "llm"|"fallback",
    "timeline_source": "estimated"}；`llm` 需实现 `chat_json(system, user)`，为 None 时直接走回退模板。
    """
    sentences = storyboard.split_script_sentences(script_text)
    if not sentences or duration_ms <= 0:
        return {
            "storyboard_version": STORYBOARD_VERSION,
            "global_visual_style": global_style or "",
            "shots": [],
            "source": "empty",
            "timeline_source": "estimated",
        }
    timings = storyboard.estimate_sentence_timings(sentences, duration_ms)

    shots: list[dict] = []
    source = "fallback"
    style = global_style or ""
    if llm is not None:
        try:
            system, user = build_plan_messages(sentences, global_style=global_style)
            raw = llm.chat_json(system, user)
            raw_shots = raw.get("shots") if isinstance(raw, dict) else None
            style = str((raw or {}).get("global_visual_style") or style)
            aligned = _align_shots(raw_shots or [], timings)
            shots = storyboard.validate_shots(_merge_shots(aligned), duration_ms)
            source = "llm"
        except Exception as exc:  # noqa: BLE001 - 分镜失败不应阻断成片
            logger.warning("分镜计划失败，回退回退模板: %s", exc)
            shots = []

    if not shots:
        source = "fallback"
        shots = storyboard.validate_shots(_fallback_shots(sentences, timings, duration_ms), duration_ms)

    return {
        "storyboard_version": STORYBOARD_VERSION,
        "global_visual_style": style,
        "shots": shots,
        "source": source,
        "timeline_source": "estimated",
    }
