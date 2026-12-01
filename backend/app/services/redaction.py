"""F0 全链路追踪：执行日志脱敏模块。

脱敏策略：
- 不修改数据库原始记录（只读脱敏），返回可安全返回给前端的副本
- 对 input/output JSON 中的特定 key（api_key/token/password/secret）做掩码
- 不脱敏追踪字段（trigger/job_id/confirmation_id/message_id/llm_*）
"""
from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

# 需要脱敏的 key 后缀/模式（不区分大小写）
REDACT_KEYS = frozenset({
    "api_key", "api_secret", "api_token", "access_token", "refresh_token",
    "bearer_token", "jwt", "password", "secret", "private_key",
    "credential", "auth", "authorization", "cookie",
    "comfyui_key", "openai_key", "anthropic_key",
})


def _is_sensitive_key(key: str) -> bool:
    """判断 key 是否敏感。"""
    lower = key.lower().replace("-", "_").replace(" ", "_")
    # 完整匹配
    if lower in REDACT_KEYS:
        return True
    # 后缀匹配：xxx_api_key, xxx_token 等
    for rk in REDACT_KEYS:
        if lower.endswith(f"_{rk}") or lower.endswith(rk):
            return True
    return False


def _redact_value(value: Any) -> Any:
    """递归脱敏单个值。"""
    if isinstance(value, dict):
        return _redact_dict(value)
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    return value


def _redact_dict(d: dict[str, Any]) -> dict[str, Any]:
    """脱敏 dict：敏感 key 的值替换为 ***。"""
    result = {}
    for k, v in d.items():
        if _is_sensitive_key(k):
            result[k] = "***"
        elif isinstance(v, dict):
            result[k] = _redact_dict(v)
        elif isinstance(v, list):
            result[k] = [_redact_value(item) for item in v]
        else:
            result[k] = v
    return result


def redact_log(log: dict[str, Any]) -> dict[str, Any]:
    """返回脱敏后的执行日志副本（不修改原始 dict）。

    Args:
        log: 包含 input/output 等字段的日志 dict（通常是一行 agent_execution_log 的序列化结果）

    Returns:
        脱敏后的副本
    """
    clean = deepcopy(log)
    for field in ("input", "output"):
        if field in clean and isinstance(clean[field], dict):
            clean[field] = _redact_dict(clean[field])
    return clean


def redact_logs(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """批量脱敏。"""
    return [redact_log(log) for log in logs]
