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


# ── Phase F F4：记忆正文的敏感信息探测与脱敏 ──
# 记忆是自由文本，没有 dict key 可依据，只能按模式识别疑似密钥/令牌。
_SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("secret_assignment", re.compile(r"(?i)\b(api[_-]?key|api[_-]?secret|secret|token|password|passwd|access[_-]?token|refresh[_-]?token|private[_-]?key)\b\s*[:=]\s*\S{6,}")),
)


def find_sensitive_content(text: str | None) -> list[str]:
    """返回文本中命中的敏感模式名列表（空列表表示未命中）。"""
    if not text:
        return []
    return [name for name, pattern in _SENSITIVE_PATTERNS if pattern.search(text)]


def redact_text(text: str | None, *, max_str: int | None = None) -> str:
    """对自由文本做脱敏（供记忆等文本字段使用；不改原串）。"""
    if not text:
        return ""
    out = text
    for name, pattern in _SENSITIVE_PATTERNS:
        if name == "secret_assignment":
            out = pattern.sub(lambda m: f"{m.group(1)}=***", out)
        else:
            out = pattern.sub("***", out)
    if max_str is not None and len(out) > max_str:
        out = f"{out[:max_str]}…（已截断，原长度 {len(text)}）"
    return out
