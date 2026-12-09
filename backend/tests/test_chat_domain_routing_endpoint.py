"""MC1a 端点级回归：§6.2 误判在 /chat 上的实际表现（P2 / P3 / P18）。

修正前应失败：
- 『帮我查一下第3镜为什么失败』→ 联网搜索（应为短剧项目查询）
- 『查询一下当前项目进度』→ 联网搜索（应为短剧项目查询）
- 『帮我生成一个夏日海边的MV视频』→ 新建短剧项目（应为 mv）
- 『把刚才那首歌做成视频』→ 主对话（应为 mv）
修正后必须不变：
- 『联网搜一下 MiniMax Music 3 是什么』仍走联网搜索
- 『帮我生成一个小马过河的视频』仍走短剧视频工作流
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.models import Asset, Character, Job, ParseVersion, Project, Scene, ScriptVersion, Shot, Workflow, ids


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'domain_route.db'}")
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

    def _classify(content, **kwargs):
        return IntentResult(
            "query",
            "测试桩：普通对话",
            risk_level="low",
            confidence=1.0,
            source="test_stub",
        )

    monkeypatch.setattr(ir_mod, "classify_intent", _classify)

    def _chat(self, messages, **kwargs):
        return "这是助手的普通回复"

    monkeypatch.setattr(agent_mod.LLMClient, "chat_messages", _chat)
    return _classify


@pytest.fixture()
def search_calls(monkeypatch):
    import app.services.search_service as search_mod

    calls: list[str] = []

    def _run(db, query, **kwargs):
        calls.append(query)
        return {
            "status": "failed",
            "error": "stub_search_failed",
            "query": query,
            "search_run_id": "sr_stub",
        }

    monkeypatch.setattr(search_mod, "run_web_search", _run)
    return calls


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
    project_id = _make_project(db, "领域路由项目")
    db.close()
    resp = client.post(
        "/api/agent/sessions", json={"title": "领域路由会话", "project_id": project_id}
    )
    assert resp.status_code == 201, resp.text
    return {"project_id": project_id, "session_id": resp.json()["id"]}


@pytest.fixture()
def plain_session(client):
    resp = client.post("/api/agent/sessions", json={"title": "无项目会话"})
    assert resp.status_code == 201, resp.text
    return {"session_id": resp.json()["id"]}


def _chat(client, session_id: str, content: str) -> dict:
    resp = client.post(f"/api/agent/sessions/{session_id}/chat", json={"content": content})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _route(body: dict) -> str:
    payload = (body.get("assistant_message") or {}).get("payload") or {}
    return payload.get("route_action") or ""


def _assistant_payload(body: dict) -> dict:
    return (body.get("assistant_message") or {}).get("payload") or {}


class TestWebSearchNotHijacked:
    def test_第3镜失败不触发联网(self, client, stub_llm, search_calls, project_session):
        body = _chat(client, project_session["session_id"], "帮我查一下第3镜为什么失败")
        assert search_calls == []
        assert _route(body) != "web_search"

    def test_查询项目进度不触发联网(self, client, stub_llm, search_calls, project_session):
        body = _chat(client, project_session["session_id"], "查询一下当前项目进度")
        assert search_calls == []
        assert _route(body) != "web_search"

    def test_明确联网词仍触发搜索(self, client, stub_llm, search_calls, plain_session):
        body = _chat(client, plain_session["session_id"], "联网搜一下 MiniMax Music 3 是什么")
        assert len(search_calls) == 1
        assert _route(body) == "web_search"


class TestMvNotStory:
    def test_夏日海边MV不新建短剧项目(self, client, stub_llm, plain_session):
        import app.core.database as db_mod

        db = db_mod.SessionLocal()
        before = db.scalar(select(func.count()).select_from(Project)) or 0
        db.close()

        body = _chat(client, plain_session["session_id"], "帮我生成一个夏日海边的MV视频")
        # MC5：MV 由 mv_handler 接管；这条消息没有音频，先追问音频来源
        assert _route(body) == "mv_need_audio"
        assert _assistant_payload(body).get("domain") == "mv"

        db = db_mod.SessionLocal()
        after = db.scalar(select(func.count()).select_from(Project)) or 0
        names = [p.name for p in db.scalars(select(Project)).all()]
        db.close()
        assert after == before, f"不应新建项目，实际项目：{names}"

    def test_把刚才那首歌做成视频归mv(self, client, stub_llm, plain_session):
        body = _chat(client, plain_session["session_id"], "把刚才那首歌做成视频")
        # MC5：会话里没有成功的歌、也没有音频附件，同样先追问音频来源
        assert _route(body) == "mv_need_audio"
        assert _assistant_payload(body).get("domain") == "mv"


class TestMusicNotDramaPipeline:
    def test_绑定项目时写歌不触发短剧直生成(self, client, stub_llm, project_session, monkeypatch):
        # MC4：音乐请求由音乐处理器接管；屏蔽后台写歌词线程，避免触发真实模型调用
        import app.services.chat.music_handler as mh

        class _NoThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                return None

        monkeypatch.setattr(mh.threading, "Thread", _NoThread)
        body = _chat(client, project_session["session_id"], "帮我写一首夏天的歌")
        route = _route(body)
        assert route != "video_workflow"
        assert route != "generate_assets"
        assert route == "music_lyrics_writing"
        assert _assistant_payload(body).get("domain") == "music"


class TestBaselineUnchanged:
    def test_小马过河仍走短剧视频工作流(self, client, stub_llm, plain_session):
        body = _chat(client, plain_session["session_id"], "帮我生成一个小马过河的视频")
        assert _route(body) == "video_workflow"

    def test_普通闲聊仍是普通回复(self, client, stub_llm, plain_session):
        body = _chat(client, plain_session["session_id"], "你好")
        assert _route(body) in ("chat", "")


class TestMessageSeqMonotonic:
    def test_连续对话序号严格递增且不重复(self, client, stub_llm, search_calls, plain_session):
        from app.models.agent import AgentMessage
        import app.core.database as db_mod

        _chat(client, plain_session["session_id"], "你好")
        _chat(client, plain_session["session_id"], "帮我生成一个夏日海边的MV视频")
        _chat(client, plain_session["session_id"], "联网搜一下 MiniMax Music 3 是什么")

        db = db_mod.SessionLocal()
        rows = db.scalars(
            select(AgentMessage)
            .where(AgentMessage.session_id == plain_session["session_id"])
            .order_by(AgentMessage.seq)
        ).all()
        seqs = [m.seq for m in rows]
        db.close()
        assert seqs == sorted(seqs)
        assert len(seqs) == len(set(seqs)), f"消息序号重复：{seqs}"
