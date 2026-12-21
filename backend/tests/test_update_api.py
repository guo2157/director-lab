"""更新 API 路由测试：接口形状、错误映射、本机访问限制、安装 payload 校验。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import update as update_api
from app.services.update.errors import UpdateError


class FakeManager:
    def __init__(self):
        self.install_payload = None

    def info(self):
        return {"current_version": "1.0.0", "updater_version": "1.0.0", "platform": "windows-x64",
                "is_desktop_build": True, "state": "idle"}

    def check(self):
        return {"current_version": "1.0.0", "latest_version": "1.2.0", "has_update": True,
                "release_notes": ["x"], "checked_at": "2026-12-21T10:10:00Z"}

    def start_download(self):
        return {"ok": True, "state": "downloading"}

    def status(self):
        return {"state": "ready_to_install", "progress": 100.0}

    def cancel_download(self):
        return {"ok": True, "cancel_requested": True}

    def readiness(self):
        return {"ready": True, "ready_to_install": True, "active_tasks": 0}

    def install(self, payload):
        self.install_payload = payload
        if not payload.get("confirmed"):
            raise UpdateError("update_confirm_required", "安装更新需要用户明确确认", 400)
        return {"ok": True, "state": "installing", "run_id": "r1"}


@pytest.fixture()
def client(monkeypatch):
    fake = FakeManager()
    monkeypatch.setattr(update_api, "get_manager", lambda: fake)
    from app.main import app

    c = TestClient(app)
    return c, fake


def test_update_endpoints_registered_and_return_business_shapes(client):
    c, fake = client
    r = c.get("/api/update/info")
    assert r.status_code == 200
    assert r.json()["current_version"] == "1.0.0"

    r = c.post("/api/update/check")
    assert r.status_code == 200
    assert r.json()["has_update"] is True

    assert c.post("/api/update/download").json()["state"] == "downloading"
    assert c.get("/api/update/status").json()["state"] == "ready_to_install"
    assert c.post("/api/update/cancel").json()["cancel_requested"] is True
    assert c.get("/api/update/readiness").json()["ready"] is True


def test_update_install_confirm_error_maps_to_unified_detail(client):
    c, fake = client
    r = c.post("/api/update/install", json={})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "update_confirm_required"

    r = c.post("/api/update/install", json={"confirmed": True, "force": True, "confirm_interrupt": True})
    assert r.status_code == 200
    assert r.json()["state"] == "installing"
    assert fake.install_payload == {"confirmed": True, "force": True, "confirm_interrupt": True}


def test_update_error_mapping_contains_code_and_extra(monkeypatch, client):
    c, fake = client

    def boom():
        raise UpdateError("update_active_tasks", "还有 2 个任务", 409, active_tasks=2)

    monkeypatch.setattr(fake, "install", lambda payload: boom())
    r = c.post("/api/update/install", json={"confirmed": True})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "update_active_tasks"
    assert detail["active_tasks"] == 2


def test_update_api_local_only(monkeypatch):
    assert update_api._is_local_client("127.0.0.1") is True
    assert update_api._is_local_client("::1") is True
    assert update_api._is_local_client("testclient") is True
    assert update_api._is_local_client("10.0.0.5") is False
    assert update_api._is_local_client("127.0.0.1", "203.0.113.9") is False
    assert update_api._is_local_client("127.0.0.1", "127.0.0.1") is True
    monkeypatch.setenv("DLAB_UPDATE_ALLOW_REMOTE", "1")
    assert update_api._is_local_client("203.0.113.9") is True
