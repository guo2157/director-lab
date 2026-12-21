"""Phase B 验收：项目风格配置修改自由文本接入 + 人工审批执行。"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import AgentConfirmation, Project, ids
from app.services.chat.domain_router import parse_style_update_request


# ============ 纯解析 ============


def test_parse_style_update_request_fields():
    assert parse_style_update_request("把项目题材改成悬疑推理") == {"genre_tags": ["悬疑推理"]}
    assert parse_style_update_request("把视觉风格改成国风水墨") == {"visual_style": "chinese_ink"}
    assert parse_style_update_request("把项目风格改成二次元动漫风") == {"visual_style": "anime_2d"}
    assert parse_style_update_request("叙事风格改成爽感逆袭型") == {
        "narrative_styles": ["爽感逆袭型"]
    }
    assert parse_style_update_request("把项目节奏调成快节奏") == {"pacing": "fast"}
    assert parse_style_update_request("节奏改成紧凑") == {"pacing": "tight"}
    assert parse_style_update_request("把情绪基调改成热血") == {"emotional_tone": ["热血"]}


def test_parse_style_update_combined_and_empty():
    assert parse_style_update_request("把项目风格改成悬疑推理，视觉风格改成国风水墨") == {
        "genre_tags": ["悬疑推理"],
        "visual_style": "chinese_ink",
    }
    # 命中修改意图但没给出具体字段 → 空补丁（调用方提示可选值）
    assert parse_style_update_request("修改项目风格") == {}
    # 镜头级/生成提示词里的「风格」不拦截
    assert parse_style_update_request("把第3镜风格改成水墨") is None
    assert parse_style_update_request("给主角生成一张国风风格的海报") is None
    assert parse_style_update_request("给第5镜做个背景音乐") is None


# ============ /chat 端到端 ============


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'style_chat.db'}")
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


def _seed_project(db) -> str:
    now = datetime.now()
    p = Project(
        id=ids.project_id(),
        name="风格测试项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        settings={},
        created_at=now,
        updated_at=now,
    )
    db.add(p)
    db.commit()
    return p.id


def _session(client, project_id: str) -> str:
    resp = client.post("/api/agent/sessions", json={"title": "风格会话", "project_id": project_id})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_chat_style_update_requires_manual_approval(client, db_session):
    db = db_session
    project_id = _seed_project(db)
    session_id = _session(client, project_id)

    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat",
        json={"content": "把项目题材改成悬疑推理，视觉风格改成国风水墨"},
    )
    assert resp.status_code == 200, resp.text
    payload = (resp.json().get("assistant_message") or {}).get("payload") or {}
    assert payload.get("route_action") == "style_update_request", payload
    assert payload.get("ok") is True, payload
    cid = payload.get("confirmation_id")
    assert cid
    assert payload.get("approval", {}).get("tool_name") == "run_style_update"

    # 未审批前配置不变
    db.expire_all()
    p = db.get(Project, project_id)
    assert "悬疑推理" not in (p.settings or {}).get("genre_tags", [])
    assert (p.settings or {}).get("visual_style") != "chinese_ink"

    # 审批面板可见待审批记录
    approvals = client.get(f"/api/agent/sessions/{session_id}/approvals")
    assert approvals.status_code == 200, approvals.text
    items = approvals.json()["items"]
    assert any(i["confirmation_id"] == cid and i["tool_name"] == "run_style_update" for i in items)
    assert all(i["status"] == "pending" for i in items if i["confirmation_id"] == cid)

    # 人工批准 → execute 接口执行 run_style_update（不走 run_generate fallback）
    r = client.post(
        f"/api/agent/sessions/{session_id}/approvals/{cid}/resolve",
        json={"approve": True, "comment": "同意修改"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"

    ex = client.post(f"/api/agent/sessions/{session_id}/approvals/{cid}/execute")
    assert ex.status_code == 200, ex.text
    ex_body = ex.json()
    assert ex_body.get("verified") is True, ex_body
    assert "visual_style" in (ex_body.get("changed_fields") or []), ex_body

    db.expire_all()
    p = db.get(Project, project_id)
    settings = p.settings or {}
    assert "悬疑推理" in settings.get("genre_tags", [])
    assert settings.get("visual_style") == "chinese_ink"

    # 审批记录任务已收口
    conf = db.execute(
        select(AgentConfirmation).where(AgentConfirmation.id == cid)
    ).scalar_one()
    assert conf.executed_at is not None


def test_chat_style_update_need_fields_guidance(client, db_session):
    db = db_session
    project_id = _seed_project(db)
    session_id = _session(client, project_id)

    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat",
        json={"content": "修改项目风格"},
    )
    assert resp.status_code == 200, resp.text
    msg = resp.json()["assistant_message"]
    payload = msg.get("payload") or {}
    assert payload.get("route_action") == "style_update_need_fields", payload
    assert payload.get("ok") is False
    assert "悬疑推理" in (msg.get("content") or "")
    approvals = client.get(f"/api/agent/sessions/{session_id}/approvals").json()
    assert approvals["count"] == 0


def test_chat_style_update_reject_keeps_config(client, db_session):
    db = db_session
    project_id = _seed_project(db)
    session_id = _session(client, project_id)

    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat",
        json={"content": "把项目节奏调成快节奏"},
    )
    assert resp.status_code == 200, resp.text
    cid = ((resp.json()["assistant_message"].get("payload") or {}).get("confirmation_id"))
    assert cid

    r = client.post(
        f"/api/agent/sessions/{session_id}/approvals/{cid}/resolve",
        json={"approve": False, "comment": "不改"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "rejected"

    # 拒绝后不能执行
    ex = client.post(f"/api/agent/sessions/{session_id}/approvals/{cid}/execute")
    assert ex.status_code == 409, ex.text

    db.expire_all()
    p = db.get(Project, project_id)
    assert (p.settings or {}).get("pacing") != "fast"
