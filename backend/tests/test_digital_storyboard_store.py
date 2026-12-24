"""分镜/字幕落库与编辑（digital_shot / digital_caption）。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Base
from app.models.digital import DigitalShot
from app.models.mv import MvTask
from app.mv import api as mv_api
from app.mv import storyboard_store


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'sb.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    for task_id, task_type, duration in (
        ("task_digital", "digital", 12_000),
        ("task_mv", "mv", 12_000),
    ):
        db.add(
            MvTask(
                id=task_id, machine_id="test-machine", task_type=task_type,
                status="generating_keyframes", aspect_ratio="9:16",
                fingerprint="f" * 64, audio_duration_ms=duration, audio_path="a.wav",
                audio_hash="h" * 64,
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
    db.commit()
    db.close()

    from app.core.database import get_db

    def _override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(mv_api.router)
    app.dependency_overrides[get_db] = _override
    monkeypatch.setattr("app.core.machine.get_machine_id", lambda: "test-machine")
    monkeypatch.setattr("app.mv.service.get_machine_id", lambda: "test-machine")
    return TestClient(app), factory


def _shots():
    return [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 6000, "script_text": "开场讲解",
         "visual_brief": "主播", "caption_text": "开场讲解"},
        {"shot_type": "broll_image", "start_ms": 6000, "end_ms": 12000, "script_text": "原子结构示意",
         "visual_brief": "示意图", "caption_text": "原子结构示意",
         "asset_requests": [{"asset_type": "illustration", "name": "原子结构", "description": ""}]},
    ]


def test_put_then_get_storyboard(env):
    client, _factory = env
    saved = client.put("/api/mv/tasks/task_digital/storyboard", json={"shots": _shots()})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert [s["seq"] for s in body["shots"]] == [1, 2]
    assert body["shots"][1]["asset_requests"][0]["name"] == "原子结构"
    assert len(body["captions"]) == 2
    assert "00:00:06,000 --> 00:00:12,000" in body["captions_srt"]
    assert body["captions"][0]["source"] == "tts"

    fetched = client.get("/api/mv/tasks/task_digital/storyboard").json()
    assert [s["shot_type"] for s in fetched["shots"]] == ["presenter", "broll_image"]
    assert fetched["shots"][0]["status"] == "planned"


def test_put_rejects_invalid_timeline_and_keeps_old(env):
    client, _factory = env
    client.put("/api/mv/tasks/task_digital/storyboard", json={"shots": _shots()})
    bad = _shots()
    bad[1]["start_ms"] = 5000  # 与第 1 镜重叠
    resp = client.put("/api/mv/tasks/task_digital/storyboard", json={"shots": bad})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "digital_timeline_overlap"
    # 旧分镜未被破坏
    assert len(client.get("/api/mv/tasks/task_digital/storyboard").json()["shots"]) == 2


def test_put_requires_shot_and_valid_captions(env):
    client, _factory = env
    empty = client.put("/api/mv/tasks/task_digital/storyboard", json={"shots": []})
    assert empty.status_code == 422
    assert empty.json()["detail"]["code"] == "digital_shots_required"
    bad_caption = client.put(
        "/api/mv/tasks/task_digital/storyboard",
        json={"shots": _shots(), "captions": [{"text": "越界", "start_ms": 11_000, "end_ms": 13_000}]},
    )
    assert bad_caption.status_code == 422
    assert bad_caption.json()["detail"]["code"] == "digital_timeline_out_of_range"


def test_non_digital_task_rejected(env):
    client, _factory = env
    resp = client.get("/api/mv/tasks/task_mv/storyboard")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "digital_task_required"
    missing = client.get("/api/mv/tasks/nope/storyboard")
    assert missing.status_code == 404


def test_patch_shot_edits_and_revalidates(env):
    client, factory = env
    saved = client.put("/api/mv/tasks/task_digital/storyboard", json={"shots": _shots()}).json()
    shot_id = saved["shots"][1]["id"]

    patched = client.patch(
        f"/api/mv/tasks/task_digital/shots/{shot_id}",
        json={"shot_type": "title_card", "visual_brief": "章节标题：原子结构"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["shot_type"] == "title_card"
    plan = client.get("/api/mv/tasks/task_digital/storyboard").json()
    assert plan["shots"][1]["shot_type"] == "title_card"

    bad = client.patch(f"/api/mv/tasks/task_digital/shots/{shot_id}", json={"end_ms": 2000})
    assert bad.status_code == 422, bad.text
    unsupported = client.patch(
        f"/api/mv/tasks/task_digital/shots/{shot_id}", json={"status": "ready"}
    )
    assert unsupported.status_code == 422
    assert unsupported.json()["detail"]["code"] == "digital_shot_field_unsupported"

    db = factory()
    assert db.query(DigitalShot).filter(DigitalShot.task_id == "task_digital").count() == 2
    db.close()


def test_save_plan_requires_audio_duration(env):
    _client, factory = env
    db = factory()
    task = db.get(MvTask, "task_digital")
    task.audio_duration_ms = 0
    db.commit()
    with pytest.raises(Exception) as exc:
        storyboard_store.save_plan(db, task, _shots())
    assert getattr(exc.value, "detail", {}).get("code") == "digital_timeline_invalid"
    db.close()


def test_plan_endpoint_generates_and_saves_storyboard(env):
    _client, factory = env

    db = factory()
    task = db.get(MvTask, "task_digital")
    task.lyrics = "今天我们来认识原子的基本结构。原子由原子核和核外电子组成。"
    db.commit()
    db.close()

    client, _ = env
    resp = client.post("/api/mv/tasks/task_digital/storyboard/plan?use_llm=false")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "fallback"
    assert body["shots"] and body["shots"][0]["shot_type"] == "presenter"
    assert body["shots"][0]["start_ms"] == 0 and body["shots"][-1]["end_ms"] == 12000
    assert body["captions"] and body["captions"][0]["text"]

    # 已落库，可再次读取
    fetched = client.get("/api/mv/tasks/task_digital/storyboard").json()
    assert len(fetched["shots"]) == len(body["shots"])

    # MV 任务不可用
    assert client.post("/api/mv/tasks/task_mv/storyboard/plan?use_llm=false").status_code == 422

    # 无文案时报 422
    db = factory()
    task = db.get(MvTask, "task_digital")
    task.lyrics = ""
    db.commit()
    db.close()
    empty = client.post("/api/mv/tasks/task_digital/storyboard/plan?use_llm=false")
    assert empty.status_code == 422
    assert empty.json()["detail"]["code"] == "digital_script_required"


def test_captions_replace_and_patch(env):
    client, _factory = env
    created = client.put("/api/mv/tasks/task_digital/captions", json={
        "captions": [
            {"start_ms": 0, "end_ms": 2000, "text": "第一句"},
            {"start_ms": 2000, "end_ms": 4000, "text": "第二句"},
        ]
    })
    assert created.status_code == 200, created.text
    caps = created.json()["captions"]
    assert [c["text"] for c in caps] == ["第一句", "第二句"]

    target = caps[1]["id"]
    patched = client.patch(f"/api/mv/tasks/task_digital/captions/{target}", json={
        "text": "改过的第二句", "enabled": False,
    })
    assert patched.status_code == 200, patched.text
    after = patched.json()["captions"]
    assert after[1]["text"] == "改过的第二句" and after[1]["enabled"] is False
    assert after[0]["text"] == "第一句"

    # 改成重叠时间 → 整轨校验拒绝
    overlap = client.patch(f"/api/mv/tasks/task_digital/captions/{after[1]['id']}", json={"start_ms": 1500})
    assert overlap.status_code == 422
    assert overlap.json()["detail"]["code"] == "digital_caption_overlap"

    # 未知字段 / 不存在字幕
    bad_field = client.patch(f"/api/mv/tasks/task_digital/captions/{after[1]['id']}", json={"style_json": {}})
    assert bad_field.status_code == 422
    assert bad_field.json()["detail"]["code"] == "digital_caption_field_unsupported"
    missing = client.patch("/api/mv/tasks/task_digital/captions/dcp_missing", json={"text": "x"})
    assert missing.status_code == 404


def test_captions_replace_rejects_out_of_range(env):
    client, _factory = env
    resp = client.put("/api/mv/tasks/task_digital/captions", json={
        "captions": [{"start_ms": 0, "end_ms": 999999, "text": "越界"}]
    })
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "digital_timeline_out_of_range"
