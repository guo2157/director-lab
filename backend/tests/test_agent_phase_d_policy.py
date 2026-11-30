"""Phase D D1 验收：项目级审核开关（review_policy）。"""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base


@pytest.fixture()
def api(tmp_path, monkeypatch):
    # 本文件验证的是「正式产品默认开启审核」这一语义。tests/conftest.py 为兼容大量
    # Phase C 时期旧用例，把测试环境的 DLAB_REVIEW_POLICY_NEW_PROJECT_DEFAULT 设成了
    # false；这里显式改回 true，断言仍然针对真实的产品默认值，一条不减。
    from app.core.config import clear_settings_cache

    monkeypatch.setenv("DLAB_REVIEW_POLICY_NEW_PROJECT_DEFAULT", "true")
    clear_settings_cache()
    engine = make_engine(f"sqlite:///{tmp_path / 'policy.db'}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    try:
        yield TestClient(app), factory
    finally:
        clear_settings_cache()


def _create(client) -> str:
    r = client.post("/api/projects", json={"name": "审核开关测试", "aspect_ratio": "9:16"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _seed_assets(factory, project_id: str) -> None:
    from app.models import Asset, Character, ids

    db = factory()
    try:
        portrait = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="character",
            name="角色1",
            version=1,
            validity="current",
            file_path="data/media/char1.png",
        )
        keyframe = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="keyframe",
            name="第1镜",
            version=1,
            validity="current",
            file_path="data/media/kf1.png",
        )
        db.add_all([portrait, keyframe])
        db.flush()
        db.add(
            Character(
                id=ids.character_id(),
                project_id=project_id,
                name="角色1",
                portrait_asset_id=portrait.id,
            )
        )
        db.commit()
    finally:
        db.close()


def test_missing_key_means_off():
    from app.services.review_policy import get_review_policy

    now = datetime.now()
    from app.models import Project

    for settings in (None, {}, {"review_policy": None}, {"review_policy": {}}):
        p = Project(
            id="prj_legacy",
            name="存量项目",
            aspect_ratio="9:16",
            creation_type="script",
            settings=settings,
            created_at=now,
            updated_at=now,
        )
        assert get_review_policy(p).to_dict() == {"asset_review": False, "keyframe_review": False}


def test_new_project_default_on(api):
    client, factory = api
    pid = _create(client)
    assert client.get(f"/api/projects/{pid}/review-policy").json() == {
        "project_id": pid,
        "asset_review": True,
        "keyframe_review": True,
    }
    assert client.get(f"/api/projects/{pid}").json()["review_policy"] == {
        "asset_review": True,
        "keyframe_review": True,
    }

    # 第二条正式创建路径：流程工具
    from app.models import Project
    from app.services import pipeline_tools

    db = factory()
    try:
        out = pipeline_tools.tool_create_project(db, name="工具建项目", aspect_ratio="16:9")
        project = db.get(Project, out["project_id"])
        assert project.settings["review_policy"]["asset_review"] is True
        assert project.settings["review_policy"]["keyframe_review"] is True
    finally:
        db.close()


def test_draft_project_off(api):
    _, factory = api
    from app.services import quickgen
    from app.services.review_policy import get_review_policy

    db = factory()
    try:
        project = quickgen.get_or_create_quickgen_project(db)
        assert get_review_policy(project).to_dict() == {
            "asset_review": False,
            "keyframe_review": False,
        }
    finally:
        db.close()


def test_enable_requires_confirm_and_reports_impact(api):
    client, factory = api
    pid = _create(client)
    # 先关闭（默认开启 → 关闭随时允许）
    r = client.put(f"/api/projects/{pid}/review-policy", json={"asset_review": False, "keyframe_review": False})
    assert r.status_code == 200, r.text
    assert r.json()["review_policy"] == {"asset_review": False, "keyframe_review": False}

    _seed_assets(factory, pid)

    r = client.put(f"/api/projects/{pid}/review-policy", json={"asset_review": True, "keyframe_review": True})
    body = r.json()
    assert body["requires_confirm"] is True
    assert body["impact"] == {"pending_assets": 1, "pending_keyframes": 1}
    assert body["review_policy"] == {"asset_review": False, "keyframe_review": False}

    r = client.put(
        f"/api/projects/{pid}/review-policy",
        json={"asset_review": True, "keyframe_review": True, "confirm": True},
    )
    body = r.json()
    assert body["requires_confirm"] is False
    assert body["review_policy"] == {"asset_review": True, "keyframe_review": True}
    assert client.get(f"/api/projects/{pid}/review-policy").json()["asset_review"] is True


def test_disable_anytime(api):
    client, _ = api
    pid = _create(client)
    r = client.put(f"/api/projects/{pid}/review-policy", json={"asset_review": False})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["requires_confirm"] is False
    assert body["review_policy"] == {"asset_review": False, "keyframe_review": True}


def test_policy_event_written(api):
    client, factory = api
    pid = _create(client)
    client.put(f"/api/projects/{pid}/review-policy", json={"asset_review": False})

    from app.models import WorkspaceEvent

    db = factory()
    try:
        events = (
            db.query(WorkspaceEvent)
            .filter(WorkspaceEvent.event_type == "review.policy_updated")
            .all()
        )
        assert len(events) == 1
        assert events[0].project_id == pid
        assert events[0].payload == {"project_id": pid, "asset_review": False, "keyframe_review": True}
    finally:
        db.close()
