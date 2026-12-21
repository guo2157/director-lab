"""启动握手文件 / Uvicorn 优雅退出 / Alembic 迁移失败拦截测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from app import desktop
from app import desktop_runtime
from app.services.update import handshake, paths


def test_startup_status_atomic_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "update_root", lambda: tmp_path / "update")
    payload = handshake.write_startup_status(run_id="run42", port=9123, version="1.2.0", pid=555)
    data = handshake.read_startup_status()
    assert data == payload
    assert data["run_id"] == "run42"
    assert data["port"] == 9123
    assert data["status"] == "started"
    assert not list((tmp_path / "update").glob("*.tmp"))

    failed = handshake.write_startup_status(
        run_id="run42", port=9123, status="failed", error="迁移失败"
    )
    assert failed["status"] == "failed"
    assert failed["error"] == "迁移失败"
    assert handshake.read_startup_status()["status"] == "failed"


def test_desktop_runtime_requests_graceful_shutdown():
    class FakeServer:
        should_exit = False

    server = FakeServer()
    desktop_runtime.reset_for_tests()
    try:
        assert desktop_runtime.request_shutdown() is False
        assert desktop_runtime.shutdown_requested() is True
        desktop_runtime.set_server(server)
        assert desktop_runtime.request_shutdown() is True
        assert server.should_exit is True
    finally:
        desktop_runtime.reset_for_tests()


def test_desktop_watch_startup_writes_started_and_blocks_on_migration_error(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "update_root", lambda: tmp_path / "update")
    monkeypatch.setenv("DLAB_UPDATE_APP_PATH", str(tmp_path / "DirectorLab.exe"))
    server = SimpleNamespace(started=True, should_exit=False)

    # 正常启动：写入 started 握手
    import app.main as main_mod

    monkeypatch.setattr(main_mod, "get_startup_report", lambda: {"migration_error": None})
    desktop._watch_startup(server, 8765, "run-ok", True)
    data = handshake.read_startup_status()
    assert data["run_id"] == "run-ok"
    assert data["status"] == "started"
    assert data["port"] == 8765

    # 迁移失败：绝不能写 started，必须写 failed 让更新器回滚
    monkeypatch.setattr(main_mod, "get_startup_report", lambda: {"migration_error": "duplicate column"})
    desktop._watch_startup(server, 8765, "run-bad", True)
    data2 = handshake.read_startup_status()
    assert data2["run_id"] == "run-bad"
    assert data2["status"] == "failed"
    assert "duplicate column" in data2["error"]
