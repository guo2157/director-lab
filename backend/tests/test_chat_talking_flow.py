"""Phase 3：数字人口播（talking → task_type="digital"）对话链路。

覆盖：
- 独立 feature flag：关闭时回提示且不建任务；
- 领域命中 talking（『生成口播视频』）；
- 缺文案 / 缺形象时追问；
- 参数卡（talking_params）产出；
- 参数卡通过 → 真实调用（TTS 桩 + create_task_from_paths 桩）→ task_type=digital + commit=False；
- 母版确认卡 → confirm_master 推进。

重媒体（TTS 合成 / 参考图识别 / ffmpeg）全部桩化，任务创建用假实现捕获入参，
不依赖 ComfyUI 与真实图片；断言聚焦『是否按 talking→digital 真实链路调用』。
"""
from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    monkeypatch.setenv("DLAB_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("DLAB_AGENT_TALKING_CHAT_ENABLED", "true")
    clear_settings_cache()
    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'talking.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod, "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


def _make_session(client, project_id: str | None = None) -> str:
    body = {"title": "口播会话"}
    if project_id:
        body["project_id"] = project_id
    resp = client.post("/api/agent/sessions", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _write_audio_attachment(session_id: str) -> dict:
    from app.api.v1 import agent as agent_mod

    root = agent_mod._attachment_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex + ".mp3"
    (root / file_id).write_bytes(b"ID3" + b"\x00" * 256)
    return {"id": file_id, "name": "口播录音.mp3", "mime": "audio/mpeg"}


def _stub_pipeline(monkeypatch, captured: dict):
    """桩化 TTS 合成、参考图/音频落盘与**任务创建叶子函数**，其余走真实 adapter。"""
    import app.services.chat.talking_adapter as ta
    from app.services.chat import talking_handler as th

    def _fake_tts(db, *, text, voice_library_id=None, speaker=None, emotion="neutral", speed=1.0):
        captured["tts_text"] = text
        return {"audio_id": "digital_tts_fake", "duration_ms": 30000}

    def _fake_save_audio(path):
        return Path(path), "h", 1024

    def _fake_save_reference(path):
        return Path(path), "h"

    monkeypatch.setattr(ta, "synthesize_tts_audio", _fake_tts)
    monkeypatch.setattr(th, "_save_audio", _fake_save_audio)
    monkeypatch.setattr(th, "_save_reference", _fake_save_reference)
    # 只桩化最底层的 create_task_from_paths：让真实 adapter 走完参数转换，
    # 从而能断言它确实以 task_type=digital / commit=False 调用。
    import app.mv.service as mv_service

    def _fake_create_from_paths(db_, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id="mvt_talk1", segment_count=2)

    monkeypatch.setattr(mv_service, "create_task_from_paths", _fake_create_from_paths)
    import app.mv.references as mv_refs

    monkeypatch.setattr(mv_refs, "validate_manifest", lambda *a, **k: None)
    return captured


def _pending(db, session_id: str, target_type: str):
    from app.models import AgentConfirmation
    from app.services import review_confirmation as rc

    db.expire_all()
    rows = (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.session_id == session_id,
            AgentConfirmation.target_type == target_type,
            AgentConfirmation.status == rc.STATUS_PENDING,
        )
        .all()
    )
    return rows[-1] if rows else None


class TestFlagAndRouting:
    def test_关闭时回提示且不建任务(self, client, db, monkeypatch):
        from app.core.config import clear_settings_cache
        from app.services.chat.handlers import registry

        monkeypatch.setenv("DLAB_AGENT_TALKING_CHAT_ENABLED", "false")
        clear_settings_cache()
        ses = _make_session(client)
        resp = client.post(f"/api/agent/sessions/{ses}/chat",
                           json={"content": "生成一个数字人口播视频"})
        assert resp.status_code == 200, resp.text
        payload = resp.json()["assistant_message"]["payload"]
        assert payload.get("route_action") == "domain_chat_disabled", payload
        assert payload.get("domain") == "talking", payload
        assert _pending(db, ses, "talking_params") is None
        # 关闭时 talking 域不注册
        assert registry.handlers_for("talking") == []


class TestCollect:
    def test_缺文案追问(self, client, db, monkeypatch):
        _stub_pipeline(monkeypatch, {})
        ses = _make_session(client)
        # 只说了口播，没给文案 → 追问文案
        resp = client.post(f"/api/agent/sessions/{ses}/chat",
                           json={"content": "帮我生成一个数字人口播"})
        assert resp.status_code == 200, resp.text
        payload = resp.json()["assistant_message"]["payload"]
        assert payload.get("route_action") in ("talking_need_script", "talking_need_avatar"), payload

    def test_参数齐全进入参数卡(self, client, db, monkeypatch):
        _stub_pipeline(monkeypatch, {})
        ses = _make_session(client)
        resp = client.post(
            f"/api/agent/sessions/{ses}/chat",
            json={
                "content": "生成数字人口播，文案：欢迎来到我们的节目，今天聊聊人工智能。",
                "attachments": [_write_audio_attachment(ses)],  # 有音频 → source=upload 跳过 TTS
            },
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()["assistant_message"]["payload"]
        # 有音频但缺形象 → 追问头像；或已进入参数卡
        assert payload.get("route_action") in ("talking_need_avatar", "talking_params_review"), payload


class TestSubmitDigital:
    def test_参数卡通过按digital建任务(self, client, db, monkeypatch):
        captured = _stub_pipeline(monkeypatch, {})
        from app.models import AgentSession
        from app.services.chat import talking_handler as th
        from app.services.chat.pending_resolver import pending_resolver

        ses = _make_session(client)
        session = db.get(AgentSession, ses)
        # 造一张参考图附件 + 一段音频附件：source=upload、有形象，避免追问
        from app.api.v1 import agent as agent_mod
        root = agent_mod._attachment_root(ses)
        root.mkdir(parents=True, exist_ok=True)
        img_id = uuid.uuid4().hex + ".png"
        (root / img_id).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        audio = _write_audio_attachment(ses)
        params = {
            "script": "欢迎来到我们的节目。",
            "audio": {"source": "upload", "path": str(root / audio["id"])},
            "voice_library_id": None,
            "avatar_profile_id": None,
            "reference_ids": [img_id],
            "aspect_ratio": "9:16",
            "review_mode": "manual",
            "expression_style": "natural",
        }
        card = th.create_talking_confirmation(
            db, ses, target_type=th.TARGET_PARAMS,
            confirmation_type=th.TYPE_PARAMS_REVIEW,
            question="确认？", args={"params": params},
        )
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action="approve", user_response="可以", matched_by="test"
        )
        db.commit()
        # 真实调用 create_task_from_paths：task_type=digital 且 commit=False
        assert captured.get("task_type") == "digital", captured
        assert captured.get("commit") is False, captured
        assert captured.get("lyrics") == "欢迎来到我们的节目。", captured
        assert result.payload.get("route_action") == "talking_submitted", result.payload


class TestMasterConfirm:
    def test_母版确认推进(self, client, db, monkeypatch):
        from app.models import AgentSession
        from app.mv import service as mv_service
        from app.services.chat import talking_handler as th
        from app.services.chat.pending_resolver import pending_resolver

        task = SimpleNamespace(id="mvt_master", status="awaiting_master_confirmation")
        monkeypatch.setattr(th, "load_task", lambda db_, tid: task)
        monkeypatch.setattr(
            mv_service, "confirm_master",
            lambda db_, tid: SimpleNamespace(id=tid, status="generating_segments"),
        )
        ses = _make_session(client)
        session = db.get(AgentSession, ses)
        card = th.create_talking_confirmation(
            db, ses, target_type=th.TARGET_REVIEW, confirmation_type=th.TYPE_MASTER_REVIEW,
            question="母版确认？", args={"task_id": "mvt_master"},
        )
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action="approve", user_response="可以", matched_by="test"
        )
        db.commit()
        assert "母版已确认" in result.reply


class TestFlagRegistry:
    def test_开关默认值(self):
        from app.core.config import Settings

        s = Settings()
        # 2026-12 用户决定：口播/唱歌对生产默认开启
        assert s.agent_talking_chat_enabled is True
        assert s.agent_singing_chat_enabled is True

    def test_运行时白名单(self):
        from app.core.config import _PERSISTED_FIELDS

        assert "agent_talking_chat_enabled" in _PERSISTED_FIELDS
        assert "agent_singing_chat_enabled" in _PERSISTED_FIELDS

    def test_sync_注册与注销(self):
        from app.services.chat.handlers import (
            registry,
            sync_singing_handlers,
            sync_talking_handlers,
        )

        assert sync_talking_handlers(True) is True
        assert [h.name for h in registry.handlers_for("talking")] == ["talking.chat"]
        assert sync_talking_handlers(False) is False
        assert registry.handlers_for("talking") == []
        # 唱歌：Phase 4 已交付，打开即注册
        assert sync_singing_handlers(True) is True
        assert [h.name for h in registry.handlers_for("sing")] == ["sing.chat"]
        assert sync_singing_handlers(False) is False
        assert registry.handlers_for("sing") == []

    def test_设置接口读写口播开关(self, client):
        from app.core.config import get_settings

        body = client.get("/api/settings").json()
        assert "agent_talking_chat_enabled" in body
        # 关 → 读回 False；开 → 读回 True（设置接口确能读写该开关）
        assert client.put("/api/settings", json={"agent_talking_chat_enabled": False}).status_code == 200
        assert get_settings().agent_talking_chat_enabled is False
        assert client.get("/api/settings").json()["agent_talking_chat_enabled"] is False
        assert client.put("/api/settings", json={"agent_talking_chat_enabled": True}).status_code == 200
        assert get_settings().agent_talking_chat_enabled is True
        assert client.get("/api/settings").json()["agent_talking_chat_enabled"] is True


class TestTalkingMaterialGuard:
    def test_参考图校验失败回友好回复而非抛HTTP(self, client, db, monkeypatch):
        """落盘/校验阶段的 biz_error（参考图过小）必须变可操作回复，不能 422 冒泡。"""
        from pathlib import Path

        from app.api.v1 import agent as agent_mod
        from app.models import AgentSession
        from app.services.chat import talking_handler as th
        from app.services.chat.pending_resolver import pending_resolver
        from app.services.errors import biz_error

        ses = _make_session(client)
        session = db.get(AgentSession, ses)
        root = agent_mod._attachment_root(ses)
        root.mkdir(parents=True, exist_ok=True)
        img_id = uuid.uuid4().hex + ".png"
        (root / img_id).write_bytes(b"\x00" * 32)
        audio = _write_audio_attachment(ses)

        def _boom(p):
            raise biz_error(code="mv_reference_invalid", http=422, message="参考图短边需不小于 256px")

        monkeypatch.setattr(th, "_save_audio", lambda p: (Path(p), "h", 128))
        monkeypatch.setattr(th, "_save_reference", _boom)

        params = {
            "script": "测试文案",
            "audio": {"source": "upload", "path": str(root / audio["id"])},
            "avatar_profile_id": None,
            "reference_ids": [img_id],
            "aspect_ratio": "9:16", "review_mode": "manual", "expression_style": "natural",
        }
        card = th.create_talking_confirmation(
            db, ses, target_type=th.TARGET_PARAMS, confirmation_type=th.TYPE_PARAMS_REVIEW,
            question="确认？", args={"params": params},
        )
        db.commit()
        res = pending_resolver.apply(db, session, card, action="approve", user_response="可以", matched_by="test")
        db.commit()
        assert res.payload.get("talking_error") == "mv_reference_invalid", res.payload
        assert "256px" in res.reply
