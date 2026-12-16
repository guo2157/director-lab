"""上下文预算与按章上下文组装（P4，计划 §6.3）。

预算口径：
- 模型声明了 `max_input_tokens` 时取 `min(声明值, llm_context_window_tokens)`，否则取全局窗口；
- 乘 `llm_input_budget_ratio` 后再扣除系统提示词与输出预留；探测失败回落配置值。
- 超预算裁剪顺序（先砍的在前）：
  1. 更远的章节摘要 → 2. 实体的非外形描述 → 3. 低频实体只留名字
  → 4. 最近章节摘要压缩为一句 → 5. 全书梗概压缩。
  本章原文与 H3 约束永不裁剪；本章原文本身超预算只给拆章建议。
"""
from __future__ import annotations

import math
import re
from typing import Any

from sqlalchemy.orm import Session

from app.integrations.model_capability import ModelCapability, fetch_capability
from app.integrations.token_estimate import estimate_input_tokens
from app.models import Series, SeriesAsset, SeriesAssetVariant, SeriesEpisode

__all__ = [
    "H3_CONSTRAINTS",
    "effective_input_budget",
    "mask_quoted_text",
    "assemble_chapter_context",
    "render_context_prompt",
]

H3_CONSTRAINTS = (
    "H3 可拍性约束：单镜 3–10 秒（解析口径严于 H3 单段 15 秒上限）、2K、原生声音；"
    "每镜写清谁在画面里、物理动作、一个运镜及速度、光线、声音；"
    "人物发型、服饰、配饰逐项写明保持一致；换装/受伤写进造型行与镜头 costume/injury 状态，不拆角色；"
    "人名只用实体表标准名，不加括号、不用别名；心理描写外化为可拍动作；单镜一个动作焦点。"
)

_QUOTE_RE = re.compile(
    r"“[^”]*”|「[^」]*」|『[^』]*』|\"[^\"]*\"|'[^']*'|（[^）]*）|\([^)]*\)"
)
MAX_RECENT_SUMMARIES = 3
MAX_EXTRA_SUMMARIES = 5
_OUTPUT_RESERVE_RATIO_CAP = 0.15
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\n]")


def _settings_window(settings: Any) -> tuple[int, str]:
    window = int(getattr(settings, "llm_context_window_tokens", 0) or 0)
    return window, "config"


def _model_input_limit(settings: Any, model: str | None) -> int | None:
    model_name = (model or getattr(settings, "llm_model", "") or "").strip()
    if not model_name:
        return None
    base_url = str(getattr(settings, "llm_base_url", "") or "").strip()
    api_key = str(getattr(settings, "llm_api_key", "") or "").strip()
    if not base_url or not api_key:
        return None
    try:
        cap: ModelCapability | None = fetch_capability(base_url, api_key, model_name)
    except Exception:  # noqa: BLE001 - 探测失败回落配置值
        return None
    if cap is None or not cap.max_input_tokens:
        return None
    return int(cap.max_input_tokens)


def effective_input_budget(
    settings: Any,
    model: str | None = None,
    *,
    system_prompt: str = "",
) -> int:
    """有效输入 token 预算：窗口 × 输入占比 − 系统提示词 − 输出预留。"""
    config_window, source = _settings_window(settings)
    declared = _model_input_limit(settings, model)
    if declared and declared > 0:
        window = min(declared, config_window) if config_window > 0 else declared
        source = "model_capability"
    else:
        window = config_window
    if window <= 0:
        return 0
    raw_ratio = getattr(settings, "llm_input_budget_ratio", None)
    ratio = 0.6 if raw_ratio is None else float(raw_ratio)
    if ratio <= 0:
        return 0
    budget = int(window * ratio)
    system_reserve = (
        estimate_input_tokens(system_prompt, settings=settings) if system_prompt else 0
    )
    max_tokens = int(getattr(settings, "llm_max_tokens", 4096) or 4096)
    output_reserve = min(max_tokens, int(window * _OUTPUT_RESERVE_RATIO_CAP))
    return max(0, budget - system_reserve - output_reserve)


def mask_quoted_text(text: str) -> str:
    """屏蔽引号内台词：实体命中只看正文叙述，不在台词里找名字。"""
    return _QUOTE_RE.sub(" ", text or "")


def _count_mentions(masked: str, keys: list[str]) -> int:
    total = 0
    for key in keys:
        if not key:
            continue
        total += masked.count(key)
    return total


def _first_sentence(text: str, *, limit: int = 80) -> str:
    source = (text or "").strip()
    if not source:
        return ""
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(source) if p.strip()]
    first = parts[0] if parts else source
    return first[:limit]


def _entity_lines(entities: list[dict[str, Any]]) -> str:
    if not entities:
        return "（本章未命中实体表中的实体）"
    lines: list[str] = []
    for e in entities:
        if e.get("only_name"):
            lines.append(f"- {e['canonical_name']}（{e['asset_type']}）")
            continue
        parts = [f"- {e['canonical_name']}（{e['asset_type']}）"]
        if not e.get("strip_non_appearance"):
            if e.get("aliases"):
                parts.append("别名：" + "、".join(e["aliases"]))
        if e.get("appearance"):
            parts.append("外形：" + e["appearance"])
        if not e.get("strip_non_appearance") and e.get("variants"):
            parts.append("造型：" + "、".join(e["variants"]))
        lines.append("｜".join(parts))
    return "\n".join(lines)


def _summaries_text(summaries: list[dict[str, Any]]) -> str:
    if not summaries:
        return ""
    lines = []
    for row in summaries:
        prefix = f"第{row['episode_number']}章"
        text = row.get("text") or row.get("summary") or ""
        lines.append(f"{prefix}：{text}")
    return "\n".join(lines)


def _render_parts(
    *,
    chapter_text: str,
    entities: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
    book_summary: str,
    targets_text: str,
) -> dict[str, str]:
    return {
        "entities": _entity_lines(entities),
        "recent_summaries": _summaries_text(summaries),
        "book_summary": book_summary or "（暂无全书梗概）",
        "targets": targets_text,
        "h3_constraints": H3_CONSTRAINTS,
        "chapter_text": chapter_text,
    }


def _total_tokens(parts: dict[str, str], settings: Any) -> int:
    return sum(estimate_input_tokens(text, settings=settings) for text in parts.values())


def assemble_chapter_context(
    db: Session,
    episode: SeriesEpisode,
    *,
    settings: Any = None,
    model: str | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """组装本章生成上下文并返回 (prompt_parts, budget_report)。

    prompt_parts 为分段文本字典；budget_report 记录预算、裁剪步骤与拆章建议。
    """
    from app.core.config import get_settings

    settings = settings or get_settings()
    chapter_text = (episode.chapter_text or "").strip()
    series = db.get(Series, episode.series_id)
    if series is None:
        raise ValueError("episode series missing")

    masked = mask_quoted_text(chapter_text)
    rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == episode.series_id,
            SeriesAsset.asset_id.is_(None),
            SeriesAsset.lifecycle_status == "active",
            SeriesAsset.entity_status.notin_(("merged", "archived")),
        )
        .order_by(SeriesAsset.asset_type.asc(), SeriesAsset.canonical_name.asc())
        .all()
    )
    entity_states: list[dict[str, Any]] = []
    for row in rows:
        keys = [row.canonical_name] + list(row.aliases or [])
        if not any(k and k in chapter_text for k in keys):
            continue
        frequency = _count_mentions(masked, [k for k in keys if k])
        if frequency <= 0:
            continue
        variants = (
            db.query(SeriesAssetVariant)
            .filter(
                SeriesAssetVariant.series_asset_id == row.id,
                SeriesAssetVariant.lifecycle_status == "active",
            )
            .all()
        )
        entity_states.append(
            {
                "id": row.id,
                "canonical_name": row.canonical_name,
                "asset_type": row.asset_type,
                "aliases": list(row.aliases or []),
                "appearance": row.appearance or "",
                "variants": [v.name for v in variants],
                "frequency": frequency,
                "strip_non_appearance": False,
                "only_name": False,
            }
        )
    # 低频优先裁剪
    entity_states.sort(key=lambda e: (e["frequency"], e["canonical_name"]))

    # 前序章节摘要：最近 3 章 + 更远最多 5 章
    prev_eps = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == episode.series_id,
            SeriesEpisode.episode_number < episode.episode_number,
            SeriesEpisode.chapter_summary.isnot(None),
            SeriesEpisode.chapter_summary != "",
        )
        .order_by(SeriesEpisode.episode_number.desc())
        .all()
    )
    summaries: list[dict[str, Any]] = []
    for idx, ep in enumerate(prev_eps):
        if idx >= MAX_RECENT_SUMMARIES + MAX_EXTRA_SUMMARIES:
            break
        summaries.append(
            {
                "episode_number": ep.episode_number,
                "summary": ep.chapter_summary,
                "text": ep.chapter_summary,
                "recent": idx < MAX_RECENT_SUMMARIES,
                "compressed": False,
            }
        )
    # 渲染顺序按章节升序
    summaries.sort(key=lambda s: s["episode_number"])

    targets_text = (
        f"每集目标时长：{int(getattr(series, 'target_episode_seconds', 120) or 120)} 秒；"
        f"目标镜头数：{int(getattr(series, 'target_shots_min', 20) or 20)}–"
        f"{int(getattr(series, 'target_shots_max', 30) or 30)} 个"
    )
    book_summary_full = series.book_summary or ""
    book_summary = book_summary_full

    def _parts() -> dict[str, str]:
        return _render_parts(
            chapter_text=chapter_text,
            entities=entity_states,
            summaries=summaries,
            book_summary=book_summary,
            targets_text=targets_text,
        )

    budget = effective_input_budget(settings, model, system_prompt=H3_CONSTRAINTS)
    parts = _parts()
    est_before = _total_tokens(parts, settings)
    trims: list[dict[str, Any]] = []

    def _over() -> bool:
        return budget > 0 and _total_tokens(_parts(), settings) > budget

    # 1. 更远的章节摘要（非最近 3 章，从最早/最远开始删）
    if _over():
        for row in list(summaries):
            if not row["recent"] and _over():
                summaries.remove(row)
                trims.append(
                    {"step": "distant_summary", "detail": f"移除第{row['episode_number']}章摘要"}
                )

    # 2. 实体的非外形描述（低频优先）
    if _over():
        for entity in entity_states:
            if not _over():
                break
            if not entity["strip_non_appearance"]:
                entity["strip_non_appearance"] = True
                trims.append(
                    {
                        "step": "entity_non_appearance",
                        "detail": f"移除「{entity['canonical_name']}」别名/造型描述",
                    }
                )

    # 3. 低频实体只留名字
    if _over():
        for entity in entity_states:
            if not _over():
                break
            if not entity["only_name"]:
                entity["only_name"] = True
                trims.append(
                    {
                        "step": "low_frequency_entity_name_only",
                        "detail": f"「{entity['canonical_name']}」只保留名字",
                    }
                )

    # 4. 最近章节摘要压缩为一句
    if _over():
        for row in summaries:
            if not _over():
                break
            if not row["compressed"]:
                row["text"] = _first_sentence(row["summary"], limit=60)
                row["compressed"] = True
                trims.append(
                    {"step": "recent_summary_sentence", "detail": f"压缩第{row['episode_number']}章摘要为一句"}
                )

    # 5. 全书梗概压缩
    if _over() and book_summary:
        book_summary = _first_sentence(book_summary_full, limit=120)
        trims.append({"step": "book_summary_compress", "detail": "全书梗概压缩为一句"})

    parts = _parts()
    est = _total_tokens(parts, settings)
    over_budget = budget > 0 and est > budget
    suggested_segments = 0
    if over_budget and chapter_text:
        chapter_tokens = estimate_input_tokens(chapter_text, settings=settings)
        suggested_segments = max(2, int(math.ceil(chapter_tokens / max(1, budget))))

    config_window, _ = _settings_window(settings)
    declared = _model_input_limit(settings, model)
    effective_window = (
        min(declared, config_window) if declared and config_window > 0 else (declared or config_window)
    )
    report = {
        "budget_tokens": budget,
        "effective_window": effective_window,
        "source": "model_capability" if declared else "config",
        "estimated_tokens": est,
        "estimated_tokens_before_trims": est_before,
        "trims": trims,
        "over_budget": over_budget,
        "suggested_segments": suggested_segments,
        "chapter_chars": len(chapter_text),
        "entity_count": len(entity_states),
        "summary_count": len(summaries),
    }
    return parts, report


def render_context_prompt(prompt_parts: dict[str, str]) -> str:
    """把分段上下文渲染成给 LLM 的用户输入（不含系统提示词）。"""
    sections = [
        ("【本书梗概】", prompt_parts.get("book_summary") or ""),
        ("【前情摘要】", prompt_parts.get("recent_summaries") or "（无）"),
        ("【本章相关实体（标准名/别名/外形/造型）】", prompt_parts.get("entities") or ""),
        ("【系列目标值】", prompt_parts.get("targets") or ""),
        ("【可拍性约束】", prompt_parts.get("h3_constraints") or ""),
        ("【本章原文】", prompt_parts.get("chapter_text") or ""),
    ]
    return "\n\n".join(f"{title}\n{body}" for title, body in sections if body is not None)
