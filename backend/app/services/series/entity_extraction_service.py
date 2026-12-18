"""小说实体表：逐章提取实体 + 别名 + 外形描述 + 本章摘要，合并为系列实体表（P3）。

纪律（docs/series-novel/implementation-plan.md §6.2）：
- 每次 LLM 调用只装一章原文；失败可按章重试，不装配多章。
- 标准名或别名完全相等 → 代码合并；名字相近 → LLM 判别 same/different/unsure，
  same 和 unsure 都进「待确认合并」清单，**不自动合并**。
- 文字实体 upsert 到 `series_assets`（`asset_id=None`，`entity_status=draft`），
  按系列 + 类型 + 标准名幂等；任何合并保存快照可撤销。
- 用户确认整表后生成全书梗概（各章摘要 map-reduce，有长度上限）。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.models import (
    Series,
    SeriesAsset,
    SeriesAssetVariant,
    SeriesEntityMergeCandidate,
    SeriesEpisode,
    ids,
)
from app.services import errors
from app.services.character_alias import build_alias_record
from app.services.prompt_store import _register_default
from app.services.series import asset_gate_service
from app.services.series.asset_library_service import normalize_name

ENTITY_EXTRACT_SYSTEM = _register_default("series_entity_extract_system", """你是长篇小说实体抽取助理。每次只处理一章原文，抽取本章出现的角色、场景、道具、造型与本章摘要，输出严格 JSON。
输出字段：
{
  "characters": [{"name": "标准名", "aliases": ["别名"], "appearance": "外形描述", "evidence": "原文依据"}],
  "scenes": [{"name": "场景全名", "aliases": [], "appearance": "场景视觉描述", "evidence": "原文依据"}],
  "props": [{"name": "道具名", "aliases": [], "appearance": "道具视觉描述", "evidence": "原文依据"}],
  "costumes": [{"character": "角色标准名", "name": "造型/变体名", "description": "造型说明", "evidence": "原文依据"}],
  "summary": "本章摘要"
}
规则：
1. name 用本章最正式、最完整的名字；括号里的称呼不写进 name，拆进 aliases 数组。
2. 角色 appearance 按「年龄性别、脸型五官、发型发色、服饰、配饰、体型、气质」顺序写 60–120 字；服饰属于造型/变体层，基础外貌保持稳定。
3. evidence 摘录原文一句作为依据；不得编造原文没有的实体。
4. summary 用「日/夜，内/外，场景全名，谁对谁做了什么」格式写本章摘要，2–4 句。
5. 只输出 JSON，不要输出解释文字。""")

ENTITY_MERGE_JUDGE_SYSTEM = _register_default("series_entity_merge_judge_system", """你负责判断长篇小说中两个实体名是否指向同一个对象。
用户会给出实体类型、两个名字、别名、外形描述与共现章节。只输出 JSON：
{"verdict":"same|different|unsure","reason":"一句话理由"}
判定原则：
- 同名不同身份、不同称谓但指向同一人、同一地点的简称都应判 same；
- 父子/兄弟/主仆等不同角色判 different；
- 证据不足时判 unsure，不要强行归类。""")

BOOK_SUMMARY_SYSTEM = _register_default("series_book_summary_system", """你是小说责编。请根据给定的各章摘要生成全书梗概（map-reduce 的汇总步骤）。
要求：
1. 只使用摘要中已有的事实，不编造人物、事件与结局；
2. 按故事推进顺序写清主要人物、核心冲突、关键转折与结局走向；
3. 中文，1200 字以内，只输出梗概正文，不要标题和解释。""")

BOOK_SUMMARY_MAX_CHARS = 1500
BOOK_SUMMARY_BATCH_CHARS = 4000
_EXTRACT_TYPES = ("characters", "scenes", "props")
_TYPE_MAP = {"characters": "character", "scenes": "scene", "props": "prop"}

# 称谓后缀：只在匹配键上去掉，展示的标准名保持原样
_HONORIFIC_SUFFIXES = (
    "先生", "小姐", "大人", "师兄", "师姐", "师弟", "师妹", "师父", "师傅", "老师",
    "哥哥", "姐姐", "叔叔", "阿姨", "爷爷", "奶奶", "公子", "姑娘",
    "哥", "姐", "叔", "伯", "爷", "婶", "嫂",
)
_KEY_PUNCT_RE = re.compile(r"[\s·・.\-—_]+")


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def entity_match_key(name: str | None) -> str:
    """实体匹配键：全半角/空白/标点/称谓后缀归一（展示名不变）。"""
    text = unicodedata.normalize("NFKC", str(name or "")).strip()
    text = _KEY_PUNCT_RE.sub("", text).lower()
    for suffix in _HONORIFIC_SUFFIXES:
        if len(text) - len(suffix) >= 2 and text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text


def _clean_entity(item: dict, entity_type: str) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    raw_name = str(item.get("name") or "").strip()
    if not raw_name:
        return None
    main, bracket_aliases, _ = build_alias_record(raw_name)
    aliases: list[str] = []
    seen = {entity_match_key(main)}
    for alias in list(item.get("aliases") or []) + bracket_aliases:
        alias_text = str(alias or "").strip()
        key = entity_match_key(alias_text)
        if not key or key in seen:
            continue
        seen.add(key)
        aliases.append(alias_text)
    return {
        "name": main[:200],
        "aliases": aliases[:20],
        "appearance": str(item.get("appearance") or "").strip()[:2000],
        "evidence": str(item.get("evidence") or "").strip()[:1000],
        "entity_type": entity_type,
    }


def _clean_costume(item: dict) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    character = str(item.get("character") or "").strip()
    if not name or not character:
        return None
    return {
        "character": character[:200],
        "name": name[:120],
        "description": str(item.get("description") or "").strip()[:1000],
        "evidence": str(item.get("evidence") or "").strip()[:500],
    }


def extract_chapter_entities(episode: SeriesEpisode, *, client: Any = None) -> dict[str, Any]:
    """对单章调用 LLM 抽取实体，返回规范化结构（不写库）。"""
    source = (episode.chapter_text or episode.title or "").strip()
    if not source:
        raise errors.invalid_request("章节正文为空，无法提取实体")
    from app.integrations.llm import LLMClient
    from app.services.prompt_store import get_prompt

    llm = client or LLMClient()
    system = get_prompt("series_entity_extract_system")
    user = f"章节标题：{episode.chapter_title or episode.title or ''}\n原文：\n{source}"
    raw = llm.chat_json(system, user)
    result: dict[str, Any] = {}
    for key in _EXTRACT_TYPES:
        items = []
        for item in raw.get(key) or []:
            cleaned = _clean_entity(item, _TYPE_MAP[key])
            if cleaned is not None:
                items.append(cleaned)
        result[key] = items
    result["costumes"] = [
        c for c in (_clean_costume(item) for item in (raw.get("costumes") or [])) if c
    ]
    result["summary"] = str(raw.get("summary") or "").strip()[:2000]
    return result


def episode_extraction_is_current(episode: SeriesEpisode) -> bool:
    """该章是否已有与当前原文匹配的提取结果（用于幂等跳过，避免重复调用 LLM）。"""
    data = episode.entity_extraction
    if not isinstance(data, dict) or not data:
        return False
    stored_hash = data.get("chapter_hash")
    if stored_hash:
        from app.services.series.chapter_import_service import content_hash

        current_hash = episode.chapter_hash or content_hash(
            episode.chapter_text or episode.title or ""
        )
        return stored_hash == current_hash
    # 历史快照未记录章节哈希：只有章节被改写过（chapter_changed）才需要重新提取
    return not data.get("chapter_changed")


def store_episode_extraction(
    db: Session, episode: SeriesEpisode, result: dict[str, Any]
) -> SeriesEpisode:
    """把单章提取结果存入 episode（摘要 + 原始提取快照）。"""
    from app.services.series.chapter_import_service import content_hash

    now = _now()
    episode.chapter_summary = result.get("summary") or ""
    episode.entity_extraction = {
        **result,
        "chapter_hash": episode.chapter_hash
        or content_hash(episode.chapter_text or episode.title or ""),
        "extracted_at": now.isoformat(),
        "episode_number": episode.episode_number,
    }
    episode.updated_at = now
    db.flush()
    return episode


# ---------------------------------------------------------------- 合并


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        cur = [i]
        for j, cb in enumerate(b, start=1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _entity_keys(canonical_name: str, aliases: list[str] | None) -> set[str]:
    keys = {entity_match_key(canonical_name)}
    for alias in aliases or []:
        keys.add(entity_match_key(alias))
    keys.discard("")
    return keys


def pair_similarity_reason(a: SeriesAsset, b: SeriesAsset) -> str | None:
    """名字相近判定：编辑距离 ≤ 1 / 包含关系 / 共享姓氏。"""
    ka = entity_match_key(a.canonical_name)
    kb = entity_match_key(b.canonical_name)
    if not ka or not kb or ka == kb:
        return None
    if _levenshtein(ka, kb) <= 1:
        return "edit_distance_le_1"
    if (ka in kb or kb in ka) and min(len(ka), len(kb)) >= 2:
        return "containment"
    if len(ka) >= 2 and len(kb) >= 2 and ka[0] == kb[0]:
        return "shared_surname"
    return None


def judge_entity_pair(
    series: Series,
    a: SeriesAsset,
    b: SeriesAsset,
    reason: str,
    *,
    client: Any = None,
) -> tuple[str, str]:
    """把候选对交给 LLM 判别 same/different/unsure；失败/未配置回落 unsure。"""
    from app.integrations.llm import LLMClient, LLMError
    from app.services.prompt_store import get_prompt

    user = (
        f"系列：{series.name}\n类型：{a.asset_type}\n"
        f"候选规则：{reason}\n"
        f"实体A：标准名={a.canonical_name}；别名={a.aliases or []}；外形={a.appearance or ''}；"
        f"出现章节={a.source_chapters or []}\n"
        f"实体B：标准名={b.canonical_name}；别名={b.aliases or []}；外形={b.appearance or ''}；"
        f"出现章节={b.source_chapters or []}\n"
        f"共现章节={sorted(set(a.source_chapters or []) & set(b.source_chapters or []))}"
    )
    try:
        llm = client or LLMClient()
        raw = llm.chat_json(get_prompt("series_entity_merge_judge_system"), user)
        verdict = str(raw.get("verdict") or "unsure").strip().lower()
        if verdict not in ("same", "different", "unsure"):
            verdict = "unsure"
        return verdict, str(raw.get("reason") or "")[:500]
    except (LLMError, Exception) as exc:  # noqa: BLE001 - 判别失败进待确认而不是自动合并
        return "unsure", f"LLM 判别不可用：{type(exc).__name__}"


def _snapshot_entity(row: SeriesAsset) -> dict[str, Any]:
    return {
        "canonical_name": row.canonical_name,
        "aliases": list(row.aliases or []),
        "appearance": row.appearance,
        "description": row.description,
        "entity_status": row.entity_status,
        "merged_into_id": row.merged_into_id,
        "source_chapters": list(row.source_chapters or []),
        "lifecycle_status": row.lifecycle_status,
    }


def _restore_entity(row: SeriesAsset, snap: dict[str, Any]) -> None:
    row.canonical_name = snap.get("canonical_name") or row.canonical_name
    row.aliases = list(snap.get("aliases") or [])
    row.appearance = snap.get("appearance")
    row.description = snap.get("description")
    row.entity_status = snap.get("entity_status") or "draft"
    row.merged_into_id = snap.get("merged_into_id")
    row.source_chapters = list(snap.get("source_chapters") or [])
    row.lifecycle_status = snap.get("lifecycle_status") or "active"
    row.updated_at = _now()


def _merge_aliases(base: list[str], extra: list[str], canonical: str) -> list[str]:
    seen = {normalize_name(canonical)}
    out: list[str] = []
    for alias in list(base or []) + list(extra or []):
        text = str(alias or "").strip()
        key = normalize_name(text)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _upsert_merge_candidate(
    db: Session,
    *,
    series_id: str,
    a_id: str,
    b_id: str,
    kind: str,
    verdict: str | None = None,
    reason: str | None = None,
    snapshot: dict | None = None,
    status: str | None = None,
) -> SeriesEntityMergeCandidate:
    existing = (
        db.query(SeriesEntityMergeCandidate)
        .filter(
            SeriesEntityMergeCandidate.series_id == series_id,
            SeriesEntityMergeCandidate.entity_a_id == a_id,
            SeriesEntityMergeCandidate.entity_b_id == b_id,
            SeriesEntityMergeCandidate.kind == kind,
        )
        .first()
    )
    now = _now()
    if existing is not None:
        if status is not None:
            existing.status = status
        if verdict is not None:
            existing.verdict = verdict
        if reason is not None:
            existing.reason = reason
        if snapshot is not None:
            existing.snapshot = snapshot
        existing.updated_at = now
        return existing
    row = SeriesEntityMergeCandidate(
        id=ids.new_id("sem"),
        series_id=series_id,
        entity_a_id=a_id,
        entity_b_id=b_id,
        kind=kind,
        status=status or ("merged" if kind == "exact" else "pending"),
        verdict=verdict,
        reason=reason,
        snapshot=snapshot,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    return row


def _build_groups(episodes: list[SeriesEpisode]) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for ep in sorted(episodes, key=lambda e: e.episode_number):
        data = ep.entity_extraction or {}
        chapter_no = ep.episode_number
        for key in _EXTRACT_TYPES:
            for item in data.get(key) or []:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                canonical = str(item["name"]).strip()
                aliases = [str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()]
                keys = _entity_keys(canonical, aliases)
                keys.discard("")
                if not keys:
                    continue
                contribution = {
                    "canonical": canonical,
                    "aliases": aliases,
                    "appearance": str(item.get("appearance") or "").strip(),
                    "evidence": str(item.get("evidence") or "").strip(),
                    "chapter": chapter_no,
                    "episode_id": ep.id,
                }
                matches = [
                    g for g in groups if g["type"] == _TYPE_MAP[key] and (g["keys"] & keys)
                ]
                if matches:
                    primary = matches[0]
                    primary["contributions"].append(contribution)
                    primary["keys"] |= keys
                    for other in matches[1:]:
                        primary["contributions"].extend(other["contributions"])
                        primary["keys"] |= other["keys"]
                        groups.remove(other)
                else:
                    groups.append(
                        {
                            "type": _TYPE_MAP[key],
                            "keys": set(keys),
                            "contributions": [contribution],
                        }
                    )
    # 组级汇总字段
    for g in groups:
        contribs = g["contributions"]
        g["canonical"] = contribs[0]["canonical"]
        g["aliases"] = _merge_aliases(
            [a for c in contribs for a in c["aliases"]],
            [c["canonical"] for c in contribs[1:]],
            g["canonical"],
        )
        g["appearance"] = max((c["appearance"] for c in contribs), key=len, default="")
        g["chapters"] = sorted({c["chapter"] for c in contribs})
    return groups


def merge_series_entities(
    db: Session,
    series: Series,
    *,
    client: Any = None,
    judge: Callable[..., tuple[str, str]] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """把各章提取结果精确合并并 upsert 到 series_assets；生成待确认候选对。"""
    # 基线门通过后：新实体直接 confirmed + is_incremental，不参与门控
    asset_gate_service.ensure_assets_gate_passed(db, series)
    incremental = series.assets_gate_passed_at is not None
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    episodes = [e for e in episodes if e.entity_extraction]
    groups = _build_groups(episodes)
    now = _now()
    created = updated = exact_merges = 0

    # 已审核入库的基线实体也要参与同名匹配（asset_id 非空），避免重跑提取时重复建实体
    existing_rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series.id,
            SeriesAsset.lifecycle_status == "active",
            SeriesAsset.entity_status.notin_(("merged", "archived")),
        )
        .order_by(SeriesAsset.created_at.asc(), SeriesAsset.id.asc())
        .all()
    )
    active_text_rows = list(existing_rows)

    for group in groups:
        keys = group["keys"]
        survivor = next(
            (
                r
                for r in active_text_rows
                if r.asset_type == group["type"]
                and (
                    normalize_name(r.canonical_name) in keys
                    or any(normalize_name(a) in keys for a in (r.aliases or []))
                )
            ),
            None,
        )
        if survivor is None:
            survivor = SeriesAsset(
                id=ids.series_asset_id(),
                series_id=series.id,
                asset_id=None,
                created_at=now,
                asset_type=group["type"],
                canonical_name=group["canonical"][:200],
                aliases=[],
                description=None,
                appearance=group["appearance"],
                lifecycle_status="active",
                entity_status="confirmed" if incremental else "draft",
                is_incremental=incremental,
                source_chapters=list(group["chapters"]),
                updated_at=now,
            )
            db.add(survivor)
            db.flush()
            active_text_rows.append(survivor)
            created += 1
        before_snapshot = _snapshot_entity(survivor)
        if survivor.id in [r.id for r in active_text_rows]:
            before_aliases = list(survivor.aliases or [])
            survivor.aliases = _merge_aliases(
                survivor.aliases or [], group["aliases"], survivor.canonical_name
            )
            if not survivor.appearance and group["appearance"]:
                survivor.appearance = group["appearance"]
            chapters = sorted(set(survivor.source_chapters or []) | set(group["chapters"]))
            survivor.source_chapters = chapters
            survivor.updated_at = now
            if before_aliases != survivor.aliases:
                updated += 1

        # 组内不同标准名 → 生成被吸收实体行（merged + merged_into_id），可撤销
        distinct = {}
        for c in group["contributions"]:
            key = normalize_name(c["canonical"])
            if key and key != normalize_name(survivor.canonical_name):
                distinct.setdefault(key, c)
        for key, contrib in distinct.items():
            extra_name = contrib["canonical"][:200]
            absorbed = (
                db.query(SeriesAsset)
                .filter(
                    SeriesAsset.series_id == series.id,
                    SeriesAsset.asset_type == group["type"],
                    SeriesAsset.asset_id.is_(None),
                    SeriesAsset.canonical_name == extra_name,
                )
                .first()
            )
            snapshot_a = None
            if absorbed is None:
                snapshot_a = before_snapshot
                absorbed = SeriesAsset(
                    id=ids.series_asset_id(),
                    series_id=series.id,
                    asset_id=None,
                    created_at=now,
                    asset_type=group["type"],
                    canonical_name=extra_name,
                    aliases=[],
                    description=None,
                    appearance=contrib.get("appearance") or "",
                    lifecycle_status="active",
                    entity_status="merged",
                    is_incremental=incremental,
                    merged_into_id=survivor.id,
                    source_chapters=[contrib["chapter"]],
                    updated_at=now,
                )
                db.add(absorbed)
                db.flush()
                exact_merges += 1
            elif absorbed.entity_status != "merged":
                continue
            survivor.aliases = _merge_aliases(
                survivor.aliases or [], [extra_name], survivor.canonical_name
            )
            survivor.updated_at = now
            db.flush()
            candidate = (
                db.query(SeriesEntityMergeCandidate)
                .filter(
                    SeriesEntityMergeCandidate.series_id == series.id,
                    SeriesEntityMergeCandidate.entity_a_id == survivor.id,
                    SeriesEntityMergeCandidate.entity_b_id == absorbed.id,
                    SeriesEntityMergeCandidate.kind == "exact",
                )
                .first()
            )
            if candidate is None:
                _upsert_merge_candidate(
                    db,
                    series_id=series.id,
                    a_id=survivor.id,
                    b_id=absorbed.id,
                    kind="exact",
                    reason=f"标准名/别名完全相等（{key}）",
                    snapshot={
                        "a_before": snapshot_a or _snapshot_entity(survivor),
                        "b_before": None,
                    },
                    status="merged",
                )
            elif candidate.status != "merged":
                candidate.status = "merged"
                candidate.snapshot = {
                    "a_before": candidate.snapshot.get("a_before")
                    if isinstance(candidate.snapshot, dict)
                    and candidate.snapshot.get("a_before")
                    else _snapshot_entity(survivor),
                    "b_before": _snapshot_entity(absorbed) if absorbed else None,
                }
                candidate.updated_at = now

    db.flush()

    # ---- 候选对（同类型、名字相近；交 LLM 判别，same/unsure 进待确认，不自动合并）----
    active_text_rows = [
        r
        for r in db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series.id,
            SeriesAsset.asset_id.is_(None),
            SeriesAsset.lifecycle_status == "active",
        )
        .order_by(SeriesAsset.created_at.asc(), SeriesAsset.id.asc())
        .all()
        if r.entity_status in ("draft", "confirmed")
        and not r.merged_into_id
    ]
    pending = 0
    judge_fn = judge or judge_entity_pair
    for i in range(len(active_text_rows)):
        for j in range(i + 1, len(active_text_rows)):
            a, b = active_text_rows[i], active_text_rows[j]
            if a.asset_type != b.asset_type:
                continue
            if _entity_keys(a.canonical_name, a.aliases) & _entity_keys(b.canonical_name, b.aliases):
                continue
            reason_code = pair_similarity_reason(a, b)
            if not reason_code:
                continue
            a_id, b_id = sorted((a.id, b.id))
            entity_a, entity_b = (a, b) if a_id == a.id else (b, a)
            existing = (
                db.query(SeriesEntityMergeCandidate)
                .filter(
                    SeriesEntityMergeCandidate.series_id == series.id,
                    SeriesEntityMergeCandidate.entity_a_id == a_id,
                    SeriesEntityMergeCandidate.entity_b_id == b_id,
                    SeriesEntityMergeCandidate.kind == "candidate",
                )
                .first()
            )
            if existing is not None and existing.status in ("rejected", "merged"):
                continue
            verdict, reason_text = judge_fn(series, entity_a, entity_b, reason_code, client=client)
            if verdict not in ("same", "unsure"):
                continue
            _upsert_merge_candidate(
                db,
                series_id=series.id,
                a_id=a_id,
                b_id=b_id,
                kind="candidate",
                verdict=verdict,
                reason=f"{reason_code}: {reason_text}" if reason_text else reason_code,
                status="pending",
            )
            pending += 1

    # ---- 造型变体（costumes）挂到匹配的角色实体 ----
    for ep in episodes:
        for costume in (ep.entity_extraction or {}).get("costumes") or []:
            if not isinstance(costume, dict):
                continue
            char_key = entity_match_key(costume.get("character"))
            name = str(costume.get("name") or "").strip()
            if not char_key or not name:
                continue
            char_row = next(
                (
                    r
                    for r in active_text_rows
                    if r.asset_type == "character"
                    and char_key in _entity_keys(r.canonical_name, r.aliases)
                ),
                None,
            )
            if char_row is None:
                continue
            variant = (
                db.query(SeriesAssetVariant)
                .filter(
                    SeriesAssetVariant.series_asset_id == char_row.id,
                    SeriesAssetVariant.variant_type == "outfit",
                    SeriesAssetVariant.name == name[:120],
                )
                .first()
            )
            if variant is None:
                variant = SeriesAssetVariant(
                    id=ids.series_asset_variant_id(),
                    series_asset_id=char_row.id,
                    variant_type="outfit",
                    name=name[:120],
                    description=str(costume.get("description") or "")[:1000] or None,
                    source_episode_id=ep.id,
                    is_default=False,
                    lifecycle_status="active",
                    created_at=now,
                    updated_at=now,
                )
                db.add(variant)
    db.flush()
    if commit:
        db.commit()
    return {
        "series_id": series.id,
        "entities_created": created,
        "entities_updated": updated,
        "exact_merges": exact_merges,
        "pending_merges": pending,
    }


# ---------------------------------------------------------------- 查询与决策


def _variant_payload(v: SeriesAssetVariant) -> dict[str, Any]:
    return {
        "id": v.id,
        "variant_type": v.variant_type,
        "name": v.name,
        "description": v.description,
        "is_default": bool(v.is_default),
        "lifecycle_status": v.lifecycle_status,
    }


def update_text_entity(
    db: Session,
    series: Series,
    entity_id: str,
    *,
    canonical_name: str | None = None,
    aliases: list[str] | None = None,
    appearance: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """编辑文字实体；标准名或外形描述变化才触发下游过期传播（Q8）。"""
    row = db.get(SeriesAsset, entity_id)
    if row is None or row.series_id != series.id:
        raise errors.series_asset_not_found()
    if row.asset_id is not None and row.entity_status not in ("draft", "confirmed"):
        raise errors.series_asset_status_conflict("该实体已归档或已合并，不能编辑")
    changed_name = False
    changed_appearance = False
    if canonical_name is not None:
        new_name = canonical_name.strip()[:200]
        if not new_name:
            raise errors.invalid_request("标准名不能为空")
        if new_name != row.canonical_name:
            duplicate = (
                db.query(SeriesAsset)
                .filter(
                    SeriesAsset.series_id == series.id,
                    SeriesAsset.asset_type == row.asset_type,
                    SeriesAsset.asset_id.is_(None),
                    SeriesAsset.canonical_name == new_name,
                    SeriesAsset.id != row.id,
                )
                .first()
            )
            if duplicate is not None:
                raise errors.series_asset_name_conflict(f"实体表中已存在「{new_name}」")
            row.canonical_name = new_name
            changed_name = True
    if aliases is not None:
        row.aliases = [str(a).strip()[:120] for a in aliases if str(a).strip()][:20]
    if appearance is not None and appearance != row.appearance:
        row.appearance = appearance.strip()[:2000]
        changed_appearance = True
    if description is not None:
        row.description = description
    row.updated_at = _now()
    db.flush()
    stale_result = None
    if changed_name or changed_appearance:
        from app.services.series import stale_service

        stale_result = stale_service.mark_downstream_stale(
            db,
            series.id,
            "实体标准名或外形描述已修改",
            entity_id=row.id,
            commit=False,
        )
    db.commit()
    db.refresh(row)
    return {
        "entity": entity_payload(db, row),
        "stale_affected": (stale_result or {}).get("affected", []),
        "stale_analyzed": (stale_result or {}).get("analyzed", []),
    }


def entity_payload(db: Session, row: SeriesAsset) -> dict[str, Any]:
    variants = (
        db.query(SeriesAssetVariant)
        .filter(
            SeriesAssetVariant.series_asset_id == row.id,
            SeriesAssetVariant.lifecycle_status == "active",
        )
        .order_by(SeriesAssetVariant.created_at.asc())
        .all()
    )
    return {
        "id": row.id,
        "series_id": row.series_id,
        "asset_type": row.asset_type,
        "canonical_name": row.canonical_name,
        "aliases": list(row.aliases or []),
        "appearance": row.appearance,
        "description": row.description,
        "entity_status": row.entity_status,
        "lifecycle_status": row.lifecycle_status,
        "source_chapters": list(row.source_chapters or []),
        "approved_asset_version": row.approved_asset_version,
        "merged_into_id": row.merged_into_id,
        "asset_id": row.asset_id,
        "canonical_asset_id": row.canonical_asset_id,
        "canonical_asset_version": row.canonical_asset_version,
        "variants": [_variant_payload(v) for v in variants],
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def list_series_entities(
    db: Session,
    series_id: str,
    *,
    entity_type: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    query = db.query(SeriesAsset).filter(
        SeriesAsset.series_id == series_id,
    )
    if entity_type:
        query = query.filter(SeriesAsset.asset_type == entity_type)
    if status:
        query = query.filter(SeriesAsset.entity_status == status)
    else:
        # 默认实体表不展示已归档与已被合并吸收的行（合并记录单独列出）
        query = query.filter(SeriesAsset.entity_status.notin_(("archived", "merged")))
    rows = query.order_by(
        SeriesAsset.asset_type.asc(), SeriesAsset.canonical_name.asc()
    ).all()
    items = [entity_payload(db, r) for r in rows]
    # 出图真实状态：排队中 / 出图中，供实体卡片展示
    try:
        from app.services.series import entity_asset_service as _eas

        render_map = _eas.inflight_render_targets(db, series_id)
        for item in items:
            item["render_status"] = render_map.get(f"asset:{item['id']}")
    except Exception:  # noqa: BLE001 - 出图状态缺失不影响实体表读取
        pass

    candidates = (
        db.query(SeriesEntityMergeCandidate)
        .filter(
            SeriesEntityMergeCandidate.series_id == series_id,
            SeriesEntityMergeCandidate.kind == "candidate",
            SeriesEntityMergeCandidate.status == "pending",
        )
        .order_by(SeriesEntityMergeCandidate.created_at.asc())
        .all()
    )
    # 各集引用快照版本（有新版本提示）
    try:
        from app.models import Series as _Series

        _series = db.get(_Series, series_id)
        if _series is not None:
            from app.services.series import entity_asset_service

            snapshot_map = entity_asset_service.episode_snapshot_status_map(db, _series, rows)
            for item in items:
                item["episode_refs"] = snapshot_map.get(item["id"], [])
    except Exception:  # noqa: BLE001 - 快照提示失败不影响实体表读取
        pass

    pending_merges = []
    for c in candidates:
        a = db.get(SeriesAsset, c.entity_a_id)
        b = db.get(SeriesAsset, c.entity_b_id)
        if a is None or b is None:
            continue
        pending_merges.append(
            {
                "id": c.id,
                "kind": c.kind,
                "status": c.status,
                "verdict": c.verdict,
                "reason": c.reason,
                "entity_a": entity_payload(db, a),
                "entity_b": entity_payload(db, b),
            }
        )
    exact_merges = (
        db.query(SeriesEntityMergeCandidate)
        .filter(
            SeriesEntityMergeCandidate.series_id == series_id,
            SeriesEntityMergeCandidate.kind == "exact",
            SeriesEntityMergeCandidate.status == "merged",
        )
        .all()
    )
    return {
        "series_id": series_id,
        "items": items,
        "pending_merges": pending_merges,
        "exact_merges": [
            {
                "id": m.id,
                "entity_a_id": m.entity_a_id,
                "entity_b_id": m.entity_b_id,
                "reason": m.reason,
                "status": m.status,
            }
            for m in exact_merges
        ],
        "total": len(items),
    }


def _merge_two_entities(
    db: Session, series: Series, a: SeriesAsset, b: SeriesAsset
) -> tuple[SeriesEntityMergeCandidate, dict[str, Any]]:
    """把 b 合并进 a（保留 a 的身份行，b 标记 merged 并重定向）。"""
    if a.id == b.id:
        raise errors.invalid_request("不能把实体合并到自己")
    if a.series_id != series.id or b.series_id != series.id:
        raise errors.series_asset_not_found()
    if a.asset_type != b.asset_type:
        raise errors.invalid_request("只能合并同类型实体")
    # 合并保留基线身份（非增量优先），避免增量实体吸收基线
    if a.is_incremental != b.is_incremental:
        left = b if a.is_incremental else a
        right = a if a.is_incremental else b
    else:
        left, right = (a, b) if a.id <= b.id else (b, a)
    candidate = (
        db.query(SeriesEntityMergeCandidate)
        .filter(
            SeriesEntityMergeCandidate.series_id == series.id,
            SeriesEntityMergeCandidate.entity_a_id == left.id,
            SeriesEntityMergeCandidate.entity_b_id == right.id,
            SeriesEntityMergeCandidate.kind == "candidate",
        )
        .first()
    )
    snapshot = {
        "a_before": _snapshot_entity(left),
        "b_before": _snapshot_entity(right),
    }
    left.aliases = _merge_aliases(
        left.aliases or [], [right.canonical_name] + list(right.aliases or []), left.canonical_name
    )
    if (not left.appearance or len(right.appearance or "") > len(left.appearance or "")):
        left.appearance = right.appearance or left.appearance
    left.source_chapters = sorted(set(left.source_chapters or []) | set(right.source_chapters or []))
    left.entity_status = "confirmed" if left.entity_status == "confirmed" else "draft"
    left.updated_at = _now()
    right.entity_status = "merged"
    right.merged_into_id = left.id
    right.updated_at = _now()
    if candidate is None:
        candidate = _upsert_merge_candidate(
            db,
            series_id=series.id,
            a_id=left.id,
            b_id=right.id,
            kind="candidate",
            verdict="same",
            reason="用户确认合并",
            status="merged",
            snapshot=snapshot,
        )
    else:
        candidate.status = "merged"
        candidate.snapshot = snapshot
        candidate.updated_at = _now()
    db.flush()
    return candidate, {"merged_into": left.id, "absorbed": right.id, "merge_id": candidate.id}


def decide_merges(
    db: Session,
    series: Series,
    decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    """处理用户的合并决策：merge/same 合并；different 拒绝；其他保持待确认。"""
    results: list[dict[str, Any]] = []
    for item in decisions or []:
        pair = item.get("pair")
        if isinstance(pair, dict):
            ids_pair = [pair.get("a") or pair.get("a_id"), pair.get("b") or pair.get("b_id")]
        else:
            ids_pair = list(pair or [])
        if len(ids_pair) != 2 or not all(ids_pair):
            raise errors.invalid_request("pair 必须包含两个实体 id")
        decision = str(item.get("decision") or "").strip().lower()
        a = db.get(SeriesAsset, ids_pair[0])
        b = db.get(SeriesAsset, ids_pair[1])
        if a is None or b is None or a.series_id != series.id or b.series_id != series.id:
            raise errors.series_asset_not_found()
        if decision in ("merge", "same", "合并"):
            _, info = _merge_two_entities(db, series, a, b)
            results.append({"pair": ids_pair, "decision": decision, **info})
            continue
        candidate = (
            db.query(SeriesEntityMergeCandidate)
            .filter(
                SeriesEntityMergeCandidate.series_id == series.id,
                SeriesEntityMergeCandidate.kind == "candidate",
                SeriesEntityMergeCandidate.entity_a_id.in_(ids_pair),
                SeriesEntityMergeCandidate.entity_b_id.in_(ids_pair),
            )
            .first()
        )
        if decision in ("different", "not_same", "不是同一个", "reject"):
            if candidate is not None:
                candidate.status = "rejected"
                candidate.updated_at = _now()
            results.append({"pair": ids_pair, "decision": decision})
        else:
            if candidate is not None:
                candidate.verdict = "unsure"
                candidate.status = "pending"
                candidate.updated_at = _now()
            results.append({"pair": ids_pair, "decision": decision, "status": "pending"})
    db.commit()
    payload = list_series_entities(db, series.id)
    payload["results"] = results
    return payload


def undo_merge(db: Session, series: Series, merge_id: str) -> dict[str, Any]:
    """撤销一次合并（精确合并或用户确认合并），按快照恢复两侧实体。"""
    row = db.get(SeriesEntityMergeCandidate, merge_id)
    if row is None or row.series_id != series.id:
        raise errors.series_asset_not_found()
    snapshot = row.snapshot if isinstance(row.snapshot, dict) else {}
    a = db.get(SeriesAsset, row.entity_a_id)
    b = db.get(SeriesAsset, row.entity_b_id)
    a_before = snapshot.get("a_before")
    b_before = snapshot.get("b_before")
    if a is not None and a_before:
        _restore_entity(a, a_before)
    if b is not None and b_before:
        _restore_entity(b, b_before)
    else:
        # 精确合并时新建的被吸收行：撤销即删除（先删引用它的合并记录，避免外键约束）
        db.delete(row)
        db.flush()
        if b is not None:
            db.delete(b)
        db.commit()
        payload = list_series_entities(db, series.id)
        payload["undone"] = merge_id
        return payload
    row.status = "pending" if row.kind == "candidate" else "undone"
    row.snapshot = None
    row.updated_at = _now()
    db.commit()
    payload = list_series_entities(db, series.id)
    payload["undone"] = merge_id
    return payload


def generate_book_summary(
    db: Session, series: Series, *, client: Any = None
) -> str:
    """全书梗概：各章摘要批量压缩后做总摘要（map-reduce），有长度上限。"""
    episodes = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id)
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    pairs = [(ep.episode_number, (ep.chapter_summary or "").strip()) for ep in episodes]
    pairs = [(n, s) for n, s in pairs if s]
    if not pairs:
        return ""
    from app.integrations.llm import LLMClient, LLMError
    from app.services.prompt_store import get_prompt

    system = get_prompt("series_book_summary_system")

    def _summarize(text: str) -> str:
        llm = client or LLMClient()
        return llm.chat(system, text, json_mode=False).strip()

    # map：按字符预算分批压缩，避免一次塞入过多摘要
    batches: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for number, summary in pairs:
        line = f"第{number}章：{summary}"
        if buf and buf_len + len(line) > BOOK_SUMMARY_BATCH_CHARS:
            batches.append("\n".join(buf))
            buf, buf_len = [], 0
        buf.append(line)
        buf_len += len(line)
    if buf:
        batches.append("\n".join(buf))

    try:
        mapped = [_summarize(batch) for batch in batches] if len(batches) > 1 else batches
        final_input = "\n".join(mapped)
        summary = _summarize(final_input)
    except (LLMError, Exception):  # noqa: BLE001 - LLM 不可用时保留确定性拼接兜底
        summary = "\n".join(f"第{n}章：{s}" for n, s in pairs)
    summary = summary[:BOOK_SUMMARY_MAX_CHARS]
    series.book_summary = summary
    series.updated_at = _now()
    db.flush()
    return summary


def auto_resolve_and_confirm_entities(
    db: Session,
    series: Series,
    *,
    client: Any = None,
    force_summary: bool = False,
) -> dict[str, Any]:
    """自动处理待确认合并候选并确认整表：same 自动合并，其余（unsure）自动驳回。"""
    candidates = (
        db.query(SeriesEntityMergeCandidate)
        .filter(
            SeriesEntityMergeCandidate.series_id == series.id,
            SeriesEntityMergeCandidate.kind == "candidate",
            SeriesEntityMergeCandidate.status == "pending",
        )
        .order_by(SeriesEntityMergeCandidate.created_at.asc())
        .all()
    )
    now = _now()
    merged = rejected = 0
    for candidate in candidates:
        a = db.get(SeriesAsset, candidate.entity_a_id)
        b = db.get(SeriesAsset, candidate.entity_b_id)
        verdict = str(candidate.verdict or "").strip().lower()
        can_merge = (
            a is not None
            and b is not None
            and verdict == "same"
            and a.entity_status not in ("merged", "archived")
            and b.entity_status not in ("merged", "archived")
        )
        if can_merge:
            _merge_two_entities(db, series, a, b)
            merged += 1
        else:
            candidate.status = "rejected"
            candidate.updated_at = now
            rejected += 1
    db.flush()
    payload = confirm_series_entities(
        db, series, client=client, force_summary=force_summary
    )
    payload["auto_merged"] = merged
    payload["auto_rejected"] = rejected
    return payload


def enqueue_entity_extraction(
    db: Session,
    series: Series,
    episodes: list[SeriesEpisode],
    *,
    commit: bool = True,
) -> dict[str, Any]:
    """为未提取章节创建逐章实体提取 job（含在途去重）；无可提取章节返回 job_id=None。"""
    from app.models import Job

    episodes = [ep for ep in episodes if (ep.chapter_text or "").strip()]
    if not episodes:
        return {"job_id": None, "status": "skipped", "episode_count": 0, "skipped": 0}
    pending = [
        ep for ep in episodes if not episode_extraction_is_current(ep)
    ]
    skipped = len(episodes) - len(pending)
    if not pending:
        return {
            "job_id": None,
            "status": "skipped",
            "episode_count": 0,
            "skipped": skipped,
        }
    pending_ids = {e.id for e in pending}
    active_jobs = (
        db.query(Job)
        .filter(
            Job.job_type == "series_extract_entities",
            Job.status.in_(("queued", "running")),
        )
        .order_by(Job.created_at.desc())
        .limit(50)
        .all()
    )
    for active in active_jobs:
        params = active.params or {}
        if params.get("series_id") != series.id:
            continue
        if set(params.get("episode_ids") or []) & pending_ids:
            return {
                "job_id": active.id,
                "status": active.status,
                "episode_count": len(pending),
                "skipped": skipped,
            }
    from app.services.series import continue_service

    project = continue_service.ensure_project(db, series, pending[0])
    now = _now()
    job = Job(
        id=ids.job_id(),
        project_id=project.id,
        job_type="series_extract_entities",
        status="queued",
        params={"series_id": series.id, "episode_ids": [e.id for e in pending]},
        input_snapshot={"cancel_requested": False},
        result={
            "series_id": series.id,
            "items": [
                {
                    "episode_id": e.id,
                    "episode_number": e.episode_number,
                    "title": e.chapter_title or e.title,
                    "status": "pending",
                }
                for e in pending
            ],
            "failed": [],
        },
        created_at=now,
    )
    db.add(job)
    if commit:
        db.commit()
    else:
        db.flush()
    return {
        "job_id": job.id,
        "status": job.status,
        "episode_count": len(pending),
        "skipped": skipped,
    }


def confirm_series_entities(
    db: Session,
    series: Series,
    *,
    client: Any = None,
    force_summary: bool = False,
) -> dict[str, Any]:
    """确认整表：文字实体 draft → confirmed，并生成全书梗概。"""
    rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series.id,
            SeriesAsset.asset_id.is_(None),
            SeriesAsset.entity_status == "draft",
        )
        .all()
    )
    now = _now()
    for row in rows:
        row.entity_status = "confirmed"
        row.updated_at = now
    db.flush()
    # 幂等：没有待确认实体且已有全书梗概时，不再重复调用 LLM 生成梗概
    if not rows and series.book_summary and not force_summary:
        db.commit()
        payload = list_series_entities(db, series.id)
        payload["confirmed"] = 0
        payload["book_summary"] = series.book_summary
        return payload
    summary = generate_book_summary(db, series, client=client)
    db.commit()
    payload = list_series_entities(db, series.id)
    payload["confirmed"] = len(rows)
    payload["book_summary"] = summary
    return payload
