"""DELETE /api/characters/{id} 依赖清理与引用保护（回归）。

背景：删除接口原先只检查 Shot 引用，角色一旦配置过音色（voice_profile.character_id
存在外键），提交删除时 SQLite 抛 FOREIGN KEY constraint failed → 500。
修复后：自有配置（voice_profile / character_prop_binding）随角色删除；
被镜头或音频片段引用时明确 409 asset_in_use。
"""
import pytest
from fastapi.testclient import TestClient

from app.core.database import make_engine
from app.main import app
from app.models import Base


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    engine = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod

    new_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", new_session)
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    import app.core.config as cfg_mod

    monkeypatch.setenv("DLAB_MEDIA_DIR", str(media_dir))
    cfg_mod.clear_settings_cache()
    client = TestClient(app)
    return client, tmp_path, new_session


def _project_char(client, name="甲"):
    pid = client.post(
        "/api/projects", json={"name": "角色删除回归", "aspect_ratio": "16:9"}
    ).json()["id"]
    cid = client.post(
        "/api/characters", json={"project_id": pid, "name": name}
    ).json()["id"]
    return pid, cid


def test_delete_character_with_voice_profile_cascades(env):
    client, _, Session = env
    _, cid = _project_char(client, "甲")
    r = client.post(
        f"/api/audio/characters/{cid}/voices",
        json={"voice_id": "Vivian", "voice_name": "女声", "mode": "custom_voice"},
    )
    assert r.status_code == 201, r.text

    r = client.delete(f"/api/characters/{cid}")
    assert r.status_code == 204, r.text

    from app.models import Character, VoiceProfile

    db = Session()
    assert db.get(Character, cid) is None
    assert db.query(VoiceProfile).filter(VoiceProfile.character_id == cid).count() == 0
    db.close()


def test_delete_character_blocked_by_audio_segment(env):
    client, _, Session = env
    pid, cid = _project_char(client, "乙")
    r = client.post(
        f"/api/audio/characters/{cid}/voices",
        json={"voice_id": "Vivian", "mode": "custom_voice"},
    )
    assert r.status_code == 201, r.text
    vp_id = r.json()["id"]

    from app.models import AudioSegment, ids

    db = Session()
    db.add(
        AudioSegment(
            id=ids.audio_segment_id(),
            project_id=pid,
            episode=1,
            track_type="dialogue",
            segment_type="character_dialogue",
            character_id=cid,
            voice_profile_id=vp_id,
            text="你好",
            generation_status="pending",
            review_status="pending",
        )
    )
    db.commit()
    db.close()

    r = client.delete(f"/api/characters/{cid}")
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "asset_in_use"
