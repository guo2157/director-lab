#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Director-Lab 服务端启动器（AutoDL 应用 / 任意 Linux 服务器）。

与 backend/app/desktop.py 的区别：
- 监听 0.0.0.0:6006：AutoDL 只把 6006 / 6008 反代到公网，应用广场的
  「自定义服务」默认就是 6006，所以工作台必须落在这个端口；
- 数据（SQLite / 作品媒体 / runtime_settings.json）固定落在数据盘
  /root/autodl-tmp，换机器、重置系统盘都不会丢作品；
- 首次运行写入 data/runtime_settings.json，把 ComfyUI 指向本机 8188，
  用户开机即用，不需要先去设置页填地址（LLM 仍由用户在设置页填自己的 Key）。

用法::

    python deploy/autodl/dlab_server.py            # 前台运行，Ctrl-C 退出
    python deploy/autodl/dlab_server.py --print-config

环境变量（都有默认值，AutoDL 上通常什么都不用设）::

    DLAB_APP_ROOT   代码根目录，默认 /root/director-lab
    DLAB_HOME       数据根目录，默认 /root/autodl-tmp/director-lab-data
    DLAB_PORT       监听端口，默认 6006
    DLAB_HOST       监听地址，默认 0.0.0.0
    DLAB_COMFY_URL  预置的 ComfyUI 地址，默认 http://127.0.0.1:8188
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

APP_ROOT = Path(os.environ.get("DLAB_APP_ROOT", "/root/director-lab")).resolve()
BACKEND = APP_ROOT / "backend"
HOME = Path(os.environ.get("DLAB_HOME", "/root/autodl-tmp/director-lab-data")).resolve()
HOST = os.environ.get("DLAB_HOST", "0.0.0.0")
PORT = int(os.environ.get("DLAB_PORT", "6006"))
COMFY_URL = os.environ.get("DLAB_COMFY_URL", "http://127.0.0.1:8188").rstrip("/")


def _seed_runtime_settings() -> bool:
    """首次运行时写入设置页配置，把 ComfyUI 指向本机实例。

    只在该文件不存在时写：用户之后在设置页改过任何一项，都以文件为准，
    重启/重新拉镜像都不会被覆盖。
    """
    path = HOME / "data" / "runtime_settings.json"
    if path.exists():
        return False
    payload = {
        "comfyui_instances_json": json.dumps(
            [{"id": "local", "base_url": COMFY_URL, "weight": 1, "enabled": True}],
            ensure_ascii=False,
        ),
        "comfyui_base_url": COMFY_URL,
        # 视频/图片生成链路动辄十几分钟，单任务超时给到 30 分钟
        "comfyui_job_timeout_seconds": 1800.0,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return True


def prepare() -> None:
    (HOME / "data" / "media").mkdir(parents=True, exist_ok=True)
    (HOME / "logs").mkdir(parents=True, exist_ok=True)

    # ./data 这类相对路径（runtime_settings.json / 默认 SQLite）统一落到数据盘
    os.chdir(HOME)
    os.environ.setdefault("DLAB_DATA_DIR", str(HOME / "data"))
    os.environ.setdefault("DLAB_DATABASE_URL", f"sqlite:///{HOME / 'data' / 'director_lab.db'}")
    os.environ.setdefault("DLAB_MEDIA_DIR", str(HOME / "data" / "media"))
    os.environ.setdefault("PYTHONUNBUFFERED", "1")

    seeded = _seed_runtime_settings()
    print(f"[dlab] 代码: {APP_ROOT}", flush=True)
    print(f"[dlab] 数据: {HOME}", flush=True)
    print(f"[dlab] 监听: http://{HOST}:{PORT}", flush=True)
    print(f"[dlab] ComfyUI: {COMFY_URL}", flush=True)
    if seeded:
        print("[dlab] 已写入首次运行配置 data/runtime_settings.json（ComfyUI 指向本机）", flush=True)


def main() -> int:
    if "--print-config" in sys.argv:
        prepare()
        print(json.dumps({"app_root": str(APP_ROOT), "home": str(HOME), "host": HOST, "port": PORT,
                          "comfyui": COMFY_URL}, ensure_ascii=False, indent=2))
        return 0

    prepare()
    if not (BACKEND / "app" / "main.py").is_file():
        print(f"[dlab] 找不到 {BACKEND}/app/main.py，请检查 DLAB_APP_ROOT", file=sys.stderr)
        return 2

    sys.path.insert(0, str(BACKEND))
    import uvicorn

    from app.main import app

    # 单进程：SQLite(WAL) + 内嵌 worker（DLAB_WORKER_EMBEDDED 默认 true）
    # proxy_headers 让 AutoDL 的反代后面拿到正确的 scheme/host
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level=os.environ.get("DLAB_LOG_LEVEL", "info"),
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips="*",
        timeout_keep_alive=75,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
