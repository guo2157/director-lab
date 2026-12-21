"""新版本启动握手状态文件。

新版启动后，在 Uvicorn 真正进入 started 状态时原子写入：
    {run_id, pid, version, port, status: "started", started_at}
更新器轮询该文件并访问本机 /api/health，确认新版本健康后才判定成功。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from app.core.version import get_app_version
from app.services.update import paths


def write_startup_status(
    *,
    run_id: str,
    port: int,
    version: str | None = None,
    pid: int | None = None,
    status_file: Path | None = None,
    status: str = "started",
    error: str | None = None,
) -> dict:
    target = Path(status_file) if status_file else paths.startup_status_file()
    payload = {
        "run_id": run_id,
        "pid": int(pid if pid is not None else os.getpid()),
        "version": version or get_app_version(),
        "port": int(port),
        "status": status,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if error:
        payload["error"] = error
    paths.atomic_write_json(target, payload)
    return payload


def read_startup_status(status_file: Path | None = None) -> dict | None:
    target = Path(status_file) if status_file else paths.startup_status_file()
    data = paths.read_json(target)
    return data if isinstance(data, dict) else None
