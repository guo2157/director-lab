"""更新流程使用的本地路径约定。

程序文件在用户放置 DirectorLab.exe 的位置；更新缓存/状态/备份都在用户数据目录
``%APPDATA%/DirectorLab/data/update`` 下；更新器放在
``%LOCALAPPDATA%/DirectorLab/Updater/<version>``。
"""
from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
from pathlib import Path

from app.core.config import get_settings


def update_root() -> Path:
    return Path(get_settings().data_dir) / "update"


def update_dir() -> Path:
    return update_root()


def downloads_dir(version: str | None = None) -> Path:
    base = update_root() / "downloads"
    return base / version if version else base


def staging_dir() -> Path:
    return update_root() / "staging"


def backups_dir() -> Path:
    return update_root() / "backups"


def state_file() -> Path:
    return update_root() / "update-state.json"


def history_file() -> Path:
    return update_root() / "history.json"


def startup_status_file() -> Path:
    return update_root() / "startup-status.json"


def database_path() -> Path | None:
    """从配置的 database_url 解析 SQLite 文件路径；非 SQLite 返回 None。"""
    url = get_settings().database_url or ""
    if not url.startswith("sqlite:"):
        return None
    try:
        from sqlalchemy.engine import make_url

        db = make_url(url).database
    except Exception:  # noqa: BLE001
        db = url.split("///", 1)[1] if "///" in url else ""
    if not db or db == ":memory:":
        return None
    return Path(db)


def current_app_exe() -> Path | None:
    """当前运行的程序路径；开发态（非打包、无覆盖环境变量）返回 None。"""
    override = os.environ.get("DLAB_UPDATE_APP_PATH")
    if override:
        return Path(override).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return None


def is_desktop_build() -> bool:
    return current_app_exe() is not None


def platform_tag() -> str:
    machine = (platform.machine() or "").lower()
    if sys.platform == "win32" and machine in ("amd64", "x86_64", ""):
        return "windows-x64"
    if sys.platform == "win32":
        return f"windows-{machine or 'unknown'}"
    return sys.platform


def local_appdata_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base)
    return Path.home() / "AppData" / "Local"


def updater_install_dir(version: str) -> Path:
    return local_appdata_dir() / "DirectorLab" / "Updater" / version


def read_json(path: Path, default=None):
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return default


def atomic_write_json(path: Path, data, *, indent: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=indent)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
