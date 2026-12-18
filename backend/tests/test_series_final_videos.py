"""最终成片：聚合查询、整部 zip 下载、批量合成导出预检与执行。"""
import io
import zipfile
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import (
    Asset,
    Base,
    Composition,
    Export,
    Job,
    Project,
    Scene,
    Series,
    SeriesEpisode,
    Shot,
    ids,
)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'final.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    import app.worker.series_novel_executor as exec_mod

    monkeypatch.setattr(exec_mod, "SessionLocal", factory)
    import app.services.series.series_batch_job_service as batch

    monkeypatch.setattr(batch, "RETRY_BASE_DELAY_SECONDS", 0.01)

    import app.core.config as cfg_mod

    media_dir = tmp_path / "media"
    media_dir.mkdir()
    settings = cfg_mod.Settings(render_mock=True, media_dir=media_dir)
    monkeypatch.setattr(cfg_mod, "get_settings", lambda: settings)
    import app.services.series.final_video_service as fv_mod

    monkeypatch.setattr(fv_mod, "get_settings", lambda: settings)
    client = TestClient(app)
    yield client, factory, media_dir
    engine.dispose()


def _make_series(db, n_episodes=2, *, create_projects=True):
    now = datetime(2026, 12, 1)
    s = Series(
        id=ids.series_id(), name="最终成片测试", language="zh-CN", status="active",
        mainline_id="main", state_version=1, asset_library_version=1,
        target_episode_seconds=120, target_shots_min=1, target_shots_max=30,
        aspect_ratio="9:16", created_at=now, updated_at=now,
    )
    db.add(s)
    db.flush()
    eps = []
    for i in range(1, n_episodes + 1):
        project = None
        if create_projects:
            project = Project(
                id=ids.project_id(), name=f"第{i}集", creation_type="novel",
                aspect_ratio="9:16", status="active", created_at=now, updated_at=now,
            )
            db.add(project)
            db.flush()
        ep = SeriesEpisode(
            id=ids.series_episode_id(), series_id=s.id,
            project_id=project.id if project else None,
            project_episode_no=1 if project else None,
            episode_number=i, title=f"标题{i}", chapter_title=f"章节{i}",
            chapter_text=f"第{i}章正文", chapter_hash=f"h{i}",
            source_kind="import", content_kind="novel",
            generation_status="confirmed", generation_round=1, is_stale=False,
            script_status="confirmed", production_status="completed",
            continuity_status="not_checked", narrative_status="confirmed",
            knowledge_status="knowledge_confirmed", mainline_id="main",
            created_at=now, updated_at=now,
        )
        db.add(ep)
        eps.append(ep)
    db.commit()
    return s.id, eps


def _add_final_export(
    db, media_dir, project_id, episode_no, filename, content=b"video",
    *, export_status="done", offset_minutes=0, comp_episode="__default__",
):
    now = datetime(2026, 12, 1, 10, 0) + timedelta(minutes=offset_minutes)
    media_dir.mkdir(parents=True, exist_ok=True)
    file_path = media_dir / filename
    file_path.write_bytes(content)
    comp_ep = episode_no if comp_episode == "__default__" else comp_episode
    comp = Composition(
        id=ids.composition_id(), project_id=project_id, episode=comp_ep,
        status="done", stale=False, file_path=str(file_path), duration=12.5,
        created_at=now,
    )
    db.add(comp)
    db.flush()
    export = Export(
        id=ids.export_id(), project_id=project_id, composition_id=comp.id,
        format="mp4", delivery_profile="standard", file_name=filename,
        size=len(content), status=export_status, created_at=now,
    )
    db.add(export)
    db.commit()
    return export, comp


def _add_ready_shots(db, project_id, *, episode_no=1, shot_status="done", with_clip=True):
    scene = Scene(
        id=ids.scene_id(), project_id=project_id, episode=episode_no, seq=1,
        title="场景1", created_at=datetime(2026, 12, 1), updated_at=datetime(2026, 12, 1),
    )
    db.add(scene)
    db.flush()
    shot = Shot(
        id=ids.shot_id(), scene_id=scene.id, episode=episode_no, seq=1,
        shot_kind="single", duration=3, status=shot_status,
        created_at=datetime(2026, 12, 1), updated_at=datetime(2026, 12, 1),
    )
    db.add(shot)
    db.flush()
    if with_clip:
        job = Job(
            id=ids.job_id(), project_id=project_id, shot_id=shot.id,
            job_type="generate_clip", status="succeeded",
            created_at=datetime(2026, 12, 1, 9, 0),
        )
        db.add(job)
        db.flush()
        db.add(
            Asset(
                id=ids.asset_id(), project_id=project_id, asset_type="clip",
                name="shot clip", version=1, source_job_id=job.id,
                entity_type="shot", entity_id=shot.id,
                file_path=f"/tmp/{shot.id}.mp4",
            )
        )
    db.commit()
    return shot


def test_final_videos_list_fallback_and_badge(env):
    client, factory, media_dir = env
    db = factory()
    try:
        sid, eps = _make_series(db, n_episodes=3, create_projects=True)
        # 第 3 集无工作空间 → missing
        db.get(SeriesEpisode, eps[2].id).project_id = None
        db.commit()
        exp1, _c1 = _add_final_export(db, media_dir, eps[0].project_id, 1, "ep1.mp4", b"one")
        # 第 2 集：集号不匹配（composition.episode=None 整部合成），应回退到该 Project 最新导出
        db.get(SeriesEpisode, eps[1].id).project_episode_no = 2
        db.commit()
        exp2, _c2 = _add_final_export(
            db, media_dir, eps[1].project_id, 2, "ep2.mp4", b"two", comp_episode=None
        )
        # 第 1 集追加一条更新的失败任务：应保留旧成片并带 failed 角标
        db.add(
            Job(
                id=ids.job_id(), project_id=eps[0].project_id, job_type="export",
                status="failed", error_code="comfy_execution_error",
                error_msg="导出封装失败", created_at=datetime(2026, 12, 2, 9, 0),
            )
        )
        db.commit()
    finally:
        db.close()

    r = client.get(f"/api/series/{sid}/final-videos")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["aspect_ratio"] == "9:16"
    assert body["total"] == 3
    assert body["ready_count"] == 2
    items = body["items"]
    assert [i["episode_number"] for i in items] == [1, 2, 3]

    first = items[0]
    assert first["status"] == "ready"
    assert first["badge"] == "failed"
    assert first["error"] == "导出封装失败"
    assert first["export"]["export_id"] == exp1.id
    assert first["export"]["duration"] == 12.5
    assert first["export"]["preview_url"] == "/api/media/ep1.mp4"
    assert first["export"]["download_url"] == f"/api/exports/{exp1.id}/download"

    second = items[1]
    assert second["status"] == "ready"
    assert second["export"]["export_id"] == exp2.id
    assert second["badge"] is None

    third = items[2]
    assert third["status"] == "missing"
    assert third["export"] is None


def test_download_all_zip(env):
    client, factory, media_dir = env
    db = factory()
    try:
        sid, eps = _make_series(db, n_episodes=2)
        _add_final_export(db, media_dir, eps[0].project_id, 1, "v1.mp4", b"video-one")
        _add_final_export(db, media_dir, eps[1].project_id, 1, "v2.mp4", b"video-two")
        empty_sid, _ = _make_series(db, n_episodes=1)
    finally:
        db.close()

    r = client.get(f"/api/series/{sid}/final-videos/download-all")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/zip")
    assert "filename*=UTF-8''" in r.headers["content-disposition"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = sorted(zf.namelist())
    assert names == ["第01集_章节1.mp4", "第02集_章节2.mp4"]
    assert zf.read("第01集_章节1.mp4") == b"video-one"
    assert zf.read("第02集_章节2.mp4") == b"video-two"

    r2 = client.get(f"/api/series/{empty_sid}/final-videos/download-all")
    assert r2.status_code == 400


def test_batch_plan_skip_reasons(env):
    client, factory, media_dir = env
    db = factory()
    try:
        sid, eps = _make_series(db, n_episodes=6)
        # ep1：镜头就绪且有 clip → process
        _add_ready_shots(db, eps[0].project_id)
        # ep2：已有成片 → final_exists
        _add_final_export(db, media_dir, eps[1].project_id, 1, "done.mp4")
        # ep3：无工作空间 → project_not_created
        db.get(SeriesEpisode, eps[2].id).project_id = None
        db.commit()
        # ep4：待审核超容差镜头 → review_required
        _add_ready_shots(db, eps[3].project_id, shot_status="review")
        # ep5：镜头完成但缺 clip 产物 → output_missing
        _add_ready_shots(db, eps[4].project_id, with_clip=False)
        # ep6：没有镜头 → no_shots
    finally:
        db.close()

    r = client.get(f"/api/series/{sid}/final-videos/batch-plan")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["process_count"] == 1
    assert body["skip_count"] == 5
    by_ep = {i["episode_number"]: i for i in body["items"]}
    assert by_ep[1]["action"] == "process"
    assert by_ep[2]["reason"] == "final_exists"
    assert by_ep[3]["reason"] == "project_not_created"
    assert by_ep[4]["reason"] == "review_required"
    assert by_ep[5]["reason"] == "output_missing"
    assert by_ep[6]["reason"] == "no_shots"


def test_batch_compose_job_executes_serial_flow(env, monkeypatch):
    client, factory, media_dir = env
    db = factory()
    try:
        sid, eps = _make_series(db, n_episodes=2)
        _add_ready_shots(db, eps[0].project_id)
        db.get(Project, eps[0].project_id).status = "draft"
        db.commit()
        # ep2 已有成片 → 不进入批量任务
        _add_final_export(db, media_dir, eps[1].project_id, 1, "exists.mp4")
    finally:
        db.close()

    r = client.post(f"/api/series/{sid}/final-videos/batch-compose")
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["job_id"]
    assert body["episode_count"] == 1
    assert body["skipped"] == 1
    job_id = body["job_id"]

    import app.worker.series_novel_executor as exec_mod

    calls = []

    def fake_wait(child_job_id, *, parent_job_id, timeout):
        s = factory()
        try:
            child = s.get(Job, child_job_id)
            calls.append((child.job_type, dict(child.params or {})))
            if child.job_type == "compose":
                child.status = "succeeded"
                child.result = {"composition_id": "cmp_fake"}
            else:
                child.status = "succeeded"
                child.result = {"export_id": "exp_fake"}
            s.commit()
            return "succeeded", None, dict(child.result)
        finally:
            s.close()

    monkeypatch.setattr(exec_mod, "_wait_compose_export_child", fake_wait)
    res = exec_mod.execute_series_batch_compose_export_job(job_id)
    assert res["ok"] is True, res
    assert res["succeeded"] == 1
    assert [c[0] for c in calls] == ["compose", "export"]
    assert calls[0][1]["episode"] == 1
    assert calls[1][1]["composition_id"] == "cmp_fake"

    job_r = client.get(f"/api/series/{sid}/jobs/{job_id}")
    assert job_r.status_code == 200
    payload = job_r.json()
    assert payload["status"] == "succeeded"
    item = payload["items"][0]
    assert item["status"] == "succeeded"
    assert item["output"]["export_id"] == "exp_fake"

    db = factory()
    try:
        project = db.get(Project, eps[0].project_id)
        assert project.status == "active"
        child_jobs = (
            db.query(Job)
            .filter(Job.project_id == eps[0].project_id, Job.job_type.in_(("compose", "export")))
            .order_by(Job.created_at.asc())
            .all()
        )
        assert len(child_jobs) == 2
    finally:
        db.close()


def test_batch_compose_failure_marks_item_failed(env, monkeypatch):
    client, factory, _media_dir = env
    db = factory()
    try:
        sid, eps = _make_series(db, n_episodes=1)
        _add_ready_shots(db, eps[0].project_id)
    finally:
        db.close()

    r = client.post(f"/api/series/{sid}/final-videos/batch-compose")
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]

    import app.worker.series_novel_executor as exec_mod

    def fake_wait(child_job_id, *, parent_job_id, timeout):
        s = factory()
        try:
            child = s.get(Job, child_job_id)
            child.status = "failed"
            child.error_msg = "合成前校验未通过: 镜头缺少视频产物"
            s.commit()
            return "failed", child.error_msg, None
        finally:
            s.close()

    monkeypatch.setattr(exec_mod, "_wait_compose_export_child", fake_wait)
    res = exec_mod.execute_series_batch_compose_export_job(job_id)
    assert res["failed"] == 1

    job_r = client.get(f"/api/series/{sid}/jobs/{job_id}")
    payload = job_r.json()
    assert payload["status"] == "failed"
    assert payload["items"][0]["status"] == "failed"
    assert "镜头缺少视频产物" in payload["items"][0]["error"]

    retry_r = client.post(f"/api/series/{sid}/jobs/{job_id}/retry-failed")
    assert retry_r.status_code == 201, retry_r.text
    assert retry_r.json()["retried"] == 1
