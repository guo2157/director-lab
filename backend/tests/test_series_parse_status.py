"""`project_parse_status` 派生口径回归（三集自测暴露）。

真实故障：系列单集项目里 script_agent 失败（集标记与大纲口径不一致）后，
旧实现只看 `Project.current_parse_version_id`，界面显示「未开始」；
只看 candidate ParseVersion 又会把失败显示成「待审核」。正确口径：
确认指针 → 在途任务 → 最近任务失败且无完整版本 → 待审核 → 未开始。
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, Job, ParseVersion

SCRIPT = """第二集 铜哨
场景一：老城巷口。清晨。林夜吹响铜哨。
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'parse_status.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    client = TestClient(app)
    yield client, factory
    engine.dispose()


def _bootstrap(client, factory):
    series = client.post("/api/series", json={"name": "解析状态回归"}).json()
    ep = client.post(
        f"/api/series/{series['id']}/episodes",
        json={"episode_number": 1, "title": "第1集"},
    ).json()
    r = client.post(
        f"/api/series/{series['id']}/episodes/{ep['id']}/script-versions",
        json={"content": SCRIPT, "client_request_id": "ps-1"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    return series["id"], ep["id"], body["project_id"], body["project_script_version_id"]


def _parse_status(client, series_id: str) -> str:
    body = client.get(f"/api/series/{series_id}/workspace-summary").json()
    return body["episodes"][0]["project_parse_status"]


def _add_job(factory, project_id: str, status: str) -> str:
    db = factory()
    try:
        job = Job(
            project_id=project_id,
            job_type="script_agent",
            status=status,
            params={},
            created_at=__import__("datetime").datetime.now(),
        )
        db.add(job)
        db.commit()
        return job.id
    finally:
        db.close()


def _add_parse_version(
    factory, project_id: str, script_version_id: str, *, completion: str | None
) -> None:
    from datetime import datetime

    db = factory()
    try:
        db.add(
            ParseVersion(
                id=f"pv_test_{completion or 'none'}_{project_id[-6:]}",
                project_id=project_id,
                script_version_id=script_version_id,
                version=1,
                status="candidate",
                completion_status=completion,
                created_at=datetime.now(),
            )
        )
        db.commit()
    finally:
        db.close()


def test_failed_parse_with_incomplete_candidate_is_reported_failed(env):
    client, factory = env
    series_id, _episode_id, project_id, sv_id = _bootstrap(client, factory)
    _add_job(factory, project_id, "failed")
    _add_parse_version(factory, project_id, sv_id, completion=None)
    assert _parse_status(client, series_id) == "failed"


def test_running_job_wins_over_failed_history(env):
    client, factory = env
    series_id, _episode_id, project_id, _sv_id = _bootstrap(client, factory)
    _add_job(factory, project_id, "failed")
    _add_job(factory, project_id, "queued")
    assert _parse_status(client, series_id) == "analyzing"


def test_complete_candidate_is_review_not_failed(env):
    client, factory = env
    series_id, _episode_id, project_id, sv_id = _bootstrap(client, factory)
    # 失败任务之后又有一次成功解析（完整版本）：不能被旧失败状态污染
    _add_job(factory, project_id, "failed")
    _add_parse_version(factory, project_id, sv_id, completion="complete")
    assert _parse_status(client, series_id) == "review"


def test_no_job_and_no_version_is_not_started(env):
    client, factory = env
    series_id, _episode_id, _project_id, _sv_id = _bootstrap(client, factory)
    assert _parse_status(client, series_id) == "not_started"


def test_newer_candidate_after_confirmed_is_review(env):
    """重传剧本重新解析：已确认指针仍然存在时，新候选必须显示待确认而不是已确认。"""
    from datetime import datetime, timedelta

    from app.models import Project

    client, factory = env
    series_id, _episode_id, project_id, sv_id = _bootstrap(client, factory)
    now = datetime.now()
    db = factory()
    try:
        old = ParseVersion(
            id="pv_old_confirmed",
            project_id=project_id,
            script_version_id=sv_id,
            version=1,
            status="current",
            completion_status="complete",
            created_at=now - timedelta(minutes=5),
        )
        new = ParseVersion(
            id="pv_new_candidate",
            project_id=project_id,
            script_version_id=sv_id,
            version=2,
            status="candidate",
            completion_status="complete",
            created_at=now,
        )
        db.add_all([old, new])
        project = db.get(Project, project_id)
        project.current_parse_version_id = old.id
        db.commit()
    finally:
        db.close()

    assert _parse_status(client, series_id) == "review"


def test_running_job_wins_over_confirmed_pointer(env):
    """重新解析进行中：即使旧版本已确认，也必须显示解析中。"""
    from datetime import datetime

    from app.models import Project

    client, factory = env
    series_id, _episode_id, project_id, sv_id = _bootstrap(client, factory)
    db = factory()
    try:
        confirmed = ParseVersion(
            id="pv_confirmed_running",
            project_id=project_id,
            script_version_id=sv_id,
            version=1,
            status="current",
            completion_status="complete",
            created_at=datetime.now(),
        )
        db.add(confirmed)
        project = db.get(Project, project_id)
        project.current_parse_version_id = confirmed.id
        db.commit()
    finally:
        db.close()
    _add_job(factory, project_id, "running")
    assert _parse_status(client, series_id) == "analyzing"
