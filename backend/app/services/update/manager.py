"""在线更新状态机：检查、下载、校验、就绪检查、安装准备。

本模块只管理本机桌面版的更新流程；更新清单必须通过 Ed25519 验签，
下载文件必须通过大小 + SHA-256 校验后才进入 ready_to_install。
"""
from __future__ import annotations

import copy
import os
import shutil
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import get_settings
from app.core.version import get_app_version
from app.services.update import database_backup, downloader, installer, paths
from app.services.update import manifest as manifest_mod
from app.services.update.errors import UpdateError
from app.services.update.manifest import PLATFORM, parse_trusted_hosts
from app.services.update.release_config import resolve_update_config
from app.services.update.version import compare_versions

ACTIVE_TASK_STATUSES = ("queued", "pending", "running")
ACTIVE_JOB_STATUSES = ("queued", "running", "submission_unknown", "chained_wait")

STATE_IDLE = "idle"
STATE_CHECKING = "checking"
STATE_AVAILABLE = "available"
STATE_UP_TO_DATE = "up_to_date"
STATE_DOWNLOADING = "downloading"
STATE_VERIFYING = "verifying"
STATE_READY = "ready_to_install"
STATE_PREPARING = "preparing"
STATE_INSTALLING = "installing"
STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"
STATE_CANCELED = "canceled"
STATE_ROLLED_BACK = "rolled_back"
STATE_ROLLBACK_FAILED = "rollback_failed"

BUSY_STATES = {STATE_CHECKING, STATE_DOWNLOADING, STATE_VERIFYING, STATE_PREPARING, STATE_INSTALLING}
ALL_STATES = {
    STATE_IDLE, STATE_CHECKING, STATE_AVAILABLE, STATE_UP_TO_DATE,
    STATE_DOWNLOADING, STATE_VERIFYING, STATE_READY, STATE_PREPARING,
    STATE_INSTALLING, STATE_SUCCEEDED, STATE_FAILED, STATE_CANCELED,
    STATE_ROLLED_BACK, STATE_ROLLBACK_FAILED,
}
REQUIRED_READINESS_CHECKS = (
    "platform_supported",
    "desktop_build",
    "target_exe_name",
    "target_writable",
    "disk_space",
    "database_present",
    "database_readable",
    "update_ready",
)
_CHECK_MESSAGES = {
    "platform_supported": ("update_platform_unsupported", "仅支持 Windows x64 桌面版在线更新"),
    "desktop_build": ("update_not_desktop_build", "当前不是打包后的桌面程序，无法在线替换"),
    "target_exe_name": ("update_unsupported_exe", "当前程序文件名不是 DirectorLab.exe"),
    "target_writable": ("update_target_not_writable", "程序所在目录没有写入权限，请手动下载替换或授权后重试"),
    "disk_space": ("update_disk_space_low", "磁盘可用空间不足"),
    "database_present": ("update_database_missing", "未找到 SQLite 数据库文件，无法创建更新前备份"),
    "database_readable": ("update_database_unreadable", "无法检查当前活动任务状态，已阻止安装"),
    "update_ready": ("update_not_ready", "更新包尚未下载并校验完成"),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _default_state() -> dict:
    return {
        "state": STATE_IDLE,
        "message": "尚未检查更新",
        "updated_at": _now_iso(),
        "current_version": get_app_version(),
    }


def _allowed_hosts_for(settings, manifest_url: str) -> set[str]:
    from urllib.parse import urlsplit

    hosts = set(resolve_update_config(settings).trusted_hosts)
    if manifest_url:
        host = urlsplit(manifest_url).hostname
        if host:
            hosts.add(host.lower())
    return hosts


def _dir_writable(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        fd, tmp = tempfile.mkstemp(dir=str(path), prefix=".dlab_write_test_")
        os.close(fd)
        os.unlink(tmp)
        return True
    except OSError:
        return False


class UpdateManager:
    def __init__(self):
        self._lock = threading.RLock()
        self._state: dict | None = None
        self._manifest: dict | None = None
        self._checked_at: str | None = None
        self._disk_mtime: float | None = None
        self._download_thread: threading.Thread | None = None
        self._cancel_event = threading.Event()
        self._progress = {
            "downloaded": 0,
            "total": 0,
            "speed": 0.0,
            "current_asset": None,
        }
        self._last_progress_at = 0.0
        self._last_progress_bytes = 0

    # ------------------------------------------------------------------ 持久化
    def _state_path(self) -> Path:
        return paths.state_file()

    def _persist(self) -> None:
        data = copy.deepcopy(self._state or _default_state())
        data["updated_at"] = _now_iso()
        data["current_version"] = get_app_version()
        paths.atomic_write_json(self._state_path(), data)
        try:
            self._disk_mtime = self._state_path().stat().st_mtime
        except OSError:
            self._disk_mtime = None

    def _sync_from_disk_if_newer(self, *, force: bool = False) -> None:
        p = self._state_path()
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return
        if not force and self._disk_mtime is not None and mtime <= self._disk_mtime:
            return
        data = paths.read_json(p)
        if isinstance(data, dict):
            self._state = data
            self._disk_mtime = mtime
            manifest = data.get("manifest")
            if isinstance(manifest, dict):
                self._manifest = manifest
            if data.get("checked_at"):
                self._checked_at = data["checked_at"]

    # ------------------------------------------------------------------ 基础信息
    def _manifest_url(self, settings=None) -> str:
        return resolve_update_config(settings or get_settings()).manifest_url

    def info(self) -> dict:
        settings = get_settings()
        cfg = resolve_update_config(settings)
        app_exe = paths.current_app_exe()
        status = self.status()
        return {
            "current_version": get_app_version(),
            "updater_version": installer.UPDATER_VERSION,
            "platform": paths.platform_tag(),
            "is_desktop_build": paths.is_desktop_build(),
            "app_path": str(app_exe) if app_exe else None,
            "channel": cfg.channel,
            "update_source_configured": cfg.source_configured,
            "signature_configured": cfg.signature_configured,
            "custom_ca_configured": cfg.custom_ca_configured,
            "state": status.get("state", STATE_IDLE),
            "checked_at": self._checked_at or status.get("checked_at"),
            "data_dir": str(get_settings().data_dir),
        }

    # ------------------------------------------------------------------ 检查更新
    def _history(self) -> list[dict]:
        data = paths.read_json(paths.history_file(), [])
        return data if isinstance(data, list) else []

    def _append_history(self, manifest: dict, checked_at: str) -> None:
        history = self._history()
        by_version: dict[str, dict] = {}
        for item in history:
            if isinstance(item, dict) and isinstance(item.get("version"), str):
                by_version[item["version"]] = item
        entry = {
            "version": manifest["version"],
            "published_at": manifest.get("published_at"),
            "release_notes": manifest.get("release_notes") or [],
            "checked_at": checked_at,
        }
        by_version[manifest["version"]] = entry
        for item in manifest.get("history") or []:
            if not isinstance(item, dict):
                continue
            version = item.get("version")
            if not isinstance(version, str):
                continue
            existing = by_version.get(version)
            if existing and existing.get("checked_at"):
                continue
            by_version[version] = {
                "version": version,
                "published_at": item.get("published_at"),
                "release_notes": item.get("release_notes") or [],
                "checked_at": checked_at,
            }

        def sort_key(item: dict):
            return (item.get("published_at") or "", item.get("checked_at") or "")

        ordered = sorted(by_version.values(), key=sort_key, reverse=True)[:20]
        try:
            paths.atomic_write_json(paths.history_file(), ordered)
        except OSError:
            pass

    def _history_response(self) -> list[dict]:
        history = self._history()
        ordered = sorted(
            history,
            key=lambda x: (x.get("published_at") or "", x.get("checked_at") or ""),
            reverse=True,
        )
        return ordered[:20]

    def _check_response(self) -> dict:
        st = self._state or _default_state()
        history = self._history_response()
        latest = st.get("latest_version") or (self._manifest or {}).get("version")
        return {
            "current_version": get_app_version(),
            "latest_version": latest,
            "has_update": bool(st.get("has_update")),
            "state": st.get("state"),
            "channel": manifest_mod.CHANNEL,
            "display_name": st.get("display_name"),
            "published_at": st.get("published_at"),
            "release_notes": st.get("release_notes") or [],
            "release_url": st.get("release_url"),
            "force_update": bool(st.get("force_update")),
            "min_updater_version": st.get("min_updater_version"),
            "updater_upgrade_required": bool(st.get("updater_upgrade_required")),
            "checked_at": st.get("checked_at") or self._checked_at,
            "history": history,
        }

    def check(self) -> dict:
        with self._lock:
            self._sync_from_disk_if_newer()
            current = (self._state or {}).get("state")
            if current in BUSY_STATES:
                raise UpdateError("update_busy", "更新任务正在进行中，请稍后再试", 409)
            settings = get_settings()
            cfg = resolve_update_config(settings)
            manifest_url = cfg.manifest_url
            public_key = cfg.public_key
            self._state = {
                **_default_state(),
                "state": STATE_CHECKING,
                "message": "正在检查更新…",
                "checked_at": None,
            }
            self._persist()

        try:
            if not manifest_url:
                raise UpdateError("update_source_not_configured", "尚未配置更新源（update_manifest_url），无法检查更新", 409)
            if not public_key:
                raise UpdateError("update_public_key_not_configured", "尚未配置更新签名公钥，无法验证更新清单", 409)
            manifest = downloader.fetch_and_verify_manifest(
                manifest_url,
                public_key,
                current_version=get_app_version(),
                updater_version=installer.UPDATER_VERSION,
                trusted_hosts=cfg.trusted_hosts,
                timeout=float(getattr(settings, "update_check_timeout_seconds", 15.0) or 15.0),
                max_manifest_bytes=int(getattr(settings, "update_max_manifest_bytes", 2 * 1024 * 1024) or 2 * 1024 * 1024),
                max_asset_size=int(getattr(settings, "update_max_download_bytes", 1_000_000_000) or 1_000_000_000),
                ca_certificate=cfg.ca_certificate or None,
            )
            checked_at = _now_iso()
            state = STATE_AVAILABLE if manifest.get("has_update") else STATE_UP_TO_DATE
            message = (
                f"发现新版本 {manifest['version']}"
                if manifest.get("has_update")
                else f"当前已是最新版本（{manifest['version']}）"
            )
            with self._lock:
                self._manifest = manifest
                self._checked_at = checked_at
                self._progress = {"downloaded": 0, "total": 0, "speed": 0.0, "current_asset": None}
                self._state = {
                    **_default_state(),
                    "state": state,
                    "message": message,
                    "latest_version": manifest["version"],
                    "has_update": bool(manifest.get("has_update")),
                    "display_name": manifest.get("display_name"),
                    "published_at": manifest.get("published_at"),
                    "release_notes": manifest.get("release_notes") or [],
                    "release_url": manifest.get("release_url"),
                    "force_update": bool(manifest.get("force_update")),
                    "min_updater_version": manifest.get("min_updater_version"),
                    "updater_upgrade_required": bool(manifest.get("updater_upgrade_required")),
                    "manifest": manifest,
                    "downloaded": {},
                    "checked_at": checked_at,
                    "error_code": None,
                    "error_message": None,
                    "recovery_needed": False,
                }
                self._persist()
                self._append_history(manifest, checked_at)
                return self._check_response()
        except UpdateError as exc:
            with self._lock:
                self._state = {
                    **_default_state(),
                    "state": STATE_FAILED,
                    "message": exc.message,
                    "error_code": exc.code,
                    "error_message": exc.message,
                    "checked_at": _now_iso(),
                    "latest_version": None,
                }
                self._persist()
            raise

    # ------------------------------------------------------------------ 下载
    def start_download(self) -> dict:
        with self._lock:
            self._sync_from_disk_if_newer()
            st = copy.deepcopy(self._state or _default_state())
            cur = st.get("state")
            if cur in BUSY_STATES:
                raise UpdateError("update_busy", "更新任务正在进行中，请稍后再试", 409)
            manifest = self._manifest or st.get("manifest")
            if not isinstance(manifest, dict) or not manifest.get("has_update"):
                if cur == STATE_UP_TO_DATE:
                    raise UpdateError("update_not_available", "当前已是最新版本，无需下载", 409)
                raise UpdateError("update_not_available", "请先检查更新，确认有新版本后再下载", 409)
            if cur == STATE_READY:
                return {"ok": True, "state": STATE_READY, **self._status_locked()}
            if cur not in (STATE_AVAILABLE, STATE_CANCELED, STATE_FAILED):
                raise UpdateError("update_not_available", "当前状态不能开始下载", 409)

            platform_assets = manifest["assets"][PLATFORM]
            app_asset = platform_assets["app"]
            updater_asset = platform_assets.get("updater")
            assets = [("app", app_asset)]
            if updater_asset:
                assets.append(("updater", updater_asset))
            total = sum(int(a["size"]) for _, a in assets)

            self._manifest = manifest
            self._cancel_event = threading.Event()
            self._progress = {
                "downloaded": 0,
                "total": total,
                "speed": 0.0,
                "current_asset": "app",
            }
            self._last_progress_at = time.monotonic()
            self._last_progress_bytes = 0
            self._state = {
                **st,
                "state": STATE_DOWNLOADING,
                "phase": "DOWNLOAD",
                "message": f"正在准备下载 {app_asset['file_name']}",
                "error_code": None,
                "error_message": None,
                "downloaded": {},
                "recovery_needed": False,
                "run_id": None,
            }
            self._persist()
            thread = threading.Thread(
                target=self._download_worker,
                args=(manifest,),
                name="dlab-update-download",
                daemon=True,
            )
            self._download_thread = thread
            thread.start()
            return {"ok": True, "state": STATE_DOWNLOADING, "total_bytes": total}

    def _download_worker(self, manifest: dict) -> None:
        version = manifest["version"]
        platform_assets = manifest["assets"][PLATFORM]
        assets = [("app", platform_assets["app"])]
        if platform_assets.get("updater"):
            assets.append(("updater", platform_assets["updater"]))
        dl_dir = paths.downloads_dir(version)
        downloaded: dict[str, dict] = {}
        base_offset = 0
        try:
            settings = get_settings()
            cfg = resolve_update_config(settings)
            allowed_hosts = _allowed_hosts_for(settings, self._manifest_url(settings))
            max_bytes = int(getattr(settings, "update_max_download_bytes", 1_000_000_000) or 1_000_000_000)
            timeout = float(getattr(settings, "update_download_timeout_seconds", 30.0) or 30.0)
            for name, asset in assets:
                if self._cancel_event.is_set():
                    raise UpdateError("update_canceled", "下载已取消", 409)
                with self._lock:
                    self._state["message"] = f"正在下载 {asset['file_name']}"
                    self._progress["current_asset"] = name
                self._last_progress_at = time.monotonic()
                self._last_progress_bytes = 0
                dest = dl_dir / asset["file_name"]
                local_offset = base_offset

                def _progress_cb(written: int, _name=name, _offset=local_offset) -> None:
                    now = time.monotonic()
                    with self._lock:
                        self._progress["downloaded"] = _offset + written
                        self._progress["current_asset"] = _name
                        elapsed = now - self._last_progress_at
                        if elapsed >= 0.25:
                            delta = written - self._last_progress_bytes
                            self._progress["speed"] = max(0.0, delta / elapsed)
                            self._last_progress_at = now
                            self._last_progress_bytes = written

                downloader.download_file(
                    asset["download_url"],
                    dest,
                    expected_size=int(asset["size"]),
                    expected_sha256=asset["sha256"],
                    max_bytes=max_bytes,
                    timeout=timeout,
                    allowed_hosts=allowed_hosts,
                    cancel_event=self._cancel_event,
                    progress_cb=_progress_cb,
                    ca_certificate=cfg.ca_certificate or None,
                )
                downloaded[name] = {
                    "path": str(dest),
                    "file_name": asset["file_name"],
                    "size": int(asset["size"]),
                    "sha256": asset["sha256"],
                }
                base_offset += int(asset["size"])
                with self._lock:
                    self._progress["downloaded"] = base_offset
                    self._progress["speed"] = 0.0

            if self._cancel_event.is_set():
                raise UpdateError("update_canceled", "下载已取消", 409)
            with self._lock:
                self._state["state"] = STATE_VERIFYING
                self._state["phase"] = "VERIFY"
                self._state["message"] = "正在校验更新包…"
                self._progress["speed"] = 0.0
                self._persist()
            for name, asset in assets:
                downloader.verify_file(
                    Path(downloaded[name]["path"]),
                    expected_size=int(asset["size"]),
                    expected_sha256=asset["sha256"],
                )
            with self._lock:
                self._state["state"] = STATE_READY
                self._state["phase"] = "READY"
                self._state["message"] = "更新包已校验，可安装"
                self._state["downloaded"] = downloaded
                self._state["target_version"] = version
                self._state["error_code"] = None
                self._state["error_message"] = None
                self._state["message"] = "更新包已校验，可安装"
                self._progress["downloaded"] = self._progress["total"]
                self._progress["speed"] = 0.0
                self._persist()
        except UpdateError as exc:
            with self._lock:
                self._progress["speed"] = 0.0
                if exc.code == "update_canceled":
                    self._state["state"] = STATE_CANCELED
                    self._state["phase"] = "CANCELED"
                    self._state["message"] = "下载已取消"
                    self._state["error_code"] = None
                    self._state["error_message"] = None
                else:
                    self._state["state"] = STATE_FAILED
                    self._state["phase"] = "FAILED"
                    self._state["message"] = exc.message
                    self._state["error_code"] = exc.code
                    self._state["error_message"] = exc.message
                self._state["downloaded"] = downloaded
                self._persist()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._progress["speed"] = 0.0
                self._state["state"] = STATE_FAILED
                self._state["phase"] = "FAILED"
                self._state["message"] = f"下载失败：{exc}"
                self._state["error_code"] = "update_download_failed"
                self._state["error_message"] = str(exc)
                self._state["downloaded"] = downloaded
                self._persist()

    def cancel_download(self) -> dict:
        with self._lock:
            st = self._state or _default_state()
            if st.get("state") not in (STATE_DOWNLOADING, STATE_VERIFYING):
                raise UpdateError("update_not_downloading", "当前没有正在进行的下载", 409)
            self._cancel_event.set()
            st["message"] = "正在取消下载…"
            return {"ok": True, "cancel_requested": True, "state": st.get("state")}

    # ------------------------------------------------------------------ 状态
    def _status_locked(self) -> dict:
        st = copy.deepcopy(self._state or _default_state())
        cur = st.get("state", STATE_IDLE)
        downloading = cur in (STATE_DOWNLOADING, STATE_VERIFYING) and self._download_thread is not None and self._download_thread.is_alive()
        if downloading:
            downloaded = int(self._progress.get("downloaded") or 0)
            total = int(self._progress.get("total") or 0)
            speed = float(self._progress.get("speed") or 0.0)
        else:
            downloaded = int(st.get("downloaded_bytes") or 0)
            total = int(st.get("total_bytes") or 0)
            if cur == STATE_READY:
                dl = st.get("downloaded") or {}
                total = total or sum(int(v.get("size") or 0) for v in dl.values() if isinstance(v, dict))
                downloaded = total if total else downloaded
            speed = 0.0
        if cur == STATE_READY and total:
            downloaded = total
        progress = round(downloaded * 100.0 / total, 2) if total else 0.0
        downloaded_public = {}
        for name, item in (st.get("downloaded") or {}).items():
            if isinstance(item, dict):
                downloaded_public[name] = {
                    "file_name": item.get("file_name"),
                    "size": item.get("size"),
                    "sha256": item.get("sha256"),
                    "ready": True,
                }
        manifest = st.get("manifest") if isinstance(st.get("manifest"), dict) else (self._manifest or {})
        current_version = get_app_version()
        latest_version = st.get("latest_version") or manifest.get("version")
        has_update = bool(st.get("has_update"))
        if latest_version:
            try:
                has_update = compare_versions(str(latest_version), current_version) > 0
            except UpdateError:
                pass
        return {
            "state": cur,
            "phase": st.get("phase"),
            "message": st.get("message") or "",
            "error_code": st.get("error_code"),
            "error_message": st.get("error_message"),
            "current_version": current_version,
            "updater_version": installer.UPDATER_VERSION,
            "latest_version": latest_version,
            "target_version": st.get("target_version") or st.get("latest_version"),
            "has_update": has_update,
            "display_name": st.get("display_name") or manifest.get("display_name"),
            "published_at": st.get("published_at") or manifest.get("published_at"),
            "release_notes": st.get("release_notes") or manifest.get("release_notes") or [],
            "release_url": st.get("release_url") or manifest.get("release_url"),
            "force_update": bool(st.get("force_update")),
            "checked_at": st.get("checked_at") or self._checked_at,
            "downloaded_bytes": downloaded,
            "total_bytes": total,
            "progress": progress,
            "speed_bytes_per_second": speed,
            "downloaded": downloaded_public,
            "run_id": st.get("run_id"),
            "backup_exe": st.get("backup_exe"),
            "database_backup": st.get("database_backup"),
            "log_file": st.get("log_file"),
            "target_exe": st.get("target_exe"),
            "recovery_needed": bool(st.get("recovery_needed")),
            "updated_at": st.get("updated_at"),
            "history": self._history_response(),
        }

    def status(self) -> dict:
        with self._lock:
            if self._state is not None:
                self._sync_from_disk_if_newer()
            else:
                self._sync_from_disk_if_newer(force=True)
            return self._status_locked()

    # ------------------------------------------------------------------ 启动时恢复现场
    def on_app_started(self, run_id: str | None = None) -> None:
        """应用启动时识别更新器现场：正常升级保留 installing，异常中断标记恢复提示。"""
        run_id = run_id or os.environ.get("DLAB_UPDATE_RUN_ID") or None
        with self._lock:
            p = self._state_path()
            if not p.is_file():
                return
            self._sync_from_disk_if_newer(force=True)
            st = self._state
            if not isinstance(st, dict):
                return
            cur = st.get("state")
            if cur in (STATE_CHECKING, STATE_DOWNLOADING, STATE_VERIFYING):
                new_state = {
                    **st,
                    "state": STATE_FAILED if cur != STATE_CHECKING else STATE_IDLE,
                    "phase": "INTERRUPTED",
                    "message": "上次更新下载已中断，请重新检查更新" if cur != STATE_CHECKING else "尚未检查更新",
                    "error_code": "update_download_interrupted" if cur != STATE_CHECKING else None,
                    "error_message": "上次更新下载已中断" if cur != STATE_CHECKING else None,
                    "updated_at": _now_iso(),
                }
                self._state = new_state
                self._persist()
                return
            if cur in (STATE_PREPARING, STATE_INSTALLING) or st.get("phase") in (
                "INIT", "WAIT_OLD_PROCESS", "CHECK_TARGET", "BACKUP_OLD_EXE",
                "REPLACE_EXE", "START_NEW_PROCESS", "WAIT_HEALTHY",
                "STOP_NEW_PROCESS", "RESTORE_OLD_EXE", "RESTORE_DATABASE",
            ):
                if run_id and st.get("run_id") == run_id:
                    # 由本次更新启动的新版本：等待更新器完成握手后写入最终状态
                    return
                msg = "检测到上次更新未完成，更新器可能异常退出；旧程序备份与数据库备份已保留，请查看更新日志或重新检查更新"
                self._state = {
                    **st,
                    "state": STATE_FAILED,
                    "phase": st.get("phase") or "INTERRUPTED",
                    "message": msg,
                    "error_code": "update_interrupted",
                    "error_message": msg,
                    "recovery_needed": True,
                    "updated_at": _now_iso(),
                }
                self._persist()

    # ------------------------------------------------------------------ 就绪检查
    def _collect_active_work(self) -> dict:
        from app.core import database as database_mod

        try:
            from app.models import Job, Task
            from app.models.music import MusicTask
            from app.models.mv import MvTask
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "tasks": [], "jobs": [], "music_tasks": [], "mv_tasks": []}
        session = None
        try:
            session = database_mod.SessionLocal()
            tasks = (
                session.query(Task)
                .filter(Task.status.in_(ACTIVE_TASK_STATUSES))
                .order_by(Task.created_at.desc())
                .limit(50)
                .all()
            )
            jobs = (
                session.query(Job)
                .filter(Job.status.in_(ACTIVE_JOB_STATUSES))
                .order_by(Job.created_at.desc())
                .limit(50)
                .all()
            )
            music_tasks = (
                session.query(MusicTask)
                .filter(MusicTask.status.in_(("queued", "running")))
                .order_by(MusicTask.created_at.desc())
                .limit(50)
                .all()
            )
            mv_tasks = (
                session.query(MvTask)
                .filter(MvTask.status.in_((
                    "queued", "generating_keyframes", "awaiting_keyframe_confirmation",
                    "generating_segments", "concatenating",
                )))
                .order_by(MvTask.created_at.desc())
                .limit(50)
                .all()
            )
            items = []
            for t in tasks:
                items.append(
                    {
                        "kind": "task",
                        "id": t.id,
                        "type": t.task_type,
                        "status": t.status,
                        "title": t.title or t.task_type,
                    }
                )
            for j in jobs:
                items.append(
                    {
                        "kind": "job",
                        "id": j.id,
                        "type": j.job_type,
                        "status": j.status,
                        "title": j.job_type,
                    }
                )
            for m in music_tasks:
                items.append(
                    {
                        "kind": "music",
                        "id": m.id,
                        "type": "music",
                        "status": m.status,
                        "title": m.title or m.style or "音乐生成",
                    }
                )
            for m in mv_tasks:
                items.append(
                    {
                        "kind": "mv",
                        "id": m.id,
                        "type": "mv",
                        "status": m.status,
                        "title": m.music_title or m.theme or "MV 生成",
                    }
                )
            return {
                "ok": True,
                "error": None,
                "tasks": tasks,
                "jobs": jobs,
                "music_tasks": music_tasks,
                "mv_tasks": mv_tasks,
                "items": items,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "tasks": [], "jobs": [], "music_tasks": [], "mv_tasks": []}
        finally:
            if session is not None:
                session.close()

    def _downloaded_ready(self, st: dict) -> bool:
        if st.get("state") != STATE_READY:
            return False
        downloaded = st.get("downloaded") or {}
        manifest = st.get("manifest") if isinstance(st.get("manifest"), dict) else None
        if not manifest:
            return False
        platform_assets = manifest.get("assets", {}).get(PLATFORM, {})
        for name in ("app", "updater"):
            asset = platform_assets.get(name)
            if not asset:
                continue
            item = downloaded.get(name)
            if not isinstance(item, dict) or not item.get("path"):
                return False
            p = Path(item["path"])
            try:
                if not p.is_file() or p.stat().st_size != int(asset["size"]):
                    return False
            except OSError:
                return False
        return True

    def readiness(self) -> dict:
        with self._lock:
            self._sync_from_disk_if_newer()
        settings = get_settings()
        app_exe = paths.current_app_exe()
        platform_ok = paths.platform_tag() == "windows-x64"
        desktop_ok = paths.is_desktop_build() and app_exe is not None
        target_name_ok = bool(app_exe and app_exe.name.lower() == "directorlab.exe")
        target_writable = bool(app_exe and _dir_writable(app_exe.parent))
        db_path = paths.database_path()
        db_present = bool(db_path and db_path.is_file())

        active = self._collect_active_work()
        active_tasks = len(active.get("tasks") or []) + len(active.get("music_tasks") or []) + len(active.get("mv_tasks") or [])
        active_jobs = len(active.get("jobs") or [])
        active_total = active_tasks + active_jobs
        db_readable = bool(active.get("ok"))

        with self._lock:
            st = self._status_locked()
            downloaded_ready = self._downloaded_ready(self._state or {})
            manifest = (self._state or {}).get("manifest") if isinstance((self._state or {}).get("manifest"), dict) else (self._manifest or {})
            asset_total = 0
            if isinstance(manifest, dict):
                platform_assets = manifest.get("assets", {}).get(PLATFORM, {})
                for name in ("app", "updater"):
                    asset = platform_assets.get(name)
                    if asset:
                        asset_total += int(asset.get("size") or 0)

        free_bytes = None
        disk_ok = False
        required_bytes = asset_total + 64 * 1024 * 1024
        if app_exe and app_exe.parent.exists():
            try:
                free_bytes = int(shutil.disk_usage(app_exe.parent).free)
                disk_ok = free_bytes >= required_bytes
            except OSError:
                disk_ok = False

        checks = {
            "platform_supported": platform_ok,
            "desktop_build": desktop_ok,
            "target_exe_name": target_name_ok,
            "target_writable": target_writable,
            "disk_space": disk_ok,
            "database_present": db_present,
            "database_readable": db_readable,
            "update_ready": downloaded_ready,
            "source_configured": bool(resolve_update_config(settings).manifest_url),
            "signature_configured": bool(resolve_update_config(settings).public_key),
        }
        reasons = []
        for key in REQUIRED_READINESS_CHECKS:
            if not checks.get(key):
                code, message = _CHECK_MESSAGES[key]
                if key == "database_readable" and active.get("error"):
                    message = f"无法检查当前活动任务状态：{active['error']}"
                reasons.append({"code": code, "message": message, "check": key})
        ready_to_install = all(bool(checks.get(k)) for k in REQUIRED_READINESS_CHECKS)
        has_active = active_total > 0
        ready = ready_to_install and not has_active
        return {
            "ready": ready,
            "ready_to_install": ready_to_install,
            "requires_force_confirmation": has_active,
            "active_tasks": active_tasks,
            "active_jobs": active_jobs,
            "active_total": active_total,
            "has_active_tasks": has_active,
            "active_items": (active.get("items") or [])[:20],
            "checks": checks,
            "reasons": reasons,
            "disk_free_bytes": free_bytes,
            "disk_required_bytes": required_bytes,
            "current_version": get_app_version(),
            "target_version": st.get("latest_version"),
            "state": st.get("state"),
            "message": "准备就绪，可以安装更新" if ready else (
                f"还有 {active_total} 个任务正在运行或排队，请等待任务完成后再更新" if ready_to_install and has_active else
                (reasons[0]["message"] if reasons else "当前无法安装更新")
            ),
        }

    # ------------------------------------------------------------------ 安装
    def _cleanup_old_backups(self, keep: int = 3, keep_run_id: str | None = None) -> None:
        root = paths.backups_dir()
        try:
            entries = [p for p in root.iterdir() if p.is_dir()]
        except OSError:
            return
        entries.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        kept = 0
        for entry in entries:
            if keep_run_id and entry.name == keep_run_id:
                continue
            kept += 1
            if kept > keep:
                shutil.rmtree(entry, ignore_errors=True)

    def install(self, payload: dict | None = None) -> dict:
        payload = payload or {}
        if payload.get("confirmed") is not True:
            raise UpdateError("update_confirm_required", "安装更新需要用户明确确认", 400)
        force = bool(payload.get("force"))
        confirm_interrupt = bool(payload.get("confirm_interrupt"))

        with self._lock:
            self._sync_from_disk_if_newer()
            st = copy.deepcopy(self._state or _default_state())
            cur = st.get("state")
            if cur in BUSY_STATES:
                raise UpdateError("update_busy", "更新任务正在进行中，请稍后再试", 409)
            if cur != STATE_READY:
                raise UpdateError("update_not_ready", "更新包尚未下载并校验完成，不能安装", 409)

            readiness = self.readiness()
            if not readiness["ready_to_install"]:
                reason = readiness["reasons"][0] if readiness["reasons"] else {
                    "code": "update_not_ready",
                    "message": "当前环境不满足安装条件",
                }
                raise UpdateError(
                    reason["code"],
                    reason["message"],
                    409,
                    checks=readiness["checks"],
                    reasons=readiness["reasons"],
                )
            if readiness["has_active_tasks"] and not (force and confirm_interrupt):
                raise UpdateError(
                    "update_active_tasks",
                    f"还有 {readiness['active_total']} 个任务正在运行或排队，请等待任务完成后再更新",
                    409,
                    active_tasks=readiness["active_tasks"],
                    active_jobs=readiness["active_jobs"],
                    active_total=readiness["active_total"],
                    requires_force_confirmation=True,
                )
            manifest = st.get("manifest") if isinstance(st.get("manifest"), dict) else self._manifest
            if not isinstance(manifest, dict):
                raise UpdateError("update_not_ready", "缺少已校验的更新清单", 409)
            downloaded = st.get("downloaded") or {}
            platform_assets = manifest.get("assets", {}).get(PLATFORM, {})
            app_asset = platform_assets.get("app")
            updater_asset = platform_assets.get("updater")
            if not app_asset or not updater_asset:
                raise UpdateError("invalid_manifest", "更新清单缺少 app 或 updater 资产", 502)
            if "app" not in downloaded or "updater" not in downloaded:
                raise UpdateError("update_not_ready", "下载文件记录不完整，请重新下载", 409)
            app_source = Path(downloaded["app"].get("path") or "")
            updater_source = Path(downloaded["updater"].get("path") or "")

            target_exe = paths.current_app_exe()
            if target_exe is None:
                raise UpdateError("update_not_desktop_build", "当前不是打包后的桌面程序", 409)
            db_path = paths.database_path()
            if db_path is None or not db_path.is_file():
                raise UpdateError("update_database_missing", "未找到 SQLite 数据库文件", 409)

            version = manifest["version"]
            run_id = uuid.uuid4().hex[:16]
            backup_dir = paths.backups_dir() / run_id
            backup_exe = backup_dir / "DirectorLab.exe.bak"
            log_file = backup_dir / "updater.log"

            self._state = {
                **st,
                "state": STATE_PREPARING,
                "phase": "PREPARE",
                "message": "正在准备安装更新…",
                "run_id": run_id,
                "target_version": version,
                "error_code": None,
                "error_message": None,
                "recovery_needed": False,
            }
            self._persist()
            staged_path: Path | None = None
            try:
                downloader.verify_file(
                    app_source,
                    expected_size=int(app_asset["size"]),
                    expected_sha256=app_asset["sha256"],
                )
                downloader.verify_file(
                    updater_source,
                    expected_size=int(updater_asset["size"]),
                    expected_sha256=updater_asset["sha256"],
                )
                backup_dir.mkdir(parents=True, exist_ok=True)
                db_backup_meta = database_backup.create_database_backup(
                    db_path,
                    backup_dir,
                    app_version=get_app_version(),
                    run_id=run_id,
                )
                staged_path = installer.copy_staged_exe(
                    app_source,
                    target_exe,
                    run_id,
                    expected_size=int(app_asset["size"]),
                    expected_sha256=app_asset["sha256"],
                )
                updater_path = installer.install_updater_binary(
                    updater_source,
                    version=version,
                    expected_size=int(updater_asset["size"]),
                    expected_sha256=updater_asset["sha256"],
                )
                args = installer.build_updater_args(
                    parent_pid=os.getpid(),
                    target_exe=target_exe,
                    staged_exe=staged_path,
                    backup_exe=backup_exe,
                    expected_version=version,
                    expected_sha256=app_asset["sha256"],
                    expected_size=int(app_asset["size"]),
                    run_id=run_id,
                    database_backup=Path(db_backup_meta["backup_path"]),
                    database_path=db_path,
                    state_file=self._state_path(),
                    log_file=log_file,
                    startup_status_file=paths.startup_status_file(),
                    updater_version=updater_asset.get("version") or installer.UPDATER_VERSION,
                )
                self._state = {
                    **self._state,
                    "state": STATE_INSTALLING,
                    "phase": "LAUNCH_UPDATER",
                    "message": "正在启动更新器，应用即将退出并重新启动…",
                    "staged_exe": str(staged_path),
                    "target_exe": str(target_exe),
                    "backup_exe": str(backup_exe),
                    "database_backup": db_backup_meta["backup_path"],
                    "log_file": str(log_file),
                    "run_id": run_id,
                }
                self._persist()
                self._cleanup_old_backups(keep=3, keep_run_id=run_id)
                updater_pid = installer.launch_updater([str(updater_path), *args])
                self._state["updater_pid"] = updater_pid
                self._persist()
            except Exception as exc:  # noqa: BLE001
                err = exc if isinstance(exc, UpdateError) else UpdateError(
                    "update_prepare_failed", f"准备安装失败：{exc}", 500
                )
                try:
                    if staged_path and staged_path.exists():
                        staged_path.unlink()
                except OSError:
                    pass
                self._state = {
                    **st,
                    "state": STATE_READY,
                    "phase": "READY",
                    "message": f"安装准备失败：{err.message}",
                    "error_code": err.code,
                    "error_message": err.message,
                    "run_id": None,
                    "updated_at": _now_iso(),
                }
                self._persist()
                raise err

        try:
            from app import desktop_runtime

            desktop_runtime.request_shutdown_after(1.0)
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": True,
            "state": STATE_INSTALLING,
            "run_id": run_id,
            "target_version": version,
            "message": "更新器已启动，应用即将退出并重新启动",
            "log_file": str(log_file),
            "backup_exe": str(backup_exe),
            "database_backup": db_backup_meta["backup_path"],
        }


_manager: UpdateManager | None = None
_manager_lock = threading.Lock()


def get_manager() -> UpdateManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = UpdateManager()
        return _manager


def reset_manager() -> None:
    """测试用：丢弃进程内单例。"""
    global _manager
    with _manager_lock:
        _manager = None
