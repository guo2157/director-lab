"""Bible v2 结构与门槛判定。

数据形状（series_bible_versions.content）：
{
  "schema": 2,
  "logline": {"value": str|None, "origin": "user"|"ai"|None, "locked": bool},
  ...
  "characters": [{key,name,identity,age,appearance,personality,relations,role,origin,locked}],
  "notes": str|None
}

纪律：
- 只有 origin=user 的字段可以进入 LLM 上下文，AI 建议不等于已确认设定。
- locked=true 的字段与角色在合并 AI 增量时跳过，AI 不能覆盖用户手写内容。
- 门槛：logline、core_conflict 为用户来源且有值；至少 1 个用户来源主角有姓名与身份。
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

SCHEMA_VERSION = 2

# 简单文本字段（统一为 {value, origin, locked}）
TEXT_FIELDS: tuple[str, ...] = (
    "logline",
    "synopsis",
    "core_conflict",
    "arc_direction",
    "world",
    "tone",
)

FIELD_LABELS: dict[str, str] = {
    "logline": "一句话梗概",
    "core_conflict": "核心冲突",
    "protagonist": "主角（姓名 + 身份）",
}

CHARACTER_ROLES: tuple[str, ...] = ("protagonist", "antagonist", "supporting")


def _now_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _text_field(value: Any, origin: Any, locked: Any) -> dict[str, Any]:
    return {
        "value": _now_text(value),
        "origin": origin if origin in ("user", "ai") else None,
        "locked": bool(locked),
    }


def _as_field(raw: Any) -> dict[str, Any]:
    """兼容字符串与对象两种历史写法。"""
    if isinstance(raw, dict):
        return _text_field(raw.get("value"), raw.get("origin"), raw.get("locked"))
    return _text_field(raw, "user" if _now_text(raw) else None, bool(_now_text(raw)))


def empty_bible() -> dict[str, Any]:
    data: dict[str, Any] = {"schema": SCHEMA_VERSION}
    for name in TEXT_FIELDS:
        data[name] = _text_field(None, None, False)
    data["characters"] = []
    data["notes"] = None
    return data


def normalize_characters(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        name = _now_text(item.get("name"))
        identity = _now_text(item.get("identity"))
        role = item.get("role") if item.get("role") in CHARACTER_ROLES else None
        relations = item.get("relations")
        out.append(
            {
                "key": str(item.get("key") or f"c_{index:02d}")[:32],
                "name": name,
                "identity": identity,
                "age": _now_text(item.get("age")),
                "appearance": _now_text(item.get("appearance")),
                "personality": _now_text(item.get("personality")),
                "relations": relations if isinstance(relations, list) else [],
                "role": role,
                "origin": item.get("origin") if item.get("origin") in ("user", "ai") else None,
                "locked": bool(item.get("locked")),
            }
        )
    return out


def normalize_bible(raw: Any) -> dict[str, Any]:
    """把任意历史内容规范成 v2；v1 的 world/tone/main_characters 做兼容迁移。"""
    if not isinstance(raw, dict) or not raw:
        return empty_bible()
    if raw.get("schema") == SCHEMA_VERSION:
        data = empty_bible()
        for name in TEXT_FIELDS:
            data[name] = _as_field(raw.get(name))
        data["characters"] = normalize_characters(raw.get("characters"))
        data["notes"] = _now_text(raw.get("notes"))
        return data
    # v1：world / tone 是纯文本，视为用户已写；main_characters 放进 notes
    data = empty_bible()
    for name in ("world", "tone"):
        data[name] = _as_field(raw.get(name))
    notes_parts = [
        _now_text(raw.get("notes")),
        _now_text(raw.get("main_characters")),
        _now_text(raw.get("synopsis")),
        _now_text(raw.get("core_conflict")),
        _now_text(raw.get("logline")),
    ]
    merged_notes = "\n".join(p for p in notes_parts if p) or None
    data["notes"] = merged_notes
    # v1 未区分字段来源：明确写过的内容都归入用户来源，避免被 AI 覆盖
    return data


def bible_ready(content: Any) -> tuple[bool, list[str]]:
    """门槛判定，返回 (是否满足, 缺失项标签列表)。"""
    data = normalize_bible(content)
    missing: list[str] = []
    if not (data["logline"]["value"] and data["logline"]["origin"] == "user"):
        missing.append(FIELD_LABELS["logline"])
    if not (data["core_conflict"]["value"] and data["core_conflict"]["origin"] == "user"):
        missing.append(FIELD_LABELS["core_conflict"])
    characters = data.get("characters") or []
    protagonist = next((c for c in characters if c.get("role") == "protagonist"), None)
    if protagonist is None and characters:
        protagonist = characters[0]
    if not (
        protagonist
        and protagonist.get("origin") == "user"
        and protagonist.get("name")
        and protagonist.get("identity")
    ):
        missing.append(FIELD_LABELS["protagonist"])
    return (not missing, missing)


def user_confirmed_view(content: Any) -> dict[str, Any]:
    """只保留用户来源字段，供上下文与 Prompt 使用。"""
    data = normalize_bible(content)
    view: dict[str, Any] = {"schema": SCHEMA_VERSION}
    for name in TEXT_FIELDS:
        field = data[name]
        view[name] = field["value"] if field["origin"] == "user" else None
    view["characters"] = [
        {
            "name": c.get("name"),
            "identity": c.get("identity"),
            "age": c.get("age"),
            "appearance": c.get("appearance"),
            "personality": c.get("personality"),
            "relations": c.get("relations") or [],
            "role": c.get("role"),
        }
        for c in data.get("characters") or []
        if c.get("origin") == "user"
    ]
    view["notes"] = data.get("notes")
    return view


def merge_patch(draft: Any, patch: Any) -> dict[str, Any]:
    """把 AI 增量合并进草稿：跳过 locked=true 的字段与角色，不覆盖用户内容。"""
    data = normalize_bible(draft)
    if not isinstance(patch, dict):
        return data
    for name in TEXT_FIELDS:
        if name not in patch:
            continue
        if data[name]["locked"]:
            continue
        incoming = _as_field(patch.get(name))
        if not incoming["value"]:
            continue
        if data[name]["origin"] == "user" and data[name]["value"]:
            continue
        data[name] = {"value": incoming["value"], "origin": "ai", "locked": False}
    incoming_chars = normalize_characters(patch.get("characters"))
    if incoming_chars:
        existing = {str(c.get("name") or "").strip(): c for c in data["characters"]}
        for char in incoming_chars:
            name = (char.get("name") or "").strip()
            if not name:
                continue
            current = existing.get(name)
            if current is not None:
                # 已存在的角色不覆盖任何用户痕迹，只补空缺字段
                if current.get("locked") or current.get("origin") == "user":
                    continue
                for key in ("identity", "age", "appearance", "personality", "role"):
                    if not current.get(key) and char.get(key):
                        current[key] = char[key]
                current["origin"] = "ai"
                continue
            char["key"] = char.get("key") or f"c_{len(data['characters']) + 1:02d}"
            char["origin"] = "ai"
            char["locked"] = False
            data["characters"].append(char)
            existing[name] = char
    return data


def apply_user_edits(current: Any, incoming: Any) -> dict[str, Any]:
    """保存设定卡：用户改动过的字段标记 origin=user / locked=true。

    - 保留已有 locked 字段的值（防止前端未加载完整时误清空）；
    - 新增或改动的角色视为用户内容；
    - 只有字段值确实变化才提升来源，避免自动保存把 AI 建议误标为用户写的。
    """
    before = normalize_bible(current)
    after = normalize_bible(incoming)
    for name in TEXT_FIELDS:
        old, new = before[name], after[name]
        if new["value"] != old["value"]:
            after[name] = {
                "value": new["value"],
                "origin": "user" if new["value"] else None,
                "locked": bool(new["value"]),
            }
        elif old["locked"]:
            after[name] = deepcopy(old)
        elif old["origin"] == "user":
            after[name] = {**new, "origin": "user", "locked": True}
    for char in after["characters"]:
        name = (char.get("name") or "").strip()
        if not name:
            continue
        char["origin"] = "user"
        char["locked"] = True
    after["notes"] = after.get("notes") or before.get("notes")
    return after


def find_character(content: Any, name: str) -> dict[str, Any] | None:
    data = normalize_bible(content)
    for char in data["characters"]:
        if (char.get("name") or "").strip() == name.strip():
            return char
    return None
