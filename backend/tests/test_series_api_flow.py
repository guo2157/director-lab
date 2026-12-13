"""系列重构 HTTP 层流程：孵化 → 确认设定 → 创作第 1 集 → 门禁。"""
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base

READY_BIBLE = {
    "schema": 2,
    "logline": {"value": "调香师追查姐姐失踪", "origin": "user", "locked": True},
    "core_conflict": {"value": "真相与亲情", "origin": "user", "locked": True},
    "characters": [
        {
            "key": "c_01",
            "name": "林夏",
            "identity": "调香师",
            "role": "protagonist",
            "origin": "user",
            "locked": True,
        }
    ],
}


def test_http_incubation_to_first_episode(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'series_api.db'}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    client = TestClient(app)
    r = client.post("/api/series", json={"name": "HTTP 流程系列", "idea": "一句话创意"})
    assert r.status_code == 201, r.text
    series = r.json()
    sid = series["id"]
    assert series["setup_status"] == "incubating"
    assert series["aspect_ratio"] == "9:16"

    incubation = client.get(f"/api/series/{sid}/incubation").json()
    assert len(incubation["messages"]) == 1
    assert incubation["messages"][0]["role"] == "user"
    assert incubation["ready"] is False

    action = client.get(f"/api/series/{sid}/next-action").json()
    assert action["action"] == "incubate"

    r = client.put(f"/api/series/{sid}/bible/draft", json={"content": READY_BIBLE})
    assert r.status_code == 200, r.text
    assert r.json()["ready"] is True

    r = client.post(f"/api/series/{sid}/bible/confirm", json={})
    assert r.status_code == 200, r.text
    assert r.json()["setup_status"] == "ready"

    action = client.get(f"/api/series/{sid}/next-action").json()
    assert action["action"] == "create_first"
    assert action["label"] == "创作第 1 集"

    page = client.get(f"/api/series/{sid}/episodes/by-number/1").json()
    assert page["exists"] is False
    assert page["mode"] == "first"
    assert page["setup_status"] == "ready"

    r = client.post(f"/api/series/{sid}/episodes/first", json={"mode": "ai", "idea": "开场"})
    assert r.status_code == 202, r.text
    created = r.json()
    assert created["episode_number"] == 1
    assert created["task_id"]

    action = client.get(f"/api/series/{sid}/next-action").json()
    assert action["action"] == "wait"
    assert action["task_id"] == created["task_id"]

    # 并发提交：同一集已有活动任务时硬阻断
    r = client.post(f"/api/series/{sid}/episodes/first", json={"mode": "ai"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "EPISODE_ALREADY_RUNNING"

    r = client.post(f"/api/series/{sid}/episodes/next", json={"idea": "第二集"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "EPISODE_ALREADY_RUNNING"

    # 集号不存在且超过下一集号：非法
    r = client.get(f"/api/series/{sid}/episodes/by-number/3")
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "EPISODE_SEQUENCE_INVALID"
