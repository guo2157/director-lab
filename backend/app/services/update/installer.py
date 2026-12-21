"""更新安装准备：同卷暂存、更新器落盘、构造并启动独立更新器进程。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from app.services.update.errors import UpdateError
from app.services.update import paths

UPDATER_VERSION = "1.0.0"
_UPDATER_BAT = """@echo off
setlocal
start "" "%~dp0DirectorLabUpdater.exe" %*
endlocal
"""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_copy(path: Path, *, expected_size: int, expected_sha256: str, label: str = "文件") -> None:
    if not path.is_file():
        raise UpdateError("update_file_missing", f"{label}不存在：{path}", 409)
    size = path.stat().st_size
    if size != expected_size:
        raise UpdateError(
            "update_size_mismatch",
            f"{label}大小不符：期望 {expected_size}，实际 {size}",
            409,
            expected_size=expected_size,
            actual_size=size,
        )
    digest = sha256_file(path)
    if digest.lower() != expected_sha256.lower():
        raise UpdateError("update_checksum_mismatch", f"{label} SHA-256 校验失败", 409)


def copy_staged_exe(source: Path, target_exe: Path, run_id: str, *, expected_size: int, expected_sha256: str) -> Path:
    """把下载好的新版 EXE 复制到目标目录同卷暂存文件并复核摘要。"""
    source = Path(source)
    target_exe = Path(target_exe)
    if not source.is_file():
        raise UpdateError("update_file_missing", f"下载的主程序文件不存在：{source.name}", 409)
    staged = target_exe.parent / f".{target_exe.name}.{run_id}.staged"
    try:
        shutil.copyfile(source, staged)
        verify_copy(staged, expected_size=expected_size, expected_sha256=expected_sha256, label="暂存主程序")
    except UpdateError:
        try:
            if staged.exists():
                staged.unlink()
        except OSError:
            pass
        raise
    except OSError as exc:
        try:
            if staged.exists():
                staged.unlink()
        except OSError:
            pass
        raise UpdateError(
            "update_target_not_writable",
            f"无法在程序目录创建暂存文件，请检查写入权限：{target_exe.parent}",
            409,
        ) from exc
    return staged


def install_updater_binary(
    source: Path,
    *,
    version: str,
    expected_size: int,
    expected_sha256: str,
) -> Path:
    source = Path(source)
    if not source.is_file():
        raise UpdateError("update_file_missing", "下载的更新器文件不存在", 409)
    dest_dir = paths.updater_install_dir(version)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "DirectorLabUpdater.exe"
    try:
        if dest.is_file() and dest.stat().st_size == expected_size and sha256_file(dest).lower() == expected_sha256.lower():
            return dest
        tmp = dest.with_name(dest.name + f".{os.getpid()}.tmp")
        shutil.copyfile(source, tmp)
        verify_copy(tmp, expected_size=expected_size, expected_sha256=expected_sha256, label="更新器")
        os.replace(tmp, dest)
        return dest
    except UpdateError:
        raise
    except OSError as exc:
        raise UpdateError("update_updater_install_failed", f"无法写入更新器文件：{exc}", 500) from exc


def build_updater_args(
    *,
    parent_pid: int,
    target_exe: Path,
    staged_exe: Path,
    backup_exe: Path,
    expected_version: str,
    expected_sha256: str,
    expected_size: int,
    run_id: str,
    database_backup: Path | None,
    database_path: Path | None,
    state_file: Path,
    log_file: Path,
    startup_status_file: Path,
    updater_version: str = UPDATER_VERSION,
) -> list[str]:
    args = [
        "--parent-pid", str(parent_pid),
        "--target-exe", str(target_exe),
        "--staged-exe", str(staged_exe),
        "--backup-exe", str(backup_exe),
        "--expected-version", expected_version,
        "--expected-sha256", expected_sha256,
        "--expected-size", str(expected_size),
        "--run-id", run_id,
        "--updater-version", updater_version,
        "--state-file", str(state_file),
        "--log-file", str(log_file),
        "--startup-status-file", str(startup_status_file),
    ]
    if database_backup is not None:
        args += ["--database-backup", str(database_backup)]
    if database_path is not None:
        args += ["--database-path", str(database_path)]
    return args


def launch_updater(args: list[str]) -> int:
    """启动独立更新器（不等待其退出），返回子进程 PID。"""
    updater_exe = Path(args[0]) if args else None
    if updater_exe is None or not updater_exe.is_file():
        raise UpdateError("update_updater_missing", "更新器可执行文件不存在", 500)
    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen(
            args,
            cwd=str(updater_exe.parent),
            creationflags=creationflags,
            close_fds=True,
        )
        return int(proc.pid)
    except OSError as exc:
        raise UpdateError("update_launch_failed", f"启动更新器失败：{exc}", 500) from exc
