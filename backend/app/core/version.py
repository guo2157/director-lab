"""应用版本来源。

唯一事实来源是仓库根目录的 ``VERSION`` 文件（SemVer）。打包后该文件由
PyInstaller 放到 ``_MEIPASS/VERSION``；开发态从仓库根目录读取；两者都不存在时
回退到下面的常量，保证测试/源码直接运行不会崩。
"""
from __future__ import annotations

import sys
from pathlib import Path

APP_VERSION_FALLBACK = "1.0.0"


def _candidates() -> list[Path]:
    candidates: list[Path] = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / "VERSION")
    # backend/app/core/version.py -> repo root
    candidates.append(Path(__file__).resolve().parents[3] / "VERSION")
    candidates.append(Path(__file__).resolve().parents[2] / "VERSION")
    return candidates


def get_app_version() -> str:
    """读取当前应用版本（SemVer 字符串）。"""
    for path in _candidates():
        try:
            if path.is_file():
                value = path.read_text(encoding="utf-8").strip()
                if value:
                    return value
        except OSError:
            continue
    return APP_VERSION_FALLBACK
