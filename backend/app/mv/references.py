"""参考图角色清单（reference manifest）。

取代「按上传顺序猜语义」：每张参考图必须带显式角色，后端按角色而非数组下标取用。

角色语义（方案 §2.2）：
- `composite`：已经包含人物与背景的最终画面（基础口播默认输入）；
- `portrait`：人物身份/外观参考；
- `scene`：空间、背景、环境参考；
- `prop`：产品、道具、器材（可选，首期不进入母版融合）；
- `style`：额外视觉风格参考（可选，预留）。

`composite` 与 `portrait`/`scene` 互斥；数字人口播必须提供 `composite` 或 `portrait`。
旧客户端不带角色时按历史语义推断（1 张 = composite，2 张 = scene + portrait），
并标记 `input_schema_version=legacy`。
"""
from __future__ import annotations

import json

from app.services.errors import biz_error

ROLE_COMPOSITE = "composite"
ROLE_PORTRAIT = "portrait"
ROLE_SCENE = "scene"
ROLE_PROP = "prop"
ROLE_STYLE = "style"

ROLES = (ROLE_COMPOSITE, ROLE_PORTRAIT, ROLE_SCENE, ROLE_PROP, ROLE_STYLE)
# 每个角色允许出现的张数（composite/portrait/scene/style 唯一，prop 最多 2）
ROLE_LIMITS = {ROLE_COMPOSITE: 1, ROLE_PORTRAIT: 1, ROLE_SCENE: 1, ROLE_PROP: 2, ROLE_STYLE: 1}
BASE_ROLES = (ROLE_COMPOSITE, ROLE_PORTRAIT)

SCHEMA_LEGACY = "legacy"
SCHEMA_ROLES = "roles"


def legacy_manifest(paths: list[str]) -> list[dict]:
    """旧请求（无角色字段）的推断规则，与历史实现逐条对齐。"""
    items = [str(p) for p in (paths or [])]
    if not items:
        return []
    if len(items) == 1:
        return [{"role": ROLE_COMPOSITE, "path": items[0]}]
    if len(items) == 2:
        return [
            {"role": ROLE_SCENE, "path": items[0]},
            {"role": ROLE_PORTRAIT, "path": items[1]},
        ]
    raise biz_error(
        code="mv_reference_role_required",
        http=422,
        message="参考图超过 2 张时必须逐张声明角色（portrait / scene / prop）",
    )


def build_manifest(roles: list[str] | None, paths: list[str]) -> list[dict]:
    """按上传顺序把角色与路径配对；roles 为 None 时走旧版推断。"""
    items = [str(p) for p in (paths or [])]
    if roles is None:
        return legacy_manifest(items)
    role_list = [str(r or "").strip().lower() for r in roles]
    if len(role_list) != len(items):
        raise biz_error(
            code="mv_reference_role_count_mismatch",
            http=422,
            message="参考图与角色数量不一致",
        )
    return [{"role": role, "path": path} for role, path in zip(role_list, items)]


def validate_manifest(entries: list[dict], *, task_type: str) -> None:
    """校验角色组合；非法组合直接 422，不依赖前端约束。"""
    if not entries:
        raise biz_error(code="mv_reference_required", http=422, message="请上传参考图")
    counts: dict[str, int] = {}
    for entry in entries:
        role = str(entry.get("role") or "")
        if role not in ROLES:
            raise biz_error(
                code="mv_reference_role_invalid",
                http=422,
                message=f"参考图角色不支持：{role or '空'}",
            )
        if not str(entry.get("path") or "").strip():
            raise biz_error(code="mv_reference_role_invalid", http=422, message="参考图路径缺失")
        counts[role] = counts.get(role, 0) + 1
        if counts[role] > ROLE_LIMITS[role]:
            raise biz_error(
                code="mv_reference_role_duplicate",
                http=422,
                message=f"角色 {role} 最多 {ROLE_LIMITS[role]} 张",
            )
    if ROLE_COMPOSITE in counts and len(entries) > 1:
        raise biz_error(
            code="mv_reference_role_conflict",
            http=422,
            message="composite（完整画面）不能与 portrait / scene 等角色同时使用",
        )
    if not any(role in counts for role in BASE_ROLES):
        raise biz_error(
            code="mv_reference_role_required",
            http=422,
            message="请提供完整画面（composite）或人物参考图（portrait）；只给场景图无法生成口播母版",
        )


def parse_manifest(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [
        {"role": str(item.get("role") or ""), "path": str(item.get("path") or "")}
        for item in data
        if isinstance(item, dict)
    ]


def dump_manifest(entries: list[dict]) -> str:
    return json.dumps(
        [{"role": item["role"], "path": item["path"]} for item in entries], ensure_ascii=False
    )


def manifest_paths(entries: list[dict]) -> dict[str, str]:
    """角色 → 路径（同角色多张时取第一张，用于基础口播取用）。"""
    result: dict[str, str] = {}
    for item in entries:
        role = item.get("role") or ""
        if role and role not in result:
            result[role] = item.get("path") or ""
    return result


def manifest_role_list(entries: list[dict]) -> list[str]:
    return [str(item.get("role") or "") for item in entries]
