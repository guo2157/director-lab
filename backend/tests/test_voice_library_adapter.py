"""音色口播唱歌整合 Phase 2：全局音色库只读接入（列出 / 试听）。

覆盖：
- Voice Adapter 直接调用 list/capabilities/preview（真实委托 /api/voice-library 实现）；
- VoiceChatHandler 意图分流：「音色库列表」→ voice_library_list；「试听第 N 个」→ voice_library_preview；
- 无项目也能用（音色库是全局资产，不依赖项目）；
- 既有 speaker / VoiceProfile / 克隆/绑定行为不回归（在 test_agent_voice_chat.py 中继续覆盖）。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.models import ids
from app.models.audio import VoiceLibrary


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'voice_lib.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    monkeypatch.setenv("DLAB_MEDIA_DIR", str(media_dir))
    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


from fastapi.testclient import TestClient


@pytest.fixture()
def db_session(client):
    import app.core.database as db_mod

    db = db_mod.SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _seed_library(db, entries):
    now = datetime.now()
    rows = []
    for i, (name, source_type, gender) in enumerate(entries):
        row = VoiceLibrary(
            id=ids.voice_library_id(),
            voice_code=f"code_{i}",
            name=name,
            speaker_id=f"spk_{i}",
            display_name=name,
            gender_presentation=gender,
            language="中文",
            source_type=source_type,
            enabled=True,
            sort_order=i,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        rows.append(row)
    db.commit()
    return rows


# ============ Adapter 直接调用 ============


def test_adapter_list_and_capabilities(db_session):
    from app.services.chat import voice_adapter

    db = db_session
    _seed_library(db, [("薇薇安", "preset", "female"), ("李雷", "preset", "male")])
    res = voice_adapter.list_voice_library(db)
    assert res["ok"] is True
    assert res["data"]["total"] == 2
    assert voice_adapter.capabilities(db)["ok"] is True


# ============ /chat 意图分流 ============


def test_chat_list_voice_library(client, db_session):
    db = db_session
    _seed_library(db, [("薇薇安", "preset", "female"), ("李雷", "preset", "male")])
    ses = client.post("/api/agent/sessions", json={"title": "音色库会话"}).json()["id"]

    resp = client.post(f"/api/agent/sessions/{ses}/chat", json={"content": "列出音色库里的音色"})
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "voice_library_list", payload
    assert payload.get("ok") is True
    assert payload.get("total") == 2
    content = resp.json()["assistant_message"]["content"]
    assert "薇薇安" in content


def test_chat_preview_without_project_needs_selection(client, db_session):
    db = db_session
    _seed_library(db, [("薇薇安", "preset", "female")])
    ses = client.post("/api/agent/sessions", json={"title": "试听会话"}).json()["id"]

    # 「试听音色」但没指明哪一个 → 需要选择（不应因无项目而被挡成 voice_need_project）
    resp = client.post(f"/api/agent/sessions/{ses}/chat", json={"content": "我想试听音色"})
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "voice_library_preview", payload
    assert payload.get("need_voice") is True


def test_chat_preview_pick_index_creates_job(client, db_session):
    """指定具体音色试听 → 真实创建试听 Job（需预设 TTS 工作流可解析）。"""
    from tests.test_agent_voice_chat import _seed_preset_tts_workflow

    db = db_session
    _seed_preset_tts_workflow(db)
    _seed_library(db, [("薇薇安", "preset", "female")])
    ses = client.post("/api/agent/sessions", json={"title": "试听会话2"}).json()["id"]

    resp = client.post(
        f"/api/agent/sessions/{ses}/chat", json={"content": "试听第 1 个音色"}
    )
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "voice_library_preview", payload
    assert payload.get("ok") is True, payload
    assert payload.get("voice_name") == "薇薇安", payload
    assert payload.get("job_id"), payload


def test_chat_preview_empty_library(client, db_session):
    ses = client.post("/api/agent/sessions", json={"title": "空库"}).json()["id"]
    resp = client.post(f"/api/agent/sessions/{ses}/chat", json={"content": "试听第 1 个音色"})
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "voice_library_preview", payload
    assert payload.get("library_empty") is True


# ============ 既有行为不回归（系统音色 / 项目内音色）============


def test_chat_speaker_query_not_hijacked(client, db_session):
    """「查看可用系统音色」仍走既有 speaker 分支，不被音色库列表抢走。"""
    from tests.test_agent_voice_chat import _seed_preset_tts_workflow, _seed_project

    db = db_session
    project_id, _ch = _seed_project(db)
    _seed_preset_tts_workflow(db)
    ses = client.post(
        "/api/agent/sessions", json={"title": "系统音色", "project_id": project_id}
    ).json()["id"]
    resp = client.post(
        f"/api/agent/sessions/{ses}/chat", json={"content": "查看可用系统音色"}
    )
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "voice_query", payload
