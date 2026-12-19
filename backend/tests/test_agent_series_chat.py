"""Phase C 验收：系列（连续集）续写 / 批量分析 / 批量渲染系列资产接入导演台对话。"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import AgentConfirmation, Job, SeriesAsset, SeriesEpisode, ids
from app.models.task import Task
from app.schemas.series import EpisodeCreate, SeriesCreate
from app.services import series_tools
from app.services.series import episode_service, series_service


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'series_chat.db'}")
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


def _seed_series(db, name: str = "测试系列", episodes: int = 1):
    s = series_service.create_series(db, SeriesCreate(name=name))
    eps = []
    for i in range(1, episodes + 1):
        eps.append(
            episode_service.create_episode(
                db, s.id, EpisodeCreate(episode_number=i, title=f"第{i}集")
            )
        )
    return s, eps


def _session(client) -> str:
    resp = client.post("/api/agent/sessions", json={"title": "系列会话"})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _chat(client, sid: str, content: str) -> dict:
    resp = client.post(f"/api/agent/sessions/{sid}/chat", json={"content": content})
    assert resp.status_code == 200, resp.text
    return resp.json()["assistant_message"]


def test_series_tools_registry_contract():
    reg = series_tools.SERIES_TOOL_REGISTRY
    assert {"continue_episode", "batch_analysis_series", "render_series_assets"} <= set(reg)
    assert reg["continue_episode"]["requires_approval"] is False
    assert reg["batch_analysis_series"]["requires_approval"] is False
    assert reg["render_series_assets"]["requires_approval"] is True
    # 未审批直接执行渲染工具必须被门禁拦下
    blocked = series_tools.execute_series_tool(None, "render_series_assets", series_id="srs_x")
    assert blocked.ok is False and blocked.error_code == "approval_required"


def test_continue_next_episode_chat_no_approval(client, db_session):
    db = db_session
    series, eps = _seed_series(db, "星辰纪事", episodes=1)
    sid = _session(client)

    msg = _chat(client, sid, f"继续写《星辰纪事》下一集")
    payload = msg.get("payload") or {}
    assert payload.get("route_action") == "series_continue", payload
    assert payload.get("ok") is True, payload
    assert payload.get("episode_number") == 2
    assert payload.get("task_id")
    assert payload.get("job_id")

    db.expire_all()
    ep2 = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id, SeriesEpisode.episode_number == 2)
        .first()
    )
    assert ep2 is not None
    task = db.get(Task, payload["task_id"])
    assert task is not None and task.task_type == "series_continue"
    job = db.get(Job, payload["job_id"])
    assert job is not None and job.status == "queued"
    # 免审批：不产生审批记录
    approvals = client.get(f"/api/agent/sessions/{sid}/approvals").json()
    assert approvals["count"] == 0
    assert not db.execute(select(AgentConfirmation)).scalars().all()


def test_continue_explicit_episode_and_direction(client, db_session):
    db = db_session
    series, _ = _seed_series(db, "长夜行", episodes=1)
    sid = _session(client)

    msg = _chat(client, sid, "续写《长夜行》第3集，推进主线")
    payload = msg.get("payload") or {}
    assert payload.get("route_action") == "series_continue", payload
    assert payload.get("episode_number") == 3

    db.expire_all()
    ep3 = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.series_id == series.id, SeriesEpisode.episode_number == 3)
        .first()
    )
    assert ep3 is not None
    job = db.get(Job, payload["job_id"])
    assert job is not None
    assert (job.params or {}).get("direction") == "advance_thread"


def test_batch_analysis_chat_no_approval(client, db_session):
    db = db_session
    series, eps = _seed_series(db, "双城录", episodes=2)
    sid = _session(client)

    msg = _chat(client, sid, "批量分析双城录这个系列")
    payload = msg.get("payload") or {}
    assert payload.get("route_action") == "series_batch_analysis", payload
    assert payload.get("ok") is True, payload
    assert payload.get("episode_count") == 2
    assert payload.get("job_id")

    db.expire_all()
    job = db.get(Job, payload["job_id"])
    assert job is not None and job.job_type == "series_batch_analysis"
    assert job.status == "queued"
    approvals = client.get(f"/api/agent/sessions/{sid}/approvals").json()
    assert approvals["count"] == 0


def test_render_series_assets_requires_approval_then_executes(client, db_session):
    db = db_session
    series, eps = _seed_series(db, "山海图", episodes=1)
    now = datetime.now()
    for name in ("张三", "李四"):
        db.add(
            SeriesAsset(
                id=ids.series_asset_id(),
                series_id=series.id,
                asset_id=None,
                asset_type="character",
                canonical_name=name,
                lifecycle_status="active",
                entity_status="draft",
                created_at=now,
            )
        )
    db.commit()
    sid = _session(client)

    msg = _chat(client, sid, "把《山海图》的系列资产批量渲染")
    payload = msg.get("payload") or {}
    assert payload.get("route_action") == "series_render_assets_request", payload
    assert payload.get("ok") is True, payload
    cid = payload.get("confirmation_id")
    assert cid
    assert payload.get("count") == 2
    assert payload.get("approval", {}).get("tool_name") == "render_series_assets"

    # 未审批前不建渲染 Job
    db.expire_all()
    assert (
        db.query(Job).filter(Job.job_type == "series_render_entities").count() == 0
    )
    # 未审批不能直接执行
    before = client.post(f"/api/agent/sessions/{sid}/approvals/{cid}/execute")
    assert before.status_code == 409, before.text

    # 审批面板可见 pending 记录
    approvals = client.get(f"/api/agent/sessions/{sid}/approvals").json()
    assert approvals["count"] == 1
    assert approvals["items"][0]["tool_name"] == "render_series_assets"

    r = client.post(
        f"/api/agent/sessions/{sid}/approvals/{cid}/resolve",
        json={"approve": True, "comment": "可以出图"},
    )
    assert r.status_code == 200, r.text
    ex = client.post(f"/api/agent/sessions/{sid}/approvals/{cid}/execute")
    assert ex.status_code == 200, ex.text
    ex_body = ex.json()
    assert ex_body.get("verified") is True, ex_body

    db.expire_all()
    jobs = db.query(Job).filter(Job.job_type == "series_render_entities").all()
    assert len(jobs) == 1
    assert jobs[0].status == "queued"
    items = (jobs[0].result or {}).get("items") or []
    assert len(items) == 2
    conf = db.get(AgentConfirmation, cid)
    assert conf.executed_at is not None
