"""独立更新器状态机测试（Windows API 用 FakeOps 替身，文件/数据库走真实临时目录）。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from updater import directorlab_updater as updater

NEW_PID = 9001
RESTART_PID = 8001
PARENT_PID = 7001


@pytest.fixture(autouse=True)
def _no_windows_dialog(monkeypatch):
    """Windows 上失败路径会调用 MessageBoxW（模态阻塞）；测试里用环境变量关闭弹窗。"""
    monkeypatch.setenv("DLAB_UPDATER_NO_DIALOG", "1")


def _make_db(path: Path, value: str = "旧数据"):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("CREATE TABLE task (id VARCHAR(32) PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO alembic_version VALUES ('rev1')")
        conn.execute("INSERT INTO task VALUES ('tsk_1', ?)", (value,))
        conn.commit()
    finally:
        conn.close()


def _read_task(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute("SELECT title FROM task WHERE id='tsk_1'").fetchone()[0]
    finally:
        conn.close()


class FakeOps:
    def __init__(self, *, target: Path, run_id: str, expected_version: str, startup_file: Path,
                 handshake: bool = True, healthy: bool = True, parent_alive: bool = False,
                 image: str | None = None, stop_fails: bool = False):
        self.target = target
        self.run_id = run_id
        self.expected_version = expected_version
        self.startup_file = startup_file
        self.handshake = handshake
        self.healthy = healthy
        self.stop_fails = stop_fails
        self.alive = {PARENT_PID: parent_alive}
        self.image = image if image is not None else str(target)
        self.started: list[tuple[Path, list[str]]] = []
        self.restarted: list[int] = []
        self.stopped: list[int] = []
        self.replaced: list[tuple[str, str]] = []

    def platform_supported(self):
        return True

    def pid_alive(self, pid):
        return bool(self.alive.get(int(pid), False))

    def process_image_path(self, pid):
        return self.image

    def replace_file(self, staged, target):
        self.replaced.append((str(staged), str(target)))
        os.replace(Path(staged), Path(target))

    def start_process(self, exe, extra_args):
        exe = Path(exe)
        self.started.append((exe, list(extra_args)))
        if extra_args and extra_args[0] == "--update-run-id":
            self.alive[NEW_PID] = True
            if self.handshake:
                updater.atomic_write_json(
                    self.startup_file,
                    {
                        "run_id": extra_args[1],
                        "pid": NEW_PID,
                        "version": self.expected_version,
                        "port": 8765,
                        "status": "started",
                    },
                )
            return NEW_PID
        self.restarted.append(RESTART_PID)
        self.alive[RESTART_PID] = True
        return RESTART_PID

    def stop_process(self, pid, timeout=10.0):
        if self.stop_fails:
            raise OSError("cannot terminate")
        self.stopped.append(int(pid))
        self.alive[int(pid)] = False

    def check_health(self, port):
        return self.healthy

    def sleep(self, seconds):
        time.sleep(min(seconds, 0.01))

    def now(self):
        return time.time()


class ArgsBundle:
    pass


def make_args(tmp_path: Path, *, run_id="run1", old=b"old-exe-bytes", new=b"new-exe-bytes" * 3,
              parent_timeout=0.3, startup_timeout=0.4):
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    target = app_dir / "DirectorLab.exe"
    target.write_bytes(old)
    staged = app_dir / f".DirectorLab.exe.{run_id}.staged"
    staged.write_bytes(new)
    backup = tmp_path / "backups" / run_id / "DirectorLab.exe.bak"
    update_dir = tmp_path / "update"
    state_file = update_dir / "update-state.json"
    startup_file = update_dir / "startup-status.json"
    log_file = tmp_path / "backups" / run_id / "updater.log"

    db_path = tmp_path / "data" / "director_lab.db"
    _make_db(db_path, "旧数据")
    db_backup = tmp_path / "backups" / run_id / "director_lab_ts.sqlite"
    db_backup.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(db_backup))
    try:
        conn.backup(dst)
    finally:
        dst.close()
        conn.close()
    # 模拟新版本迁移改库 + 留下 WAL/SHM
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE task SET title='新版迁移后的数据'")
    conn.commit()
    conn.close()
    Path(str(db_path) + "-wal").write_bytes(b"wal")
    Path(str(db_path) + "-shm").write_bytes(b"shm")

    # 后端已写入的 installing 状态（更新器必须保留其它字段）
    updater.atomic_write_json(state_file, {
        "state": "installing",
        "phase": "LAUNCH_UPDATER",
        "run_id": run_id,
        "manifest": {"version": "1.2.0"},
        "downloaded": {"app": {"file_name": "DirectorLab.exe"}},
    })

    argv = [
        "--parent-pid", str(PARENT_PID),
        "--target-exe", str(target),
        "--staged-exe", str(staged),
        "--backup-exe", str(backup),
        "--expected-version", "1.2.0",
        "--expected-sha256", updater.sha256_file(staged),
        "--expected-size", str(len(new)),
        "--run-id", run_id,
        "--database-backup", str(db_backup),
        "--database-path", str(db_path),
        "--state-file", str(state_file),
        "--log-file", str(log_file),
        "--startup-status-file", str(startup_file),
        "--parent-timeout", str(parent_timeout),
        "--startup-timeout", str(startup_timeout),
    ]
    args = updater._apply_defaults(updater.build_parser().parse_args(argv))
    b = ArgsBundle()
    b.args = args
    b.target = target
    b.staged = staged
    b.backup = backup
    b.state_file = state_file
    b.startup_file = startup_file
    b.log_file = log_file
    b.db_path = db_path
    b.db_backup = db_backup
    b.old = old
    b.new = new
    b.run_id = run_id
    return b


def _state(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _run(bundle, ops):
    logger = updater.UpdaterLogger(bundle.log_file)
    return updater.run_update(bundle.args, ops=ops, logger=logger)


def test_updater_success_replaces_and_handshake(tmp_path):
    bundle = make_args(tmp_path)
    ops = FakeOps(target=bundle.target, run_id=bundle.run_id, expected_version="1.2.0",
                  startup_file=bundle.startup_file)
    code = _run(bundle, ops)
    assert code == 0
    assert bundle.target.read_bytes() == bundle.new
    assert bundle.backup.read_bytes() == bundle.old
    assert not bundle.staged.exists()
    assert ops.stopped == []
    assert ops.started and ops.started[0][0] == bundle.target
    assert ops.started[0][1] == ["--update-run-id", bundle.run_id]
    st = _state(bundle.state_file)
    assert st["state"] == "succeeded"
    assert st["phase"] == "SUCCESS"
    assert st["manifest"]["version"] == "1.2.0"  # 保留后端写入的字段
    assert _read_task(bundle.db_path) == "新版迁移后的数据"  # 成功更新不回滚数据库
    log = bundle.log_file.read_text(encoding="utf-8")
    assert "WAIT_HEALTHY" in log and "SUCCESS" in log


def test_updater_waits_for_parent_timeout_without_killing(tmp_path):
    bundle = make_args(tmp_path, parent_timeout=0.2)
    ops = FakeOps(target=bundle.target, run_id=bundle.run_id, expected_version="1.2.0",
                  startup_file=bundle.startup_file, parent_alive=True)
    code = _run(bundle, ops)
    assert code == 1
    assert bundle.target.read_bytes() == bundle.old
    assert ops.replaced == []
    st = _state(bundle.state_file)
    assert st["state"] == "failed"
    assert st["error_code"] == "parent_still_running"
    assert st["phase"] == "WAIT_OLD_PROCESS"


def test_updater_rejects_target_path_mismatch(tmp_path):
    bundle = make_args(tmp_path)
    ops = FakeOps(target=bundle.target, run_id=bundle.run_id, expected_version="1.2.0",
                  startup_file=bundle.startup_file, parent_alive=True,
                  image=str(tmp_path / "other" / "DirectorLab.exe"))
    code = _run(bundle, ops)
    assert code == 1
    assert _state(bundle.state_file)["error_code"] == "target_mismatch"
    assert bundle.target.read_bytes() == bundle.old
    assert ops.replaced == []


def test_updater_rolls_back_exe_and_database_on_startup_failure(tmp_path):
    bundle = make_args(tmp_path, startup_timeout=0.3)
    ops = FakeOps(target=bundle.target, run_id=bundle.run_id, expected_version="1.2.0",
                  startup_file=bundle.startup_file, handshake=True, healthy=False)
    code = _run(bundle, ops)
    assert code == 2
    assert bundle.target.read_bytes() == bundle.old
    assert bundle.backup.read_bytes() == bundle.old
    assert NEW_PID in ops.stopped
    assert ops.restarted == [RESTART_PID]
    assert _read_task(bundle.db_path) == "旧数据"
    assert not Path(str(bundle.db_path) + "-wal").exists()
    assert not Path(str(bundle.db_path) + "-shm").exists()
    st = _state(bundle.state_file)
    assert st["state"] == "rolled_back"
    assert st["phase"] == "ROLLBACK_SUCCESS"
    assert st["rolled_back"] is True
    assert st["error_code"] == "startup_failed"
    assert st["failed_phase"] == "WAIT_HEALTHY"


def test_updater_fails_fast_when_new_version_reports_failed_handshake(tmp_path):
    """新版 Alembic 迁移失败写出 failed 握手时，更新器必须立即回滚而不是等超时。"""
    bundle = make_args(tmp_path, startup_timeout=5.0)

    class FailedHandshakeOps(FakeOps):
        def start_process(self, exe, extra_args):
            pid = super().start_process(exe, extra_args)
            if extra_args and extra_args[0] == "--update-run-id":
                updater.atomic_write_json(self.startup_file, {
                    "run_id": extra_args[1], "pid": pid, "version": self.expected_version,
                    "port": 8765, "status": "failed", "error": "数据库迁移失败：boom",
                })
            return pid

    ops = FailedHandshakeOps(target=bundle.target, run_id=bundle.run_id, expected_version="1.2.0",
                             startup_file=bundle.startup_file, handshake=False)
    started = time.time()
    code = _run(bundle, ops)
    elapsed = time.time() - started
    assert code == 2
    assert elapsed < 2.0
    assert bundle.target.read_bytes() == bundle.old
    assert _read_task(bundle.db_path) == "旧数据"
    st = _state(bundle.state_file)
    assert st["state"] == "rolled_back"
    log = bundle.log_file.read_text(encoding="utf-8")
    assert "数据库迁移失败：boom" in log


def test_updater_rolls_back_when_no_handshake(tmp_path):
    bundle = make_args(tmp_path, startup_timeout=0.3)
    ops = FakeOps(target=bundle.target, run_id=bundle.run_id, expected_version="1.2.0",
                  startup_file=bundle.startup_file, handshake=False, healthy=True)
    code = _run(bundle, ops)
    assert code == 2
    assert bundle.target.read_bytes() == bundle.old
    assert _read_task(bundle.db_path) == "旧数据"
    assert _state(bundle.state_file)["state"] == "rolled_back"


def test_updater_rollback_failure_keeps_backup_and_marks_state(tmp_path):
    bundle = make_args(tmp_path, startup_timeout=0.3)
    ops = FakeOps(target=bundle.target, run_id=bundle.run_id, expected_version="1.2.0",
                  startup_file=bundle.startup_file, handshake=False, stop_fails=True)
    code = _run(bundle, ops)
    assert code == 3
    assert bundle.backup.read_bytes() == bundle.old
    st = _state(bundle.state_file)
    assert st["state"] == "rollback_failed"
    assert st["phase"] == "ROLLBACK_FAILED"
    assert st["backup_exe"] == str(bundle.backup)
    assert st["database_backup"] == str(bundle.db_backup)
    assert st["recovery_needed"] is True


def test_updater_rejects_bad_staged_checksum_before_replacing(tmp_path):
    bundle = make_args(tmp_path)
    bundle.staged.write_bytes(b"X" * len(bundle.new))
    ops = FakeOps(target=bundle.target, run_id=bundle.run_id, expected_version="1.2.0",
                  startup_file=bundle.startup_file)
    code = _run(bundle, ops)
    assert code == 1
    assert bundle.target.read_bytes() == bundle.old
    assert ops.replaced == []
    st = _state(bundle.state_file)
    assert st["state"] == "failed"
    assert st["error_code"] == "checksum_mismatch"
    assert st["phase"] == "INIT"


def test_updater_argument_validation(tmp_path):
    bundle = make_args(tmp_path)
    # 目标文件名必须是 DirectorLab.exe
    other = tmp_path / "app" / "Other.exe"
    other.write_bytes(b"old")
    argv = list(vars(bundle.args).values())
    ns = updater._apply_defaults(updater.build_parser().parse_args([
        "--parent-pid", "1", "--target-exe", str(other),
        "--staged-exe", str(bundle.staged), "--backup-exe", str(bundle.backup),
        "--expected-version", "1.2.0", "--expected-sha256", "a" * 64,
        "--expected-size", "10", "--run-id", "r1",
        "--state-file", str(bundle.state_file), "--log-file", str(bundle.log_file),
        "--startup-status-file", str(bundle.startup_file),
    ]))
    with pytest.raises(updater.UpdaterError) as e:
        updater.validate_args(ns)
    assert e.value.code == "invalid_target"

    # 暂存文件必须与目标同目录
    outside = tmp_path / "elsewhere" / ".DirectorLab.exe.r1.staged"
    outside.parent.mkdir()
    outside.write_bytes(b"x")
    ns2 = updater._apply_defaults(updater.build_parser().parse_args([
        "--parent-pid", "1", "--target-exe", str(bundle.target),
        "--staged-exe", str(outside), "--backup-exe", str(bundle.backup),
        "--expected-version", "1.2.0", "--expected-sha256", "a" * 64,
        "--expected-size", "10", "--run-id", "r1",
        "--state-file", str(bundle.state_file), "--log-file", str(bundle.log_file),
        "--startup-status-file", str(bundle.startup_file),
    ]))
    with pytest.raises(updater.UpdaterError) as e:
        updater.validate_args(ns2)
    assert e.value.code == "invalid_staged_path"

    # 数据库参数必须成对出现
    ns3 = updater._apply_defaults(updater.build_parser().parse_args([
        "--parent-pid", "1", "--target-exe", str(bundle.target),
        "--staged-exe", str(bundle.staged), "--backup-exe", str(bundle.backup),
        "--expected-version", "1.2.0", "--expected-sha256", "a" * 64,
        "--expected-size", "10", "--run-id", "r1",
        "--database-backup", str(bundle.db_backup),
        "--state-file", str(bundle.state_file), "--log-file", str(bundle.log_file),
        "--startup-status-file", str(bundle.startup_file),
    ]))
    with pytest.raises(updater.UpdaterError) as e:
        updater.validate_args(ns3)
    assert e.value.code == "invalid_argument"


def test_updater_version_output(capsys, tmp_path):
    assert updater.main(["--version"]) == 0
    assert "DirectorLabUpdater 1.0.0" in capsys.readouterr().out
    ver_file = tmp_path / "version.txt"
    assert updater.main(["--version-file", str(ver_file)]) == 0
    assert ver_file.read_text(encoding="utf-8").strip() == "DirectorLabUpdater 1.0.0"


def test_updater_state_write_is_atomic_json(tmp_path):
    path = tmp_path / "update" / "update-state.json"
    updater.atomic_write_json(path, {"state": "installing", "nested": {"a": 1}})
    data = _state(path)
    assert data["nested"]["a"] == 1
    assert not list(path.parent.glob("*.tmp"))
