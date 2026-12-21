#!/usr/bin/env python3
"""DirectorLabUpdater —— 独立 Windows 更新器（PyInstaller 单文件）。

只依赖标准库：等待旧 DirectorLab.exe 正常退出 → 备份旧 EXE → 同卷安全替换 →
启动新版本并通过一次性 run-id 握手 + 本机 /api/health 确认健康 → 失败时恢复旧
EXE 与 SQLite 备份。更新器自己由主程序提前放到了
%LOCALAPPDATA%\\DirectorLab\\Updater\\<version>，因此不会覆盖正在运行的自己。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

UPDATER_VERSION = "1.0.0"

_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_STAGED_PREFIX = ".DirectorLab.exe."
_STAGED_SUFFIX = ".staged"

UPDATE_DIR_STATES = {"installing"}
ROLLBACK_PHASES = {
    "STOP_NEW_PROCESS", "RESTORE_OLD_EXE", "RESTORE_DATABASE",
    "ROLLBACK_SUCCESS", "ROLLBACK_FAILED",
}


class UpdaterError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def default_update_dir() -> Path:
    base = os.environ.get("APPDATA")
    if base:
        return Path(base) / "DirectorLab" / "data" / "update"
    return Path.home() / "AppData" / "Roaming" / "DirectorLab" / "data" / "update"


def read_json(path: Path):
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return None


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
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


def write_state(state_path: Path, *, state: str | None = None, phase: str | None = None,
                message: str | None = None, **extra) -> None:
    data = read_json(state_path)
    if not isinstance(data, dict):
        data = {}
    if state is not None:
        data["state"] = state
    if phase is not None:
        data["phase"] = phase
    if message is not None:
        data["message"] = message
    data["updated_at"] = _now_iso()
    data["updater_version"] = UPDATER_VERSION
    data.update(extra)
    atomic_write_json(state_path, data)


class UpdaterLogger:
    def __init__(self, path: Path | None = None):
        self.path = path
        self._fh = None
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._fh = open(path, "a", encoding="utf-8", buffering=1)
            except OSError:
                self._fh = None

    def _write(self, level: str, message: str) -> None:
        line = f"[{_now_iso()}] [{level}] {message}"
        if self._fh is not None:
            try:
                self._fh.write(line + "\n")
            except OSError:
                pass
        try:
            print(line, file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass

    def info(self, message: str) -> None:
        self._write("INFO", message)

    def warn(self, message: str) -> None:
        self._write("WARN", message)

    def error(self, message: str) -> None:
        self._write("ERROR", message)

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


# ---------------------------------------------------------------------------
# 平台操作（测试通过注入 FakeOps 覆盖 Windows 进程/替换 API）
# ---------------------------------------------------------------------------
def _win_kernel32():
    """带完整 argtypes/restype 的 kernel32（64 位下 HANDLE 不能按 int 截断）。"""
    import ctypes
    from ctypes import wintypes

    cached = getattr(_win_kernel32, "_k32", None)
    if cached is not None:
        return cached
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k32.ReplaceFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    ]
    k32.ReplaceFileW.restype = wintypes.BOOL
    k32.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    k32.MoveFileExW.restype = wintypes.BOOL
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    _win_kernel32._k32 = k32
    return k32


class SystemOps:
    def platform_supported(self) -> bool:
        return sys.platform == "win32"

    def pid_alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        if sys.platform == "win32":
            import ctypes

            k32 = _win_kernel32()
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = ctypes.get_last_error()
                # 拒绝访问通常意味着进程存在；无此进程返回 ERROR_INVALID_PARAMETER (87)
                return err == 5
            try:
                WAIT_TIMEOUT = 0x102
                result = k32.WaitForSingleObject(handle, 0)
                return result == WAIT_TIMEOUT
            finally:
                k32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def process_image_path(self, pid: int) -> str | None:
        if sys.platform != "win32":
            return None
        import ctypes

        k32 = _win_kernel32()
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = ctypes.c_ulong(len(buf))
            ok = k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
            if not ok:
                return None
            return buf.value
        finally:
            k32.CloseHandle(handle)

    def replace_file(self, staged: Path, target: Path) -> None:
        staged = Path(staged)
        target = Path(target)
        if sys.platform == "win32":
            import ctypes

            k32 = _win_kernel32()
            REPLACEFILE_WRITE_THROUGH = 0x1
            MOVEFILE_REPLACE_EXISTING = 0x1
            MOVEFILE_WRITE_THROUGH = 0x8
            if target.exists():
                ok = k32.ReplaceFileW(
                    str(target), str(staged), None,
                    REPLACEFILE_WRITE_THROUGH, None, None,
                )
                if ok:
                    return
            ok = k32.MoveFileExW(
                str(staged), str(target),
                MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
            )
            if not ok:
                err = ctypes.get_last_error()
                raise OSError(f"替换文件失败（Win32 错误 {err}）：{target}")
            return
        os.replace(str(staged), str(target))

    def start_process(self, exe: Path, extra_args: list[str]) -> int:
        exe = Path(exe)
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(
            [str(exe), *extra_args],
            cwd=str(exe.parent),
            creationflags=creationflags,
            close_fds=True,
        )
        return int(proc.pid)

    def stop_process(self, pid: int, timeout: float = 10.0) -> None:
        if pid <= 0:
            return
        if sys.platform == "win32":
            k32 = _win_kernel32()
            PROCESS_TERMINATE = 0x0001
            SYNCHRONIZE = 0x00100000
            handle = k32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, int(pid))
            if not handle:
                return
            try:
                k32.TerminateProcess(handle, 1)
                k32.WaitForSingleObject(handle, int(timeout * 1000))
            finally:
                k32.CloseHandle(handle)
            return
        try:
            os.kill(pid, 15)
        except OSError:
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.pid_alive(pid):
                return
            time.sleep(0.1)
        try:
            os.kill(pid, 9)
        except OSError:
            pass

    def check_health(self, port: int) -> bool:
        url = f"http://127.0.0.1:{int(port)}/api/health"
        try:
            with urllib.request.urlopen(url, timeout=3.0) as resp:
                if not (200 <= int(resp.status) < 400):
                    return False
                body = resp.read(64 * 1024)
            data = json.loads(body.decode("utf-8"))
            return isinstance(data, dict) and data.get("status") in ("healthy", "degraded")
        except (urllib.error.URLError, OSError, ValueError, Exception):  # noqa: BLE001
            return False

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def now(self) -> float:
        return time.time()


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------
def _apply_defaults(args: argparse.Namespace) -> argparse.Namespace:
    out = argparse.Namespace(**vars(args))
    base = default_update_dir()
    if not out.state_file:
        out.state_file = str(base / "update-state.json")
    if not out.startup_status_file:
        out.startup_status_file = str(base / "startup-status.json")
    if not out.log_file:
        out.log_file = str(base / "updater.log")
    return out


def validate_args(args: argparse.Namespace) -> dict:
    target = Path(args.target_exe)
    staged = Path(args.staged_exe)
    backup = Path(args.backup_exe)
    for label, p in (("target-exe", target), ("staged-exe", staged), ("backup-exe", backup),
                     ("state-file", Path(args.state_file)), ("log-file", Path(args.log_file)),
                     ("startup-status-file", Path(args.startup_status_file))):
        if not os.path.isabs(str(p)):
            raise UpdaterError("invalid_argument", f"{label} 必须是绝对路径：{p}")
    if target.name.lower() != "directorlab.exe":
        raise UpdaterError("invalid_target", f"目标文件名必须是 DirectorLab.exe：{target.name}")
    if _norm(staged.parent) != _norm(target.parent):
        raise UpdaterError("invalid_staged_path", "暂存文件必须与目标 EXE 位于同一目录（同卷替换）")
    if not (_norm(staged) != _norm(target) and _norm(backup) != _norm(target) and _norm(backup) != _norm(staged)):
        raise UpdaterError("invalid_argument", "目标、暂存、备份路径不能相同")
    if not (staged.name.startswith(_STAGED_PREFIX) and staged.name.endswith(_STAGED_SUFFIX)):
        raise UpdaterError("invalid_staged_path", "暂存文件名不符合规则（.DirectorLab.exe.<run-id>.staged）")
    if not _RUN_ID_RE.match(str(args.run_id)):
        raise UpdaterError("invalid_run_id", "run-id 含非法字符")
    if not _SHA256_RE.match(str(args.expected_sha256).lower()):
        raise UpdaterError("invalid_argument", "expected-sha256 必须是 64 位十六进制")
    if isinstance(args.expected_size, bool) or int(args.expected_size) <= 0:
        raise UpdaterError("invalid_argument", "expected-size 必须是正整数")
    if not _SEMVER_RE.match(str(args.expected_version)):
        raise UpdaterError("invalid_argument", "expected-version 不是合法 SemVer")
    if int(args.parent_pid) <= 0:
        raise UpdaterError("invalid_argument", "parent-pid 无效")
    if float(args.parent_timeout) <= 0 or float(args.startup_timeout) <= 0:
        raise UpdaterError("invalid_argument", "超时时间必须大于 0")
    if bool(args.database_backup) != bool(args.database_path):
        raise UpdaterError("invalid_argument", "database-backup 与 database-path 必须同时提供或同时省略")
    if args.database_backup:
        if not os.path.isabs(str(args.database_backup)) or not os.path.isabs(str(args.database_path)):
            raise UpdaterError("invalid_argument", "数据库路径必须是绝对路径")
    return {
        "parent_pid": int(args.parent_pid),
        "target_exe": target,
        "staged_exe": staged,
        "backup_exe": backup,
        "expected_version": str(args.expected_version),
        "expected_sha256": str(args.expected_sha256).lower(),
        "expected_size": int(args.expected_size),
        "run_id": str(args.run_id),
        "state_file": Path(args.state_file),
        "log_file": Path(args.log_file),
        "startup_status_file": Path(args.startup_status_file),
        "database_backup": Path(args.database_backup) if args.database_backup else None,
        "database_path": Path(args.database_path) if args.database_path else None,
        "parent_timeout": float(args.parent_timeout),
        "startup_timeout": float(args.startup_timeout),
    }


# ---------------------------------------------------------------------------
# 文件/数据库辅助
# ---------------------------------------------------------------------------
def verify_file(path: Path, *, expected_size: int, expected_sha256: str, label: str) -> None:
    if not path.is_file():
        raise UpdaterError("file_missing", f"{label}不存在：{path}")
    size = path.stat().st_size
    if size != expected_size:
        raise UpdaterError("size_mismatch", f"{label}大小不符：期望 {expected_size}，实际 {size}")
    digest = sha256_file(path)
    if digest.lower() != expected_sha256.lower():
        raise UpdaterError("checksum_mismatch", f"{label} SHA-256 校验失败")


def _dir_writable(directory: Path) -> bool:
    try:
        fd, tmp = tempfile.mkstemp(dir=str(directory), prefix=".dlab_updater_write_")
        os.close(fd)
        os.unlink(tmp)
        return True
    except OSError:
        return False


def restore_database(backup: Path, db_path: Path) -> None:
    if not backup.is_file():
        raise UpdaterError("database_backup_missing", f"数据库备份不存在：{backup}")
    try:
        conn = sqlite3.connect(f"file:{backup.as_posix()}?mode=ro", uri=True)
        try:
            check = conn.execute("PRAGMA integrity_check").fetchone()
            if not check or str(check[0]).lower() != "ok":
                raise UpdaterError("database_backup_invalid", "数据库备份完整性校验失败")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise UpdaterError("database_backup_invalid", f"数据库备份无法打开：{exc}") from exc
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(db_path.parent), prefix=db_path.name + ".restore.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        shutil.copyfile(backup, tmp_path)
        for suffix in ("-wal", "-shm", "-journal"):
            side = Path(str(db_path) + suffix)
            try:
                if side.exists():
                    side.unlink()
            except OSError:
                pass
        os.replace(tmp_path, db_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _notify_windows(title: str, message: str, *, error: bool = False) -> None:
    """失败/需要人工处理时弹 MessageBox 提示（Windows 桌面用户）。

    ``MessageBoxW`` 是模态阻塞调用：自动化（pytest、CI、win_update_acceptance.ps1）里若弹出来
    会一直挂住，因此可用环境变量 ``DLAB_UPDATER_NO_DIALOG=1`` 关闭弹窗（只写日志/状态文件）。
    """
    if sys.platform != "win32":
        return
    if os.environ.get("DLAB_UPDATER_NO_DIALOG") == "1":
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10 if error else 0x40)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run_update(arguments: argparse.Namespace, ops=None, logger: UpdaterLogger | None = None) -> int:
    ops = ops or SystemOps()
    args = _apply_defaults(arguments)
    logger = logger or UpdaterLogger(Path(args.log_file))
    state_path = Path(args.state_file)
    cfg: dict | None = None
    current_phase = "INIT"
    new_pid: int | None = None
    replaced = False
    backup_made = False
    old_sha: str | None = None
    old_size: int | None = None

    def st(phase: str, message: str, *, state: str = "installing", **extra) -> None:
        nonlocal current_phase
        current_phase = phase
        logger.info(f"{phase}: {message}")
        try:
            write_state(state_path, state=state, phase=phase, message=message, **extra)
        except OSError as exc:
            logger.warn(f"写入状态文件失败: {exc}")

    try:
        cfg = validate_args(args)
        st(
            "INIT",
            f"更新器启动 run_id={cfg['run_id']}，目标版本 {cfg['expected_version']}",
            run_id=cfg["run_id"],
            target_version=cfg["expected_version"],
            target_exe=str(cfg["target_exe"]),
            backup_exe=str(cfg["backup_exe"]),
            staged_exe=str(cfg["staged_exe"]),
            log_file=str(cfg["log_file"]),
            database_backup=str(cfg["database_backup"]) if cfg["database_backup"] else None,
            error_code=None,
            error_message=None,
            recovery_needed=False,
        )
        logger.info(
            f"Target={cfg['target_exe']} staged={cfg['staged_exe']} backup={cfg['backup_exe']} "
            f"parent_pid={cfg['parent_pid']} updater_version={UPDATER_VERSION}"
        )
        if not ops.platform_supported():
            raise UpdaterError("unsupported_platform", "DirectorLabUpdater 只能在 Windows 上运行")

        verify_file(cfg["staged_exe"], expected_size=cfg["expected_size"],
                    expected_sha256=cfg["expected_sha256"], label="暂存主程序")

        target = cfg["target_exe"]
        backup_exe = cfg["backup_exe"]
        db_backup = cfg["database_backup"]
        db_path = cfg["database_path"]

        if ops.pid_alive(cfg["parent_pid"]):
            image = ops.process_image_path(cfg["parent_pid"])
            if not image:
                raise UpdaterError("target_unverified", "无法校验父进程可执行文件路径，已拒绝替换")
            if _norm(Path(image)) != _norm(target):
                raise UpdaterError(
                    "target_mismatch",
                    f"父进程运行路径（{image}）与目标路径（{target}）不一致，已拒绝替换",
                )
        if db_backup is not None and not db_backup.is_file():
            raise UpdaterError("database_backup_missing", f"数据库备份不存在：{db_backup}")

        st("WAIT_OLD_PROCESS", f"等待主程序（PID {cfg['parent_pid']}）正常退出，最多 {cfg['parent_timeout']:.0f} 秒")
        waited = 0.0
        while ops.pid_alive(cfg["parent_pid"]) and waited < cfg["parent_timeout"]:
            ops.sleep(0.25)
            waited += 0.25
        if ops.pid_alive(cfg["parent_pid"]):
            raise UpdaterError(
                "parent_still_running",
                f"主程序未在 {cfg['parent_timeout']:.0f} 秒内退出，已停止更新（不会强制结束进程）",
            )

        st("CHECK_TARGET", "检查目标程序与目录写入权限")
        if not target.is_file():
            raise UpdaterError("target_missing", f"旧版本程序不存在：{target}")
        if not _dir_writable(target.parent):
            raise UpdaterError(
                "target_not_writable",
                f"程序目录没有写入权限，请关闭软件后手动替换：{target.parent}",
            )

        st("BACKUP_OLD_EXE", f"备份旧程序到 {backup_exe}")
        old_size = target.stat().st_size
        old_sha = sha256_file(target)
        backup_exe.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, backup_exe)
        try:
            verify_file(backup_exe, expected_size=old_size, expected_sha256=old_sha, label="旧程序备份")
        except UpdaterError:
            backup_made = True  # 备份文件存在，可尝试恢复
            raise
        backup_made = True

        st("REPLACE_EXE", "正在替换主程序")
        ops.replace_file(cfg["staged_exe"], target)
        replaced = True
        try:
            verify_file(target, expected_size=cfg["expected_size"],
                        expected_sha256=cfg["expected_sha256"], label="替换后的主程序")
        except UpdaterError as exc:
            raise UpdaterError("replace_verify_failed", exc.message) from exc

        st("START_NEW_PROCESS", "启动新版本并等待启动握手")
        new_pid = ops.start_process(target, ["--update-run-id", cfg["run_id"]])
        logger.info(f"新版本进程 PID={new_pid}")

        st("WAIT_HEALTHY", "等待新版本写入启动握手并通过 /api/health 检查")
        if not _wait_for_healthy(ops, cfg, new_pid, logger):
            raise UpdaterError("startup_failed", "新版本启动验证失败（握手或健康检查超时）")

        st(
            "SUCCESS",
            f"已成功更新到 {cfg['expected_version']}",
            state="succeeded",
            error_code=None,
            error_message=None,
            new_pid=new_pid,
            rolled_back=False,
        )
        # 成功后清理同目录下更旧的备份（当前备份保留；这里只清理本次的 .restore 临时文件）
        _cleanup_target_artifacts(target.parent, cfg["run_id"])
        return 0

    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, UpdaterError):
            err = exc
        else:
            err = UpdaterError("updater_internal_error", f"{type(exc).__name__}: {exc}")
        logger.error(f"更新失败（阶段 {current_phase}）：{err.code} - {err.message}")
        return _handle_failure(
            err,
            cfg=cfg,
            args=args,
            state_path=state_path,
            current_phase=current_phase,
            ops=ops,
            logger=logger,
            new_pid=new_pid,
            replaced=replaced,
            backup_made=backup_made,
            old_sha=old_sha,
            old_size=old_size,
        )
    finally:
        logger.close()


def _wait_for_healthy(ops, cfg: dict, new_pid: int, logger: UpdaterLogger) -> bool:
    deadline = ops.now() + cfg["startup_timeout"]
    last_log = 0.0
    while ops.now() < deadline:
        if new_pid and not ops.pid_alive(new_pid):
            logger.error(f"新版本进程（PID {new_pid}）已提前退出")
            return False
        data = read_json(cfg["startup_status_file"])
        if isinstance(data, dict):
            if data.get("run_id") == cfg["run_id"] and data.get("status") in ("failed", "error"):
                logger.error(f"新版本启动握手失败：{data.get('error') or data.get('message') or '未知原因'}")
                return False
            if (
                data.get("run_id") == cfg["run_id"]
                and data.get("status") == "started"
                and str(data.get("version")) == cfg["expected_version"]
            ):
                port = data.get("port")
                if isinstance(port, int) and 0 < port < 65536 and ops.check_health(port):
                    logger.info(f"启动握手成功：port={port} version={data.get('version')} pid={data.get('pid')}")
                    return True
                if ops.now() - last_log >= 2.0:
                    logger.warn(f"握手文件已出现，但健康检查尚未通过：port={port}")
                    last_log = ops.now()
        elif ops.now() - last_log >= 2.0:
            logger.info("等待启动握手文件…")
            last_log = ops.now()
        ops.sleep(0.25)
    return False


def _cleanup_target_artifacts(target_dir: Path, run_id: str) -> None:
    for pattern in (f".DirectorLab.exe.{run_id}.staged", f".DirectorLab.exe.{run_id}.restore"):
        p = target_dir / pattern
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _handle_failure(
    err: UpdaterError,
    *,
    cfg: dict | None,
    args: argparse.Namespace,
    state_path: Path,
    current_phase: str,
    ops,
    logger: UpdaterLogger,
    new_pid: int | None,
    replaced: bool,
    backup_made: bool,
    old_sha: str | None,
    old_size: int | None,
) -> int:
    need_rollback = replaced or new_pid is not None
    if cfg is None:
        try:
            write_state(
                state_path,
                state="failed",
                phase=current_phase or "INIT",
                message=err.message,
                error_code=err.code,
                error_message=err.message,
                updated_at=_now_iso(),
            )
        except OSError:
            pass
        _notify_windows("Director Lab 更新失败", f"{err.message}\n\n日志：{args.log_file}", error=True)
        return 1
    if not need_rollback:
        try:
            write_state(
                state_path,
                state="failed",
                phase=current_phase,
                message=err.message,
                error_code=err.code,
                error_message=err.message,
                failed_phase=current_phase,
                run_id=cfg["run_id"],
            )
        except OSError:
            pass
        if err.code == "parent_still_running":
            _notify_windows("Director Lab 更新未执行", err.message + "\n\n请关闭软件后重试。", error=True)
        elif err.code == "target_not_writable":
            _notify_windows("Director Lab 需要手动更新", err.message, error=True)
        else:
            _notify_windows("Director Lab 更新失败", f"{err.message}\n\n日志：{cfg['log_file']}", error=True)
        return 1

    target = cfg["target_exe"]
    backup_exe = cfg["backup_exe"]
    db_backup = cfg["database_backup"]
    db_path = cfg["database_path"]
    restarted_pid = None
    try:
        logger.info("开始回滚：停止新版本 → 恢复旧 EXE → 恢复数据库备份")
        try:
            write_state(state_path, state="installing", phase="STOP_NEW_PROCESS",
                        message="更新失败，正在停止新版本并回滚…", run_id=cfg["run_id"])
        except OSError:
            pass
        if new_pid and ops.pid_alive(new_pid):
            ops.stop_process(new_pid)
            deadline = ops.now() + 10.0
            while ops.pid_alive(new_pid) and ops.now() < deadline:
                ops.sleep(0.25)
            if ops.pid_alive(new_pid):
                raise UpdaterError("stop_new_failed", f"无法结束新版本进程 PID {new_pid}")
        if replaced:
            try:
                write_state(state_path, state="installing", phase="RESTORE_OLD_EXE",
                            message="正在恢复旧版本程序…", run_id=cfg["run_id"])
            except OSError:
                pass
            if not backup_exe.is_file():
                raise UpdaterError("backup_missing", f"旧程序备份不存在：{backup_exe}")
            if old_sha is None or old_size is None:
                old_size = backup_exe.stat().st_size
                old_sha = sha256_file(backup_exe)
            restore_tmp = target.parent / f".{target.name}.{cfg['run_id']}.restore"
            shutil.copy2(backup_exe, restore_tmp)
            verify_file(restore_tmp, expected_size=old_size, expected_sha256=old_sha, label="旧程序恢复副本")
            ops.replace_file(restore_tmp, target)
            verify_file(target, expected_size=old_size, expected_sha256=old_sha, label="恢复后的旧程序")
        if db_backup is not None and db_path is not None and new_pid is not None:
            try:
                write_state(state_path, state="installing", phase="RESTORE_DATABASE",
                            message="正在恢复更新前数据库备份…", run_id=cfg["run_id"])
            except OSError:
                pass
            restore_database(db_backup, db_path)
            logger.info(f"已恢复数据库备份：{db_backup} -> {db_path}")
        try:
            restarted_pid = ops.start_process(target, [])
            logger.info(f"旧版本已重新启动 PID={restarted_pid}")
        except Exception as exc:  # noqa: BLE001
            logger.warn(f"旧版本已恢复但自动重启失败，请手动启动：{exc}")
        try:
            write_state(
                state_path,
                state="rolled_back",
                phase="ROLLBACK_SUCCESS",
                message="更新失败，已恢复到旧版本并恢复数据库备份，请手动重新启动软件" if restarted_pid is None else "更新失败，已恢复到旧版本并重新启动",
                error_code=err.code,
                error_message=err.message,
                failed_phase=current_phase,
                rolled_back=True,
                rollback_restarted_pid=restarted_pid,
                run_id=cfg["run_id"],
                recovery_needed=False,
            )
        except OSError:
            pass
        _notify_windows(
            "Director Lab 更新失败",
            f"{err.message}\n\n已自动恢复到旧版本。\n日志：{cfg['log_file']}",
            error=True,
        )
        return 2
    except Exception as rb_exc:  # noqa: BLE001
        rb_err = rb_exc if isinstance(rb_exc, UpdaterError) else UpdaterError("rollback_failed", str(rb_exc))
        logger.error(f"回滚失败：{rb_err.code} - {rb_err.message}")
        try:
            write_state(
                state_path,
                state="rollback_failed",
                phase="ROLLBACK_FAILED",
                message=f"更新失败且回滚失败：{rb_err.message}；请使用备份手动恢复：{backup_exe}",
                error_code=err.code,
                error_message=err.message,
                failed_phase=current_phase,
                rollback_error=rb_err.message,
                backup_exe=str(backup_exe),
                database_backup=str(db_backup) if db_backup else None,
                run_id=cfg["run_id"],
                recovery_needed=True,
            )
        except OSError:
            pass
        _notify_windows(
            "Director Lab 回滚失败",
            f"更新失败且回滚失败：{rb_err.message}\n\n旧程序备份：{backup_exe}\n数据库备份：{db_backup}\n日志：{cfg['log_file']}",
            error=True,
        )
        return 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="DirectorLabUpdater")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--target-exe", required=True)
    parser.add_argument("--staged-exe", required=True)
    parser.add_argument("--backup-exe", required=True)
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--expected-size", type=int, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--database-backup", default=None)
    parser.add_argument("--database-path", default=None)
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--log-file", default=None)
    parser.add_argument("--startup-status-file", default=None)
    parser.add_argument("--updater-version", default=UPDATER_VERSION)
    parser.add_argument("--parent-timeout", type=float, default=60.0)
    parser.add_argument("--startup-timeout", type=float, default=90.0)
    return parser


def _handle_version(argv: list[str]) -> int | None:
    """处理 --version / --version-file；窗口模式（sys.stdout=None）也能输出版本。"""
    want_print = "--version" in argv
    version_file = None
    if "--version-file" in argv:
        idx = argv.index("--version-file")
        if idx + 1 >= len(argv):
            return 2
        version_file = Path(argv[idx + 1])
    if not want_print and version_file is None:
        return None
    text = f"DirectorLabUpdater {UPDATER_VERSION}"
    if want_print and sys.stdout is not None:
        try:
            print(text)
        except Exception:  # noqa: BLE001
            pass
    if version_file is not None:
        try:
            version_file.parent.mkdir(parents=True, exist_ok=True)
            version_file.write_text(text + "\n", encoding="utf-8")
        except OSError:
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    version_result = _handle_version(argv)
    if version_result is not None:
        return version_result
    parser = build_parser()
    args = parser.parse_args(argv)
    args = _apply_defaults(args)
    try:
        validate_args(args)
    except UpdaterError as exc:
        if sys.stderr is not None:
            print(f"DirectorLabUpdater: {exc.message}", file=sys.stderr)
        else:
            _notify_windows("Director Lab 更新器参数错误", exc.message, error=True)
        return 2
    return run_update(args)


if __name__ == "__main__":
    sys.exit(main())
