"""更新管理器状态机测试：检查 → 下载 → 就绪 → 安装准备 / 取消 / 活动任务保护。"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy.orm import sessionmaker

from app.core import database as database_mod
from app.core.config import Settings
from app.services.update import installer, manager as manager_mod, paths
from app.services.update import downloader, release_config
from app.services.update.errors import UpdateError
from app.services.update.manifest import validate_manifest
from app.services.update.manager import UpdateManager
from app.core.database import make_engine

MANIFEST_URL = "https://downloads.example.com/director-lab/latest.json"


def _make_keypair():
    key = Ed25519PrivateKey.generate()
    pub = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return key, base64.b64encode(pub).decode("ascii")


def _manifest(version: str, app_bytes: bytes, updater_bytes: bytes):
    seed = {
        "schema_version": 1,
        "product": "director-lab",
        "channel": "stable",
        "version": version,
        "display_name": f"Director-Lab {version}",
        "published_at": "2026-12-21T10:00:00Z",
        "min_updater_version": "1.0.0",
        "force_update": False,
        "release_notes": ["优化连续集工作流", "改进资产管理"],
        "assets": {
            "windows-x64": {
                "app": {
                    "file_name": "DirectorLab.exe",
                    "download_url": f"https://downloads.example.com/director-lab/v{version}/DirectorLab.exe",
                    "size": len(app_bytes),
                    "sha256": hashlib.sha256(app_bytes).hexdigest(),
                },
                "updater": {
                    "file_name": "DirectorLabUpdater.exe",
                    "version": "1.0.0",
                    "download_url": f"https://downloads.example.com/director-lab/v{version}/DirectorLabUpdater.exe",
                    "size": len(updater_bytes),
                    "sha256": hashlib.sha256(updater_bytes).hexdigest(),
                },
            }
        },
    }
    from app.core.version import get_app_version

    return validate_manifest(
        seed,
        current_version=get_app_version(),
        manifest_url=MANIFEST_URL,
        updater_version="1.0.0",
    )


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.update_root = tmp_path / "update"
        self.localappdata = tmp_path / "localappdata"
        self.db_path = tmp_path / "data" / "director_lab.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = make_engine(f"sqlite:///{self.db_path.as_posix()}")
        from app.models import Base

        Base.metadata.create_all(self.engine)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)")
            conn.execute("INSERT INTO alembic_version VALUES ('testrev')")
            conn.commit()
        finally:
            conn.close()
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        monkeypatch.setattr(database_mod, "SessionLocal", self.SessionLocal)
        monkeypatch.setattr(database_mod, "engine", self.engine)

        monkeypatch.setattr(paths, "update_root", lambda: self.update_root)
        monkeypatch.setattr(paths, "local_appdata_dir", lambda: self.localappdata)
        monkeypatch.setattr(paths, "platform_tag", lambda: "windows-x64")

        self.target_dir = tmp_path / "app"
        self.target_dir.mkdir(parents=True)
        self.target_exe = self.target_dir / "DirectorLab.exe"
        self.old_bytes = b"old-directorlab-exe"
        self.target_exe.write_bytes(self.old_bytes)
        monkeypatch.setenv("DLAB_UPDATE_APP_PATH", str(self.target_exe))

        self.app_bytes = b"new-directorlab-exe-" * 20
        self.updater_bytes = b"new-updater-exe-" * 10
        _, pub = _make_keypair()
        self.settings = Settings(
            data_dir=tmp_path / "data",
            database_url=f"sqlite:///{self.db_path.as_posix()}",
            update_manifest_url=MANIFEST_URL,
            update_public_key=pub,
            update_trusted_hosts="",
            update_check_timeout_seconds=1.0,
            update_download_timeout_seconds=1.0,
            update_max_download_bytes=10 * 1024 * 1024,
        )
        monkeypatch.setattr(manager_mod, "get_settings", lambda: self.settings)
        monkeypatch.setattr(paths, "get_settings", lambda: self.settings)
        monkeypatch.setattr(release_config, "get_settings", lambda: self.settings)
        # 与仓库随包 release_config.json 隔离：测试用 Settings 显式配置更新源
        monkeypatch.setattr(release_config, "load_bundled_release_config", lambda: {})

        self.manifest = _manifest("1.2.0", self.app_bytes, self.updater_bytes)
        monkeypatch.setattr(
            downloader, "fetch_and_verify_manifest",
            lambda *a, **k: copy.deepcopy(self.manifest),
        )
        self._install_fake_download()

        self.launched: list[list[str]] = []
        self.shutdown_delays: list[float] = []
        monkeypatch.setattr(
            installer, "launch_updater",
            lambda args: (self.launched.append(list(args)) or 4321),
        )
        from app import desktop_runtime

        monkeypatch.setattr(
            desktop_runtime, "request_shutdown_after",
            lambda delay=1.0: self.shutdown_delays.append(delay),
        )
        self.manager = UpdateManager()

    def _install_fake_download(self):
        def fake_download(url, dest, *, expected_size, expected_sha256, progress_cb=None,
                          cancel_event=None, **kwargs):
            data = self.updater_bytes if "Updater" in Path(dest).name else self.app_bytes
            dest = Path(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if cancel_event is not None and cancel_event.is_set():
                raise UpdateError("update_canceled", "下载已取消", 409)
            part = dest.with_name(dest.name + ".part")
            part.write_bytes(data[: max(1, len(data) // 2)])
            if progress_cb:
                progress_cb(len(data) // 2)
            if cancel_event is not None and cancel_event.is_set():
                part.unlink(missing_ok=True)
                raise UpdateError("update_canceled", "下载已取消", 409)
            part.write_bytes(data)
            if progress_cb:
                progress_cb(len(data))
            os.replace(part, dest)
            return dest

        self.fake_download = fake_download
        self.monkeypatch.setattr(downloader, "download_file", fake_download)

    def wait_state(self, expected: str, timeout: float = 3.0) -> dict:
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            last = self.manager.status()
            if last.get("state") == expected:
                return last
            time.sleep(0.02)
        raise AssertionError(f"等待状态 {expected} 超时，当前 {last.get('state')}: {last.get('message')}")

    def prepare_ready(self):
        self.manager.check()
        self.manager.start_download()
        self.wait_state("ready_to_install")
        return self.manager.status()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


# ---------------------------------------------------------------------------
def test_check_available_up_to_date_and_unconfigured(env):
    from app.core.version import get_app_version

    current = get_app_version()
    result = env.manager.check()
    assert result["has_update"] is True
    assert result["latest_version"] == "1.2.0"
    assert result["state"] == "available"
    assert result["release_notes"] == ["优化连续集工作流", "改进资产管理"]
    assert result["history"][0]["version"] == "1.2.0"
    assert env.manager.info()["state"] == "available"
    assert env.manager.info()["current_version"] == current
    assert paths.state_file().is_file()
    assert paths.history_file().is_file()

    # 已是最新版本
    env.manifest = _manifest(current, env.app_bytes, env.updater_bytes)
    env.manager = UpdateManager()
    result2 = env.manager.check()
    assert result2["has_update"] is False
    assert result2["state"] == "up_to_date"
    assert result2["latest_version"] == current

    # 未配置更新源：明确报错，不能误报“已是最新”
    env.settings.update_manifest_url = ""
    env.manager = UpdateManager()
    with pytest.raises(UpdateError) as e:
        env.manager.check()
    assert e.value.code == "update_source_not_configured"
    st = env.manager.status()
    assert st["state"] == "failed"
    assert st["error_code"] == "update_source_not_configured"
    assert st["error_message"]

    # 未配置公钥
    env.settings.update_manifest_url = MANIFEST_URL
    env.settings.update_public_key = ""
    env.manager = UpdateManager()
    with pytest.raises(UpdateError) as e:
        env.manager.check()
    assert e.value.code == "update_public_key_not_configured"


def test_full_download_install_preparation(env):
    env.prepare_ready()
    st = env.manager.status()
    assert st["state"] == "ready_to_install"
    assert st["progress"] == 100.0
    assert st["downloaded_bytes"] == st["total_bytes"] == len(env.app_bytes) + len(env.updater_bytes)
    assert st["downloaded"]["app"]["ready"] is True
    for name in ("app", "updater"):
        p = Path(env.manager._state["downloaded"][name]["path"])
        assert p.is_file()
        assert not p.with_name(p.name + ".part").exists()

    readiness = env.manager.readiness()
    assert readiness["ready"] is True, readiness["reasons"]
    assert readiness["ready_to_install"] is True
    assert readiness["has_active_tasks"] is False
    assert readiness["checks"]["platform_supported"] is True
    assert readiness["checks"]["update_ready"] is True

    with pytest.raises(UpdateError) as e:
        env.manager.install({})
    assert e.value.code == "update_confirm_required"

    result = env.manager.install({"confirmed": True})
    assert result["ok"] is True
    assert result["state"] == "installing"
    assert result["target_version"] == "1.2.0"
    assert env.shutdown_delays == [1.0]
    assert len(env.launched) == 1
    argv = env.launched[0]
    updater_exe = Path(argv[0])
    assert updater_exe.is_file()
    assert updater_exe.read_bytes() == env.updater_bytes
    assert str(env.localappdata) in str(updater_exe)
    assert "Updater" in updater_exe.parts
    assert "1.2.0" in updater_exe.parts

    flags = {}
    rest = argv[1:]
    assert len(rest) % 2 == 0
    for i in range(0, len(rest), 2):
        flags[rest[i]] = rest[i + 1]
    run_id = flags["--run-id"]
    assert run_id == result["run_id"]
    assert flags["--parent-pid"] == str(os.getpid())
    assert flags["--target-exe"] == str(env.target_exe.resolve())
    staged = Path(flags["--staged-exe"])
    assert staged.parent == env.target_exe.resolve().parent
    assert staged.name == f".DirectorLab.exe.{run_id}.staged"
    assert staged.read_bytes() == env.app_bytes
    assert flags["--expected-version"] == "1.2.0"
    assert flags["--expected-sha256"] == hashlib.sha256(env.app_bytes).hexdigest()
    assert flags["--expected-size"] == str(len(env.app_bytes))
    assert env.old_bytes == env.target_exe.read_bytes()  # 主程序尚未被替换，只做暂存

    db_backup = Path(flags["--database-backup"])
    assert db_backup.is_file()
    assert flags["--database-path"] == str(env.db_path)
    assert paths.state_file().is_file()
    persisted = json.loads(paths.state_file().read_text(encoding="utf-8"))
    assert persisted["state"] == "installing"
    assert persisted["run_id"] == run_id

    # 由更新器拉起的正常新版本启动：不标记 interrupted
    env.manager.on_app_started(run_id=run_id)
    assert env.manager.status()["state"] == "installing"
    assert env.manager.status()["recovery_needed"] is False

    # 更新器写入成功状态后，旧后端若还活着也能从磁盘读到最终状态
    persisted["state"] = "succeeded"
    persisted["phase"] = "SUCCESS"
    persisted["message"] = "已成功更新到 1.2.0"
    paths.atomic_write_json(paths.state_file(), persisted)
    old_mtime = env.manager._disk_mtime or 0
    os.utime(paths.state_file(), (old_mtime + 5, old_mtime + 5))
    assert env.manager.status()["state"] == "succeeded"


def test_active_tasks_block_install_and_force_requires_confirmation(env):
    from app.models import Task

    env.prepare_ready()
    session = env.SessionLocal()
    try:
        session.add(Task(id="tsk_active", task_type="parse", title="正在解析剧本", status="queued", progress=0))
        session.commit()
    finally:
        session.close()

    readiness = env.manager.readiness()
    assert readiness["has_active_tasks"] is True
    assert readiness["active_tasks"] == 1
    assert readiness["ready_to_install"] is True
    assert readiness["ready"] is False
    assert readiness["requires_force_confirmation"] is True
    assert readiness["active_items"][0]["id"] == "tsk_active"

    with pytest.raises(UpdateError) as e:
        env.manager.install({"confirmed": True})
    assert e.value.code == "update_active_tasks"
    assert e.value.extra["active_tasks"] == 1

    with pytest.raises(UpdateError) as e:
        env.manager.install({"confirmed": True, "force": True})
    assert e.value.code == "update_active_tasks"

    result = env.manager.install({"confirmed": True, "force": True, "confirm_interrupt": True})
    assert result["ok"] is True
    assert len(env.launched) == 1

    # 任务完成后 ready 恢复（用新 manager 避免已安装状态干扰）
    session = env.SessionLocal()
    try:
        session.query(Task).update({"status": "completed"})
        session.commit()
    finally:
        session.close()
    assert env.manager.readiness()["has_active_tasks"] is False


def test_cancel_download_cleans_part_and_marks_canceled(env):
    import threading

    gate = threading.Event()
    original = downloader.download_file

    def slow_download(url, dest, *, expected_size, expected_sha256, progress_cb=None,
                      cancel_event=None, **kwargs):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(b"partial")
        gate.set()
        deadline = time.time() + 3
        while time.time() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                part.unlink(missing_ok=True)
                raise UpdateError("update_canceled", "下载已取消", 409)
            time.sleep(0.01)
        return original(url, dest, expected_size=expected_size,
                        expected_sha256=expected_sha256, progress_cb=progress_cb,
                        cancel_event=cancel_event, **kwargs)

    env.monkeypatch.setattr(downloader, "download_file", slow_download)
    env.manager.check()
    env.manager.start_download()
    assert gate.wait(2.0)
    resp = env.manager.cancel_download()
    assert resp["cancel_requested"] is True
    env.wait_state("canceled")
    st = env.manager.status()
    assert st["state"] == "canceled"
    assert st["progress"] == 0.0
    with pytest.raises(UpdateError) as e:
        env.manager.cancel_download()
    assert e.value.code == "update_not_downloading"
    # 取消后可以重新下载
    env.monkeypatch.setattr(downloader, "download_file", env.fake_download)
    env.manager.start_download()
    env.wait_state("ready_to_install")


def test_user_data_directories_are_never_touched_by_update_prepare(env):
    # 用户数据保护：projects / media / runtime_settings 在安装准备期间不得被改写或删除
    user_data = env.tmp_path / "data"
    sentinels = {
        user_data / "projects" / "p1.json": '{"project":1}',
        user_data / "media" / "img.png": "PNGDATA",
        user_data / "runtime_settings.json": '{"comfyui_base_url":"http://x"}',
    }
    for path, content in sentinels.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    env.prepare_ready()
    env.manager.install({"confirmed": True})
    for path, content in sentinels.items():
        assert path.is_file()
        assert path.read_text(encoding="utf-8") == content

    # 只允许在 data/update 下创建更新相关文件
    assert paths.update_root().exists()
    assert (paths.update_root() / "backups").exists()
    for path in sentinels:
        assert paths.update_root() not in path.parents


def test_readiness_reports_unwritable_target_dir(env, monkeypatch):
    env.prepare_ready()
    import app.services.update.manager as mgr_mod

    monkeypatch.setattr(mgr_mod, "_dir_writable", lambda path: False)
    readiness = env.manager.readiness()
    assert readiness["checks"]["target_writable"] is False
    assert readiness["ready_to_install"] is False
    assert any(r["code"] == "update_target_not_writable" for r in readiness["reasons"])
    with pytest.raises(UpdateError) as e:
        env.manager.install({"confirmed": True})
    assert e.value.code == "update_target_not_writable"
    # 安装准备失败后回到 ready_to_install，保留已下载文件供手动更新/重试
    assert env.manager.status()["state"] == "ready_to_install"
    assert env.manager.status()["downloaded"]["app"]["ready"] is True


def test_check_network_error_is_failed_not_up_to_date(env, monkeypatch):
    def fail(*args, **kwargs):
        raise UpdateError("update_network_error", "无法连接更新服务器，请检查网络后重试", 502)

    monkeypatch.setattr(downloader, "fetch_and_verify_manifest", fail)
    with pytest.raises(UpdateError) as e:
        env.manager.check()
    assert e.value.code == "update_network_error"
    st = env.manager.status()
    assert st["state"] == "failed"
    assert st["error_code"] == "update_network_error"
    assert st["latest_version"] is None


def test_readiness_reports_platform_and_permission_failures(env):
    env.monkeypatch.setattr(paths, "platform_tag", lambda: "linux")
    readiness = env.manager.readiness()
    assert readiness["checks"]["platform_supported"] is False
    assert any(r["code"] == "update_platform_unsupported" for r in readiness["reasons"])
    assert readiness["ready_to_install"] is False

    env.monkeypatch.setattr(paths, "platform_tag", lambda: "windows-x64")
    env.monkeypatch.setenv("DLAB_UPDATE_APP_PATH", str(env.target_dir / "Other.exe"))
    readiness2 = env.manager.readiness()
    assert readiness2["checks"]["target_exe_name"] is False
    assert any(r["code"] == "update_unsupported_exe" for r in readiness2["reasons"])


def test_interrupted_updater_recovery_and_download_interrupted(env):
    # 模拟更新器异常退出后旧版本启动：识别现场并提示恢复
    paths.atomic_write_json(
        paths.state_file(),
        {
            "state": "installing",
            "phase": "REPLACE_EXE",
            "run_id": "old-run-id",
            "backup_exe": str(env.update_root / "backups" / "old-run-id" / "DirectorLab.exe.bak"),
            "database_backup": str(env.update_root / "backups" / "old-run-id" / "director_lab_x.sqlite"),
            "message": "正在替换主程序",
        },
    )
    mgr = UpdateManager()
    mgr.on_app_started(run_id=None)
    st = mgr.status()
    assert st["state"] == "failed"
    assert st["error_code"] == "update_interrupted"
    assert st["recovery_needed"] is True
    assert "备份" in st["message"]

    # 下载阶段崩溃：下次启动复位为失败并提示重新检查
    paths.atomic_write_json(
        paths.state_file(),
        {"state": "downloading", "phase": "DOWNLOAD", "message": "正在下载"},
    )
    mgr2 = UpdateManager()
    mgr2.on_app_started(run_id=None)
    st2 = mgr2.status()
    assert st2["state"] == "failed"
    assert st2["error_code"] == "update_download_interrupted"


def test_install_requires_ready_state_and_blocks_busy(env):
    with pytest.raises(UpdateError) as e:
        env.manager.install({"confirmed": True})
    assert e.value.code == "update_not_ready"

    env.manager.check()
    env.manager._state["state"] = "downloading"
    with pytest.raises(UpdateError) as e:
        env.manager.check()
    assert e.value.code == "update_busy"
    with pytest.raises(UpdateError) as e:
        env.manager.install({"confirmed": True})
    assert e.value.code == "update_busy"
