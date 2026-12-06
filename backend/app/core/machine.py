"""机器级持久标识（数据分区用，不做鉴权）。

同一后端实例下所有浏览器共享同一份音乐 / MV 历史：标识由后端生成并持久化，
不放浏览器 localStorage、不写 .env。API 与 worker 可能并发启动，因此用
`O_CREAT | O_EXCL` 原子创建，竞争失败的一方读取已写入的 ID，保证只有一个值。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from app.core.config import get_settings
from app.models import ids

_cache: str | None = None


def machine_id_path() -> Path:
    return get_settings().data_dir / "machine_id.json"


def _read(path: Path) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = str((data or {}).get("machine_id") or "").strip()
    return value or None


def get_machine_id() -> str:
    """读取当前机器 ID；不存在时原子创建。进程内缓存，文件缺失时自动重建。"""
    global _cache
    if _cache:
        return _cache

    path = machine_id_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        # 另一进程刚创建、可能尚未写完：短暂重试读取，避免把空文件当成有效 ID
        for _ in range(40):
            value = _read(path)
            if value:
                _cache = value
                return value
            time.sleep(0.05)
        raise RuntimeError(f"machine_id 文件不可读: {path}")

    value = ids.machine_id()
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"machine_id": value}, f)
    _cache = value
    return value


def reset_cache() -> None:
    """测试或切换数据目录时清空进程内缓存。"""
    global _cache
    _cache = None
