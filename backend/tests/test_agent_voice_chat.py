"""Phase A 验收：音色克隆/自定义音色接入导演台对话。

覆盖：
- domain_router 音色/系列强规则与不回归短剧规则
- 工具直接调用：list_voice_profiles / list_available_speakers / request+run_voice_clone / request+run_custom_voice
- /chat 端点：克隆音色（上传音频附件自动放行）、自定义音色（选第 3 个）、音色查询
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import Asset, Character, Project, Workflow, ids
from app.models.audio import VoiceProfile
from app.services.chat.domain_router import (
    DOMAIN_DRAMA,
    DOMAIN_SERIES,
    DOMAIN_VOICE,
    decide_domain,
)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'voice_chat.db'}")
    from app.models import Base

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


@pytest.fixture()
def db_session(client):
    import app.core.database as db_mod

    db = db_mod.SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _seed_project(db, name: str = "音色测试项目", character_name: str = "角色甲") -> tuple[str, str]:
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name=name,
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.flush()
    ch = Character(id=ids.character_id(), project_id=project.id, name=character_name)
    db.add(ch)
    db.commit()
    return project.id, ch.id


def _seed_preset_tts_workflow(db, speakers: list[str] | None = None):
    speakers = speakers or ["Vivian", "Serena", "Cherry", "Ethan"]
    wf = Workflow(
        id=ids.workflow_id(),
        name="wf_tts_qwen3_custom_voice",
        workflow_type="tts",
        definition={},
        capabilities={"voice_mode": "preset", "voice_values": speakers},
    )
    db.add(wf)
    db.commit()
    return wf


def _make_session(client, project_id: str) -> str:
    resp = client.post("/api/agent/sessions", json={"title": "音色会话", "project_id": project_id})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _seed_audio_asset(db, project_id: str) -> str:
    a = Asset(
        id=ids.asset_id(),
        project_id=project_id,
        asset_type="audio",
        name="参考录音.wav",
        version=1,
        validity="current",
        file_path="ref.wav",
    )
    db.add(a)
    db.commit()
    return a.id


# ============ 领域路由纯函数 ============


def test_domain_voice_rules():
    cases = [
        "帮角色甲换一个克隆的声音，参考这段录音",
        "给角色甲配一个自定义音色（选第 3 个音色）",
        "角色甲现在用的什么音色",
        "查看可用系统音色",
    ]
    for text in cases:
        decision = decide_domain(text)
        assert decision.domain == DOMAIN_VOICE, (text, decision)
        assert decision.strong is True


def test_domain_series_rules():
    for text in ("继续写下一集", "给这个系列再写一集", "批量分析一下系列里的角色"):
        decision = decide_domain(text)
        assert decision.domain == DOMAIN_SERIES, (text, decision)


def test_domain_drama_not_regressed():
    assert decide_domain("查询一下当前项目进度").domain == DOMAIN_DRAMA
    assert decide_domain("给第5镜做个背景音乐").domain == DOMAIN_DRAMA
    assert decide_domain("帮我生成一个小马过河的视频").domain == DOMAIN_DRAMA


# ============ 工具直接调用 ============


def test_tools_clone_and_custom_flow(db_session):
    from app.api.v1.agent import _approve_and_run_voice
    from app.services.agent_tools import execute_tool

    db = db_session
    project_id, character_id = _seed_project(db)
    _seed_preset_tts_workflow(db)
    audio_id = _seed_audio_asset(db, project_id)
    session_id = "ses_voice_tool_test"
    from app.models.agent import AgentSession

    db.add(AgentSession(id=session_id, title="工具测试会话", project_id=project_id, created_at=datetime.now()))
    db.commit()

    # 只读：空配置 / 系统音色
    res = execute_tool(db, "list_voice_profiles", project_id=project_id)
    assert res.ok and res.data["count"] == 0
    sp = execute_tool(db, "list_available_speakers", project_id=project_id)
    assert sp.ok and sp.data["count"] == 4
    assert sp.data["speakers"][2]["speaker"] == "Cherry"

    # 克隆：request → approve + run
    req = execute_tool(
        db,
        "request_voice_clone",
        session_id=session_id,
        project_id=project_id,
        character_id=character_id,
        reference_asset_id=audio_id,
    )
    assert req.ok, req.error_message
    run = _approve_and_run_voice(
        db, req.data["confirmation_id"], "测试自动放行", tool_name="run_voice_clone"
    )
    assert run.ok, run.error_message
    vp = db.execute(select(VoiceProfile).where(VoiceProfile.character_id == character_id)).scalars().all()
    assert len(vp) == 1
    assert vp[0].mode == "voice_clone"
    assert vp[0].source == "agent_chat"
    assert vp[0].voice_reference_asset_id == audio_id

    # 自定义：选第 3 个系统音色 → 覆盖同一条配置
    req2 = execute_tool(
        db,
        "request_custom_voice",
        session_id=session_id,
        project_id=project_id,
        character_id=character_id,
        speaker_index=3,
    )
    assert req2.ok, req2.error_message
    run2 = _approve_and_run_voice(
        db, req2.data["confirmation_id"], "测试自动放行", tool_name="run_custom_voice"
    )
    assert run2.ok, run2.error_message
    db.expire_all()
    vp2 = db.execute(select(VoiceProfile).where(VoiceProfile.character_id == character_id)).scalars().all()
    assert len(vp2) == 1
    assert vp2[0].mode == "custom_voice"
    assert vp2[0].voice_id == "Cherry"
    # 只读查询能返回当前音色
    q = execute_tool(db, "list_voice_profiles", project_id=project_id)
    assert q.ok and q.data["count"] == 1
    assert q.data["profiles"][0]["voice_name"] == "Cherry"


# ============ /chat 端点 ============


def test_chat_clone_requires_confirmation(client, db_session):
    """克隆现在必须先出确认卡，用户确认后才写角色音色（不再自动执行）。"""
    db = db_session
    project_id, character_id = _seed_project(db)
    session_id = _make_session(client, project_id)

    up = client.post(
        f"/api/agent/sessions/{session_id}/attachments",
        files=[("files", ("参考录音.wav", b"RIFF0000WAVEfmt ", "audio/wav"))],
    )
    assert up.status_code == 201, up.text
    att = up.json()["items"][0]

    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat",
        json={
            "content": "帮角色甲换一个克隆的声音，参考这段录音",
            "attachments": [{"id": att["id"], "name": att["name"]}],
        },
    )
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "voice_clone_confirm", payload
    assert payload.get("need_confirm") is True
    assert payload.get("confirmation", {}).get("target_type") == "voice_clone"

    # 确认前：不得写入任何角色音色
    db.expire_all()
    vp0 = db.execute(select(VoiceProfile).where(VoiceProfile.character_id == character_id)).scalars().all()
    assert vp0 == []

    # 回『可以』→ 走确认卡裁决并真正执行
    resp2 = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "可以"}
    )
    payload2 = (resp2.json().get("assistant_message") or {}).get("payload") or {}
    assert payload2.get("route_action") == "voice_write_done", payload2
    assert payload2.get("ok") is True, payload2
    db.expire_all()
    vp = db.execute(select(VoiceProfile).where(VoiceProfile.character_id == character_id)).scalars().all()
    assert len(vp) == 1
    assert vp[0].mode == "voice_clone"


def test_chat_custom_voice_requires_confirmation(client, db_session):
    db = db_session
    project_id, character_id = _seed_project(db)
    _seed_preset_tts_workflow(db)
    session_id = _make_session(client, project_id)

    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat",
        json={"content": "给角色甲配一个自定义音色（选第 3 个音色）"},
    )
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "voice_custom_confirm", payload
    assert payload.get("confirmation", {}).get("target_type") == "voice_custom"

    db.expire_all()
    assert db.execute(select(VoiceProfile).where(VoiceProfile.character_id == character_id)).scalars().all() == []

    resp2 = client.post(f"/api/agent/sessions/{session_id}/chat", json={"content": "可以"})
    payload2 = (resp2.json().get("assistant_message") or {}).get("payload") or {}
    assert payload2.get("route_action") == "voice_write_done", payload2
    assert payload2.get("ok") is True, payload2

    db.expire_all()
    vp = db.execute(select(VoiceProfile).where(VoiceProfile.character_id == character_id)).scalars().all()
    assert len(vp) == 1
    assert vp[0].mode == "custom_voice"
    assert vp[0].voice_id == "Cherry"


def test_chat_voice_query_after_config(client, db_session):
    db = db_session
    project_id, character_id = _seed_project(db)
    _seed_preset_tts_workflow(db)
    session_id = _make_session(client, project_id)

    r1 = client.post(
        f"/api/agent/sessions/{session_id}/chat",
        json={"content": "给角色甲配一个自定义音色（选第 2 个音色）"},
    )
    assert r1.status_code == 200, r1.text
    # 确认
    client.post(f"/api/agent/sessions/{session_id}/chat", json={"content": "可以"})

    r2 = client.post(
        f"/api/agent/sessions/{session_id}/chat",
        json={"content": "角色甲现在用的什么音色"},
    )
    assert r2.status_code == 200, r2.text
    body = r2.json()
    payload = (body.get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "voice_query", payload
    assert "Serena" in (body["assistant_message"].get("content") or "")
