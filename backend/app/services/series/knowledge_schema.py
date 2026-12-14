"""系列知识提案的结构契约与校验（世界观 / 主要人物档案）。

本模块只负责**结构与证据校验**，不调用 LLM、不写数据库：
- 白名单字段路径：不允许模型自造 field_path 污染正式档案
- certainty / confidence_level / change_type 枚举约束
- 证据必须能在原文中定位：定位不到就把 certainty 降级为 inferred，
  绝不把无法核对的引用当成「剧本明确」

为什么必须在落库前校验：正式 Bible 是用户确认后的档案，任何一条伪造引用
都会让「剧本明确 / AI 推断 / 尚未知晓」三态失去意义。
"""
from typing import Any

SCHEMA_VERSION = "series_knowledge_v1"

CHANGE_TYPES: tuple[str, ...] = ("add", "update", "conflict")
CERTAINTY_LEVELS: tuple[str, ...] = ("explicit", "inferred", "unknown")
CONFIDENCE_LEVELS: tuple[str, ...] = ("high", "medium", "low")

# 世界观维度白名单：与计划 §6.3.1 的六个维度一一对应
WORLDBUILDING_DIMENSIONS: tuple[str, ...] = (
    "era",           # 故事时代
    "geography",     # 地理环境
    "world_rules",   # 世界规则
    "social_system", # 社会体系
    "power_system",  # 力量体系
    "tone",          # 故事基调
)

# 允许的 field_path 前缀：worldbuilding.<dimension>[.<sub>]
_WORLDBUILDING_PREFIX = "worldbuilding."

CHARACTER_ROLES: tuple[str, ...] = (
    "protagonist",
    "supporting",
    "antagonist",
    "organization_member",
    "minor",
    "unnamed",
)

# 人物档案字段白名单（字段名 → 是否列表）
CHARACTER_FIELDS: dict[str, bool] = {
    "canonical_name": False,
    "aliases": True,
    "identity": False,
    "role_candidate": False,
    "appearance_baseline": False,
    "costume_variants": True,
    "personality": True,
    "goals_and_motivation": True,
    "relationships": True,
    "affiliations": True,
    "abilities_and_limits": True,
}

MAX_PROPOSALS = 120
MAX_QUOTE_CHARS = 400
MAX_VALUE_CHARS = 2000


def _norm_ws(text: str) -> str:
    return "".join((text or "").split())


def quote_is_locatable(quote: str, source_text: str) -> bool:
    """证据片段必须能在原文中定位（忽略空白差异）。"""
    q = _norm_ws(quote)
    if not q:
        return False
    return q in _norm_ws(source_text)


def _clean_evidence(
    raw: Any, *, source_text: str, episode_id: str, series_script_version_id: str
) -> tuple[list[dict], bool]:
    """返回 (清洗后的证据列表, 是否全部可定位)。"""
    out: list[dict] = []
    all_located = True
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        quote = str(item.get("quote") or "").strip()[:MAX_QUOTE_CHARS]
        if not quote:
            continue
        located = quote_is_locatable(quote, source_text)
        if not located:
            all_located = False
        out.append(
            {
                "episode_id": str(item.get("episode_id") or episode_id),
                "series_script_version_id": str(
                    item.get("series_script_version_id") or series_script_version_id
                ),
                "quote": quote,
                "located": located,
            }
        )
        if len(out) >= 12:
            break
    return out, all_located


def _clean_certainty(raw: Any, *, located: bool) -> str:
    value = str(raw or "").strip()
    if value not in CERTAINTY_LEVELS:
        value = "inferred"
    # 声称「剧本明确」但引用无法定位 → 降级，不允许伪证据
    if value == "explicit" and not located:
        return "inferred"
    return value


def _clean_confidence(raw: Any) -> str:
    value = str(raw or "").strip()
    return value if value in CONFIDENCE_LEVELS else "medium"


def _valid_field_path(path: str) -> bool:
    if not path.startswith(_WORLDBUILDING_PREFIX):
        return False
    rest = path[len(_WORLDBUILDING_PREFIX) :]
    if not rest:
        return False
    head = rest.split(".", 1)[0]
    return head in WORLDBUILDING_DIMENSIONS


def _clean_worldbuilding(
    raw: Any, *, source_text: str, episode_id: str, series_script_version_id: str
) -> list[dict]:
    out: list[dict] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        field_path = str(item.get("field_path") or "").strip()
        if not _valid_field_path(field_path):
            continue
        value = item.get("proposed_value")
        if isinstance(value, (dict, list)):
            value = str(value)[:MAX_VALUE_CHARS]
        value = str(value or "").strip()[:MAX_VALUE_CHARS]
        if not value:
            continue
        change_type = str(item.get("change_type") or "add").strip()
        if change_type not in CHANGE_TYPES:
            change_type = "add"
        evidence, located = _clean_evidence(
            item.get("evidence_refs"),
            source_text=source_text,
            episode_id=episode_id,
            series_script_version_id=series_script_version_id,
        )
        out.append(
            {
                "proposal_id": f"wp_{len(out) + 1}",
                "field_path": field_path,
                "change_type": change_type,
                "proposed_value": value,
                "certainty": _clean_certainty(item.get("certainty"), located=located),
                "confidence_level": _clean_confidence(item.get("confidence_level")),
                "evidence_refs": evidence,
                "claim_source": str(item.get("claim_source") or "")[:200] or None,
            }
        )
        if len(out) >= MAX_PROPOSALS:
            break
    return out


def _clean_str_list(raw: Any, limit: int = 12) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        text = str(item or "").strip()[:300]
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _clean_relationships(raw: Any) -> list[dict]:
    out: list[dict] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        target = str(item.get("target") or item.get("target_name") or "").strip()[:120]
        if not target:
            continue
        out.append(
            {
                "target": target,
                # 只保留可能被解析到的人物引用；未解析时留空由用户确认
                "target_character_id": str(item.get("target_character_id") or "")[:32] or None,
                "relation": str(item.get("relation") or "").strip()[:120] or None,
                "description": str(item.get("description") or "").strip()[:600] or None,
                "certainty": _clean_certainty(item.get("certainty"), located=True),
            }
        )
        if len(out) >= 12:
            break
    return out


def _clean_characters(
    raw: Any, *, source_text: str, episode_id: str, series_script_version_id: str
) -> list[dict]:
    out: list[dict] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("canonical_name") or "").strip()[:120]
        if not name:
            continue
        role = str(item.get("role_candidate") or "minor").strip()
        if role not in CHARACTER_ROLES:
            role = "minor"
        evidence, located = _clean_evidence(
            item.get("evidence_refs"),
            source_text=source_text,
            episode_id=episode_id,
            series_script_version_id=series_script_version_id,
        )
        out.append(
            {
                "proposal_id": f"cp_{len(out) + 1}",
                # 稳定人物 ID：模型可建议复用，但必须由用户确认后才落正式档案
                "character_id": str(item.get("character_id") or "")[:32] or None,
                "match_candidate_id": str(item.get("match_candidate_id") or "")[:32] or None,
                "canonical_name": name,
                "aliases": _clean_str_list(item.get("aliases")),
                "identity": str(item.get("identity") or "").strip()[:600] or None,
                "role_candidate": role,
                "appearance_baseline": str(item.get("appearance_baseline") or "").strip()[:1000]
                or None,
                "costume_variants": _clean_str_list(item.get("costume_variants")),
                "personality": _clean_str_list(item.get("personality")),
                "goals_and_motivation": _clean_str_list(item.get("goals_and_motivation")),
                "relationships": _clean_relationships(item.get("relationships")),
                "affiliations": _clean_str_list(item.get("affiliations")),
                "abilities_and_limits": _clean_str_list(item.get("abilities_and_limits")),
                "certainty": _clean_certainty(item.get("certainty"), located=located),
                "confidence_level": _clean_confidence(item.get("confidence_level")),
                "evidence_refs": evidence,
                "is_new": bool(item.get("is_new", True)),
            }
        )
        if len(out) >= MAX_PROPOSALS:
            break
    return out


def normalize_proposal(
    raw: Any,
    *,
    source_text: str,
    episode_id: str,
    series_script_version_id: str,
    base_bible_version_id: str | None,
) -> dict:
    """把模型输出规范化为可落库的提案结构（未知字段一律丢弃）。"""
    data = raw if isinstance(raw, dict) else {}
    worldbuilding = _clean_worldbuilding(
        data.get("worldbuilding_proposals"),
        source_text=source_text,
        episode_id=episode_id,
        series_script_version_id=series_script_version_id,
    )
    characters = _clean_characters(
        data.get("character_proposals"),
        source_text=source_text,
        episode_id=episode_id,
        series_script_version_id=series_script_version_id,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "base_bible_version_id": base_bible_version_id,
        "summary": str(data.get("summary") or "").strip()[:1000] or None,
        "worldbuilding_proposals": worldbuilding,
        "character_proposals": characters,
        "counts": {
            "worldbuilding": len(worldbuilding),
            "characters": len(characters),
            "total": len(worldbuilding) + len(characters),
        },
    }
