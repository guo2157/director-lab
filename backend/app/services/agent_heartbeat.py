"""Worker / agent-resume 心跳文件读写（Phase F F8）。

文件位于 ``<data_dir>/worker_heartbeat``，格式为 JSON：
``{"worker": <unix_ts>, "agent_resume": <unix_ts>}``。
兼容旧版只写一个纯数字时间戳的文件（视为 worker 心跳）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()


def heartbeat_path(data_dir: str | Path | None = None) -> Path:
    if data_dir is None:
        from app.core.config import get_settings

        data_dir = get_settings().data_dir
    return Path(data_dir) / "worker_heartbeat"


def _load(path: Path) -> dict[str, float]:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        try:
            return {"worker": float(text)}
        except ValueError:
            return {}
    if isinstance(data, (int, float)):
        return {"worker": float(data)}
    if isinstance(data, dict):
        result: dict[str, float] = {}
        for key, value in data.items():
            if isinstance(value, (int, float)):
                result[str(key)] = float(value)
        return result
    return {}


def read_heartbeat(data_dir: str | Path | None = None) -> dict[str, float]:
    return _load(heartbeat_path(data_dir))


def read_heartbeat_file(path: str | Path) -> dict[str, float]:
    return _load(Path(path))


def write_heartbeat(
    component: str,
    timestamp: float | None = None,
    *,
    data_dir: str | Path | None = None,
    path: str | Path | None = None,
) -> Path:
    target = Path(path) if path is not None else heartbeat_path(data_dir)
    ts = time.time() if timestamp is None else float(timestamp)
    with _LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = _load(target)
        payload[component] = ts
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
    return target
