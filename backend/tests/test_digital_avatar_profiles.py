"""数字人档案库 CRUD 验收（/api/mv/digital/avatars）。"""
from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models import Base
from app.models.audio import VoiceLibrary
from app.mv import avatars


def _png(name: str = "x.png", size=(512, 512), color=(30, 60, 90)):
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    buf.seek(0)
    return (name, buf, "image/png")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'avatars.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(data_dir=tmp_path, media_dir=media_dir, render_mock=True, mv_tool_enabled=True)
    import app.core.database as db_mod
    from app.main import app

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    monkeypatch.setattr("app.core.database.get_db", db_mod.get_db)
    monkeypatch.setattr(avatars, "get_settings", lambda: settings)
    db = factory()
    db.add(VoiceLibrary(
        id="vl_1", name="预设音色", source_type="preset", enabled=True,
        language="Chinese", gender_presentation="female", description="",
        speaker_id="Vivian", voice_code="Vivian",
    ))
    db.commit()
    db.close()
    from app.core.database import get_db

    def _override():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override
    try:
        yield TestClient(app), factory, media_dir
    finally:
        app.dependency_overrides.clear()


def test_create_requires_portrait_or_composite(client):
    http, _factory, _media = client
    resp = http.post("/api/mv/digital/avatars", data={"name": "无图档案"})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "avatar_portrait_required"
    assert http.post("/api/mv/digital/avatars", data={"name": " "}).json()["detail"]["code"] == "avatar_name_required"


def test_create_list_get_and_files(client):
    http, _factory, media_dir = client
    resp = http.post(
        "/api/mv/digital/avatars",
        data={"name": "科学讲解员", "visual_prompt": "正面中近景", "voice_library_id": "vl_1"},
        files=[("portrait", _png("portrait.png")), ("composite", _png("full.png", color=(200, 200, 200)))],
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    profile_id = body["id"]
    assert body["name"] == "科学讲解员" and body["status"] == "ready"
    assert body["voice_library_id"] == "vl_1"
    assert body["has_portrait"] and body["has_composite"] and not body["has_default_scene"]
    assert "portrait" in body["image_urls"] and "composite" in body["image_urls"]

    listed = http.get("/api/mv/digital/avatars").json()["items"]
    assert [item["id"] for item in listed] == [profile_id]

    fetched = http.get(f"/api/mv/digital/avatars/{profile_id}")
    assert fetched.status_code == 200 and fetched.json()["name"] == "科学讲解员"

    image = http.get(f"/api/mv/digital/avatars/{profile_id}/image/portrait")
    assert image.status_code == 200 and image.headers["content-type"].startswith("image/")
    assert http.get(f"/api/mv/digital/avatars/{profile_id}/image/default_scene").status_code == 404

    # 文件落在 media/mv/avatars/<id>/
    saved = media_dir / "mv" / "avatars" / profile_id
    assert any(p.is_file() for p in saved.iterdir())


def test_duplicate_name_and_unknown_voice_rejected(client):
    http, _factory, _media = client
    payload = {"name": "重复档案"}
    first = http.post("/api/mv/digital/avatars", data=payload, files=[("portrait", _png())])
    assert first.status_code == 201
    second = http.post("/api/mv/digital/avatars", data=payload, files=[("portrait", _png())])
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "avatar_name_exists"
    missing_voice = http.post(
        "/api/mv/digital/avatars",
        data={"name": "缺音色", "voice_library_id": "vl_missing"},
        files=[("portrait", _png())],
    )
    assert missing_voice.status_code == 404
    assert missing_voice.json()["detail"]["code"] == "voice_library_not_found"


def test_patch_replaces_image_and_drop_bad_upload(client, tmp_path):
    http, _factory, _media_dir = client
    created = http.post(
        "/api/mv/digital/avatars", data={"name": "待更新"}, files=[("portrait", _png())]
    ).json()
    profile_id = created["id"]
    old_portrait = created["image_urls"]["portrait"]

    updated = http.patch(
        f"/api/mv/digital/avatars/{profile_id}",
        data={"name": "已更新", "visual_prompt": "新的描述"},
        files=[("default_scene", _png("scene.png", color=(10, 200, 10)))],
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["name"] == "已更新" and body["has_default_scene"] is True
    assert body["image_urls"]["portrait"] == old_portrait  # 未替换的槽位保持

    bad = http.patch(
        f"/api/mv/digital/avatars/{profile_id}",
        files=[("portrait", ("bad.txt", io.BytesIO(b"not image"), "text/plain"))],
    )
    assert bad.status_code == 422


def test_archive_hides_and_get_returns_404(client):
    http, _factory, _media = client
    profile_id = http.post(
        "/api/mv/digital/avatars", data={"name": "将归档"}, files=[("portrait", _png())]
    ).json()["id"]
    resp = http.delete(f"/api/mv/digital/avatars/{profile_id}")
    assert resp.status_code == 200 and resp.json()["archived"] is True
    assert http.get(f"/api/mv/digital/avatars/{profile_id}").status_code == 404
    assert http.get("/api/mv/digital/avatars").json()["items"] == []
    # 归档后名称可复用
    again = http.post(
        "/api/mv/digital/avatars", data={"name": "将归档"}, files=[("portrait", _png())]
    )
    assert again.status_code == 201
