"""MC2 门禁：待确认卡的领域隔离（P12）。

计划 §8 MC2：会话里挂着歌词卡或关键帧卡时，剧本确认、视频工作流、
直生成的行为都和不挂媒体卡时一致。**这条不通过，不能进入 MC4。**

覆盖：
- 只有音乐卡时，短答复『可以』裁决音乐卡（MC4 起音乐卡可裁决）；
- 只有音乐卡时，视频工作流照常触发（has_pending 只看短剧卡）；
- 只有 MV 卡时，直生成照常触发；
- 只有 MV 卡时，短答复裁决 MV 卡（MC5 起 MV 卡可裁决）；
- 短剧卡与音乐卡同时挂起时，跨领域歧义先澄清，绝不擅自选卡（P11）；
- 只有音乐卡时，注入 LLM 的待确认提示为空（短剧口径）。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import Asset, Character, Job, ParseVersion, Project, Scene, ScriptVersion, Shot, Workflow, ids


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'pending_isolation.db'}")
    from app.models import Base

    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def stub_llm(monkeypatch):
    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    monkeypatch.setattr(
        ir_mod,
        "classify_intent",
        lambda content, **kwargs: IntentResult(
            "query", "测试桩", risk_level="low", confidence=1.0, source="test_stub"
        ),
    )
    monkeypatch.setattr(
        agent_mod.LLMClient, "chat_messages", lambda self, messages, **k: "这是助手的普通回复"
    )


def _make_project(db, name: str) -> str:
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
    script = ScriptVersion(
        id=ids.script_version_id(),
        project_id=project.id,
        version=1,
        content_snapshot="测试剧本内容",
        content_hash="hash-v1",
        created_at=now,
    )
    db.add(script)
    db.flush()
    project.current_script_version_id = script.id
    pv = ParseVersion(
        id=ids.parse_version_id(),
        project_id=project.id,
        script_version_id=script.id,
        version=1,
        status="current",
        created_at=now,
    )
    db.add(pv)
    db.flush()
    project.current_parse_version_id = pv.id
    db.add(Character(id=ids.character_id(), project_id=project.id, name="角色甲"))
    scene = Scene(id=ids.scene_id(), project_id=project.id, episode=1, seq=1, title="场景一")
    db.add(scene)
    db.flush()
    db.add(Shot(id=ids.shot_id(), scene_id=scene.id, episode=1, seq=1, shot_kind="normal", duration=3))
    baseline = Asset(
        id=ids.asset_id(),
        project_id=project.id,
        asset_type="scene",
        name="场景一基准图",
        version=1,
        file_path="placeholder.png",
        validity="current",
    )
    db.add(baseline)
    db.flush()
    scene.baseline_asset_id = baseline.id
    db.add(
        Workflow(
            id=ids.workflow_id(),
            name="默认图像工作流",
            workflow_type="image",
            is_default=True,
            is_builtin=True,
            version=1,
            definition={},
        )
    )
    db.add(Job(id=ids.job_id(), project_id=project.id, job_type="parse", status="succeeded", created_at=now))
    db.commit()
    return project.id


@pytest.fixture()
def project_session(client):
    import app.core.database as db_mod

    db = db_mod.SessionLocal()
    project_id = _make_project(db, "领域隔离项目")
    db.close()
    resp = client.post(
        "/api/agent/sessions", json={"title": "领域隔离会话", "project_id": project_id}
    )
    assert resp.status_code == 201, resp.text
    return {"project_id": project_id, "session_id": resp.json()["id"]}


def _open_card(session_id: str, project_id: str, target_type: str, version: int = 1) -> str:
    """直接落一张 pending 卡（绕过工作流，精确控制 target_type 与领域）。"""
    import app.core.database as db_mod
    from app.models import AgentConfirmation
    from app.models.ids import agent_confirmation_id

    db = db_mod.SessionLocal()
    card = AgentConfirmation(
        id=agent_confirmation_id(),
        kind="artifact_review",
        task_id=None,
        tool_name="",
        args=None,
        status="pending",
        comment=None,
        created_at=datetime.now(),
        session_id=session_id,
        project_id=project_id,
        target_type=target_type,
        target_id=project_id,
        target_version=version,
        round=1,
        confirmation_type=(
            "music_lyrics_review" if target_type.startswith("music_")
            else "mv_keyframes_review" if target_type.startswith("mv_")
            else "script_review"
        ),
        question=f"请确认 {target_type} 是否可以？",
        allowed_responses=["approve", "reject", "revise", "defer"],
        idempotency_key=f"key-{session_id}-{target_type}-{version}",
    )
    db.add(card)
    db.commit()
    cid = card.id
    db.close()
    return cid


def _card_status(confirmation_id: str) -> str | None:
    import app.core.database as db_mod
    from app.models import AgentConfirmation

    db = db_mod.SessionLocal()
    card = db.get(AgentConfirmation, confirmation_id)
    status = card.status if card else None
    db.close()
    return status


def _chat(client, session_id: str, content: str) -> dict:
    resp = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": content}
    )
    assert resp.status_code == 200, resp.text
    return (resp.json().get("assistant_message") or {}).get("payload") or {}


class TestMusicCardDoesNotBlockDrama:
    def test_只有音乐卡时短答复裁决音乐卡(self, client, stub_llm, project_session):
        sid = project_session["session_id"]
        cid = _open_card(sid, project_session["project_id"], "music_lyrics")
        payload = _chat(client, sid, "可以")
        # MC4：音乐卡已可裁决，短答复回到音乐领域推进（不再被短剧口径挡掉）
        assert payload.get("route_action") == "confirmation_resolved"
        assert payload.get("domain") == "music"
        assert _card_status(cid) != "pending"

    def test_只有音乐卡时视频工作流照常触发(self, client, stub_llm, project_session):
        sid = project_session["session_id"]
        _open_card(sid, project_session["project_id"], "music_lyrics")
        payload = _chat(client, sid, "帮我生成一个小马过河的视频")
        # has_pending 只看短剧卡：音乐卡不应挡住视频工作流
        assert payload.get("route_action") == "video_workflow"

    def test_只有音乐卡时待确认提示为空(self, client, stub_llm, project_session):
        import app.core.database as db_mod
        from app.services import review_confirmation as rc

        sid = project_session["session_id"]
        _open_card(sid, project_session["project_id"], "music_lyrics")
        db = db_mod.SessionLocal()
        assert rc.build_pending_hint(db, sid, domain="drama") is None
        # 不限领域时仍能读到（供音乐/MV 自己的链路使用）
        assert rc.get_pending(db, sid) is not None
        db.close()


class TestMvCardDoesNotBlockDrama:
    def test_只有MV卡时直生成照常触发(self, client, stub_llm, project_session):
        sid = project_session["session_id"]
        _open_card(sid, project_session["project_id"], "mv_keyframes")
        payload = _chat(client, sid, "帮我生成这个项目所有角色资产")
        # DirectGenerateHandler.match 依赖 has_pending=False（只看短剧卡）
        assert payload.get("route_action") == "generate_assets"

    def test_只有MV卡时短答复裁决MV卡(self, client, stub_llm, project_session):
        sid = project_session["session_id"]
        cid = _open_card(sid, project_session["project_id"], "mv_keyframes")
        payload = _chat(client, sid, "可以")
        # MC5：MV 卡已可裁决，短答复回到 MV 领域推进（卡本身不再是 pending）
        assert payload.get("route_action") == "confirmation_resolved"
        assert payload.get("domain") == "mv"
        assert _card_status(cid) != "pending"


class TestMixedCards:
    def test_短剧卡与音乐卡同时挂起时先澄清(self, client, stub_llm, project_session):
        sid = project_session["session_id"]
        pid = project_session["project_id"]
        drama_cid = _open_card(sid, pid, "script")
        music_cid = _open_card(sid, pid, "music_lyrics")
        payload = _chat(client, sid, "可以")
        # MC4：短剧与音乐都能裁决，『可以』跨领域歧义时按 P11 只澄清，绝不擅自选卡
        assert payload.get("route_action") == "confirmation_clarify"
        assert _card_status(drama_cid) == "pending"
        assert _card_status(music_cid) == "pending"
