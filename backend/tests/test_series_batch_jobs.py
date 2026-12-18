"""P5 批量调度测试：并发上限、失败跳过、只重跑失败、取消、429 重试、批量分析跳过。"""
import threading
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, Job, Series, SeriesAsset, SeriesEpisode, SeriesScriptVersion
from app.services.series import series_batch_job_service as batch


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'batch.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    import app.worker.series_novel_executor as exec_mod

    monkeypatch.setattr(exec_mod, "SessionLocal", factory)
    monkeypatch.setattr(batch, "RETRY_BASE_DELAY_SECONDS", 0.01)
    client = TestClient(app)
    yield client, factory
    engine.dispose()


def _make_series(db, *, gen_concurrency=2, n_episodes=4, with_entities=True, approved_asset=True):
    from app.models import ids

    now = datetime(2026, 12, 1)
    s = Series(
        id=ids.series_id(), name="批量测试", language="zh-CN", status="active",
        mainline_id="main", state_version=1, asset_library_version=1,
        target_episode_seconds=120, target_shots_min=1, target_shots_max=30,
        gen_concurrency=gen_concurrency, created_at=now, updated_at=now,
    )
    db.add(s)
    db.flush()
    eps = []
    for i in range(1, n_episodes + 1):
        ep = SeriesEpisode(
            id=ids.series_episode_id(), series_id=s.id, episode_number=i,
            title=f"第{i}章", chapter_title=f"第{i}章", chapter_text=f"第{i}章正文，林动出场。",
            chapter_hash=f"h{i}", source_kind="import", content_kind="novel",
            generation_status="not_started", generation_round=0, is_stale=False,
            script_status="draft", production_status="not_started",
            continuity_status="not_checked", narrative_status="not_submitted",
            knowledge_status="knowledge_not_started", mainline_id="main",
            created_at=now, updated_at=now,
        )
        db.add(ep)
        eps.append(ep)
    if with_entities:
        db.add(SeriesAsset(
            id=ids.series_asset_id(), series_id=s.id, asset_id=None, created_at=now,
            asset_type="character", canonical_name="林动", aliases=[], appearance="少年",
            lifecycle_status="active", entity_status="confirmed", source_chapters=[1],
            approved_asset_version=1 if approved_asset else None,
        ))
    db.commit()
    return s.id, [e.id for e in eps]


def test_concurrency_limit_respected(env, monkeypatch):
    client, factory = env
    db = factory()
    try:
        sid, ep_ids = _make_series(db, gen_concurrency=2, n_episodes=4)
        # 额外调低全局并发验证 min(series, global) 取小
        from app.core.config import get_settings

        monkeypatch.setattr(get_settings(), "llm_job_concurrency", 3)
    finally:
        db.close()
    r = client.post(f"/api/series/{sid}/scripts/generate", json={"episode_ids": ep_ids})
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]

    active = {"now": 0, "max": 0}
    lock = threading.Lock()

    def fake_generate(wdb, episode_id, *, mode="generate", content=None):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.15)
        with lock:
            active["now"] -= 1
        return {
            "episode_id": episode_id,
            "generation_status": "passed",
            "generation_round": 1,
            "report": {"passed": True, "issues": []},
        }

    import app.services.series.script_generation_service as gen_mod

    monkeypatch.setattr(gen_mod, "generate_episode_script", fake_generate)
    from app.worker.series_novel_executor import execute_series_generate_scripts_job

    res = execute_series_generate_scripts_job(job_id)
    assert res["ok"] is True
    assert active["max"] <= 2
    assert active["max"] >= 2, "应能并行执行 2 个（series.gen_concurrency=2）"
    r = client.get(f"/api/series/{sid}/jobs/{job_id}")
    assert r.status_code == 200
    body = r.json()
    assert body["progress"]["succeeded"] == 4
    assert body["progress"]["failed"] == 0


def test_generate_is_idempotent_for_passed_and_confirmed(env):
    client, factory = env
    db = factory()
    try:
        sid, ep_ids = _make_series(db, n_episodes=2)
        db.get(SeriesEpisode, ep_ids[0]).generation_status = "passed"
        db.get(SeriesEpisode, ep_ids[1]).generation_status = "confirmed"
        db.commit()
    finally:
        db.close()

    # 已通过/已确认的剧本都不重复生成
    r = client.post(f"/api/series/{sid}/scripts/generate", json={"episode_ids": ep_ids})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["job_id"] is None
    assert body["status"] == "skipped"
    assert body["skipped"] == 2

    # 混合选择时只为未生成的集建任务，跳过已生成的集
    db = factory()
    try:
        db.get(SeriesEpisode, ep_ids[1]).generation_status = "failed"
        db.commit()
    finally:
        db.close()
    r = client.post(f"/api/series/{sid}/scripts/generate", json={"episode_ids": ep_ids})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["job_id"]
    assert body["episode_count"] == 1
    assert body["skipped"] == 1


def test_failure_skip_and_retry_failed_only(env, monkeypatch):
    client, factory = env
    db = factory()
    try:
        sid, ep_ids = _make_series(db, gen_concurrency=2, n_episodes=3)
        failing = ep_ids[0]
    finally:
        db.close()
    r = client.post(f"/api/series/{sid}/scripts/generate", json={"episode_ids": ep_ids})
    job_id = r.json()["job_id"]

    import app.services.series.script_generation_service as gen_mod

    def fake_generate(wdb, episode_id, *, mode="generate", content=None):
        if episode_id == failing:
            raise RuntimeError("per-episode boom")
        return {
            "episode_id": episode_id, "generation_status": "passed",
            "generation_round": 1, "report": {"passed": True, "issues": []},
        }

    monkeypatch.setattr(gen_mod, "generate_episode_script", fake_generate)
    from app.worker.series_novel_executor import execute_series_generate_scripts_job

    res = execute_series_generate_scripts_job(job_id)
    assert res["ok"] is False
    r = client.get(f"/api/series/{sid}/jobs/{job_id}")
    body = r.json()
    assert body["progress"]["succeeded"] == 2
    assert body["progress"]["failed"] == 1
    assert [f["episode_id"] for f in body["failed"]] == [failing]

    # 只重跑失败子项：生成新 job 仅含失败的集
    r = client.post(f"/api/series/{sid}/jobs/{job_id}/retry-failed")
    assert r.status_code == 201, r.text
    retry = r.json()
    assert retry["retried"] == 1
    new_job_id = retry["id"]
    assert retry["progress"]["total"] == 1
    assert retry["items"][0]["episode_id"] == failing

    monkeypatch.setattr(
        gen_mod, "generate_episode_script",
        lambda wdb, episode_id, *, mode="generate", content=None: {
            "episode_id": episode_id, "generation_status": "passed",
            "generation_round": 1, "report": {"passed": True, "issues": []},
        },
    )
    res2 = execute_series_generate_scripts_job(new_job_id)
    assert res2["ok"] is True


def test_cancel_marks_remaining_items_cancelled(env, monkeypatch):
    client, factory = env
    db = factory()
    try:
        sid, ep_ids = _make_series(db, gen_concurrency=1, n_episodes=3)
    finally:
        db.close()
    r = client.post(f"/api/series/{sid}/scripts/generate", json={"episode_ids": ep_ids})
    job_id = r.json()["job_id"]

    import app.services.series.script_generation_service as gen_mod

    calls = {"n": 0}

    def fake_generate(wdb, episode_id, *, mode="generate", content=None):
        calls["n"] += 1
        # 第一集执行后请求取消（设置标志位，不重启服务）
        if calls["n"] == 1:
            job = wdb.get(Job, job_id)
            snap = dict(job.input_snapshot or {})
            snap["cancel_requested"] = True
            job.input_snapshot = snap
            wdb.commit()
        return {
            "episode_id": episode_id, "generation_status": "passed",
            "generation_round": 1, "report": {"passed": True, "issues": []},
        }

    monkeypatch.setattr(gen_mod, "generate_episode_script", fake_generate)
    from app.worker.series_novel_executor import execute_series_generate_scripts_job

    res = execute_series_generate_scripts_job(job_id)
    assert res["status"] == "cancelled"
    r = client.get(f"/api/series/{sid}/jobs/{job_id}")
    body = r.json()
    assert body["status"] == "cancelled"
    assert body["progress"]["cancelled"] == 2
    assert calls["n"] == 1


def test_queued_job_cancel_endpoint(env, monkeypatch):
    client, factory = env
    db = factory()
    try:
        sid, ep_ids = _make_series(db, n_episodes=2)
    finally:
        db.close()
    r = client.post(f"/api/series/{sid}/scripts/generate", json={"episode_ids": ep_ids})
    job_id = r.json()["job_id"]
    r = client.post(f"/api/series/{sid}/jobs/{job_id}/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert r.json()["progress"]["cancelled"] == 2


def test_429_retry_backoff_then_success(env, monkeypatch):
    _, factory = env
    db = factory()
    try:
        from app.services.series import continue_service

        sid, ep_ids = _make_series(db, n_episodes=1)
        s = db.get(Series, sid)
        ep = db.get(SeriesEpisode, ep_ids[0])
        project = continue_service.ensure_project(db, s, ep)
        db.commit()
        job = batch.create_batch_job(
            db, series=s, project_id=project.id, job_type="test_batch",
            params={}, items=[
                {"item_id": "ep:1", "kind": "episode", "episode_id": ep.id, "status": "pending"}
            ],
        )
        job_id = job.id
    finally:
        db.close()

    attempts = {"n": 0}

    class Retryable(Exception):
        status = 429

    def fake_task(wdb, item):
        attempts["n"] += 1
        if attempts["n"] < 2:
            raise Retryable("rate limited")
        return {"ok": True}

    res = batch.run_batch_job(job_id, task_fn=fake_task, error_code="test_failed")
    assert res["ok"] is True
    assert attempts["n"] == 2


def test_batch_analysis_blocked_until_assets_approved(env):
    """资产出图 → 存入公共资产库未完成时，批量分析必须被 409 拦住。"""
    client, factory = env
    db = factory()
    try:
        sid, ep_ids = _make_series(db, n_episodes=1, approved_asset=False)
        ep = db.get(SeriesEpisode, ep_ids[0])
        ep.generation_status = "confirmed"
        db.commit()
    finally:
        db.close()

    summary = client.get(f"/api/series/{sid}/workspace-summary").json()
    readiness = summary["asset_readiness"]
    assert readiness["total"] == 1
    assert readiness["approved"] == 0
    assert readiness["ready"] is False

    r = client.post(f"/api/series/{sid}/analysis/batch", json={"episode_ids": ep_ids})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "series_assets_not_ready"


def test_batch_analysis_skips_unconfirmed(env, monkeypatch):
    client, factory = env
    db = factory()
    try:
        sid, ep_ids = _make_series(db, n_episodes=2)
        ep1 = db.get(SeriesEpisode, ep_ids[0])
        ep2 = db.get(SeriesEpisode, ep_ids[1])
        ep1.generation_status = "confirmed"
        ep2.generation_status = "passed"
        # 给 ep1 一个可用的用户剧本版本，能通过预检查
        from app.services.series import script_submission_service
        from app.models import Project

        series = db.get(Series, sid)
        submission = script_submission_service.submit_user_script(
            db, series=series, episode=ep1, content="第1集\n场次1 夜·山门\n林动：你好。",
            title="一",
        )
        db.commit()
    finally:
        db.close()

    r = client.post(f"/api/series/{sid}/analysis/batch", json={"episode_ids": ep_ids})
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]

    import app.services.series.analysis_orchestrator as ao_mod

    monkeypatch.setattr(
        ao_mod, "start_analysis",
        lambda db, **kwargs: {"task_id": "tsk_1", "jobs": {"project_parse": "job_1"}},
    )
    from app.worker.series_novel_executor import execute_series_batch_analysis_job

    res = execute_series_batch_analysis_job(job_id)
    assert res["ok"] is True
    r = client.get(f"/api/series/{sid}/jobs/{job_id}")
    body = r.json()
    items = {i["episode_id"]: i for i in body["items"]}
    assert items[ep_ids[0]]["status"] == "succeeded"
    assert items[ep_ids[1]]["status"] == "skipped"
    assert items[ep_ids[1]]["reason"] == "generation_not_confirmed"
