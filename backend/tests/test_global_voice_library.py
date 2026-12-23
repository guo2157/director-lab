import json
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, Job, VoiceLibrary, VoiceProfile, ids
from app.models.production import Workflow


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    import app.core.database as db_mod
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", session)
    monkeypatch.setenv("DLAB_MEDIA_DIR", str(tmp_path / "media"))
    import app.core.config as cfg_mod
    cfg_mod.clear_settings_cache()
    db = session()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for source, name, node in (
        ("preset", "wf_tts_qwen3_custom_voice", "Qwen3TTSCustomVoice"),
        ("design", "wf_tts_qwen3_voice_design", "Qwen3TTSVoiceDesign"),
        ("clone", "wf_tts_qwen3_voice_clone", "Qwen3TTSVoiceClone"),
    ):
        db.add(Workflow(
            id=f"wf_{source}", name=name, workflow_type="tts",
            definition={"1": {"class_type": node}},
            capabilities={"audio": {"voice_mode": source, "accepts_tts_reference_audio": source == "clone"}},
            parsed_schema={"params": {
                "tts_text": {"key": "tts_text", "type": "textarea", "semantic": "tts_text"},
                "tts_voice": {"key": "tts_voice", "type": "string", "semantic": "tts_voice"},
            }, "outputs": [], "errors": [], "warnings": []},
            created_at=now, updated_at=now,
        ))
    db.commit()
    return TestClient(app), session, tmp_path


def _clone_upload(env):
    from app.api.v1.voice_library import _draft_root
    token = uuid.uuid4().hex
    root = _draft_root()
    (root / f"{token}.wav").write_bytes(b"reference")
    (root / f"{token}.json").write_text(json.dumps({"filename": f"{token}.wav", "duration_ms": 5000}))
    return token


def test_crud_three_sources_filters_and_immutable_source(env):
    client, db, _ = env
    preset = client.post("/api/voice-library", json={
        "name": "薇薇安", "source_type": "preset", "voice_code": "female_f", "speaker_id": "Vivian",
        "speaking_styles": ["温柔"], "gender_presentation": "female",
    })
    assert preset.status_code == 200, preset.text
    assert preset.json()["source_type"] == "preset"
    design = client.post("/api/voice-library", json={
        "name": "设计音色", "source_type": "design", "design_prompt": "沉稳的中年男声", "seed": 7,
    })
    assert design.status_code == 200, design.text
    assert design.json()["voice_code"].startswith("global_design_")
    clone = client.post("/api/voice-library", json={
        "name": "克隆音色", "source_type": "clone", "upload_token": _clone_upload(env),
        "reference_text": "参考文本",
    })
    assert clone.status_code == 200, clone.text
    assert clone.json()["reference_duration_ms"] == 5000

    listed = client.get("/api/voice-library", params={"source": "design", "enabled": True}).json()
    assert listed["total"] == 1 and listed["items"][0]["design_prompt"] == "沉稳的中年男声"
    assert client.patch(f"/api/voice-library/{design.json()['id']}", json={"design_prompt": "换声音"}).status_code == 409
    patched = client.patch(f"/api/voice-library/{design.json()['id']}", json={"description": "新资料", "enabled": False})
    assert patched.status_code == 200 and patched.json()["description"] == "新资料" and not patched.json()["enabled"]


def test_preview_routes_standard_cache_and_custom_draft(env):
    client, db, _ = env
    voice = client.post("/api/voice-library", json={
        "name": "设计音色", "source_type": "design", "design_prompt": "清澈年轻女声",
    }).json()
    standard = client.post(f"/api/voice-library/{voice['id']}/preview", json={})
    assert standard.status_code == 200, standard.text
    job = db().get(Job, standard.json()["job_id"])
    assert job.input_snapshot["standard_preview"] is True
    assert job.input_snapshot["tts_params"]["tts_design_prompt"] == "清澈年轻女声"
    custom = client.post(f"/api/voice-library/{voice['id']}/preview", json={"text": "只试听这一句"})
    custom_job = db().get(Job, custom.json()["job_id"])
    assert custom_job.input_snapshot["standard_preview"] is False
    assert custom_job.input_snapshot["tts_params"]["tts_text"] == "只试听这一句"
    draft = client.post("/api/voice-library/draft-preview", json={
        "source_type": "clone", "upload_token": _clone_upload(env), "reference_text": "可选文本",
    })
    assert draft.status_code == 200, draft.text
    draft_job = db().get(Job, draft.json()["job_id"])
    assert draft_job.input_snapshot["standard_preview"] is False
    assert draft_job.input_snapshot["tts_params"]["__media__"]["tts_voice_ref"].endswith(".wav")


def test_referenced_voice_is_disabled_not_deleted_and_global_tts_params(env):
    client, session, _ = env
    voice = client.post("/api/voice-library", json={
        "name": "克隆音色", "source_type": "clone", "upload_token": _clone_upload(env),
    }).json()
    db = session()
    pid = client.post("/api/projects", json={"name": "引用测试", "aspect_ratio": "16:9"}).json()["id"]
    character = client.post("/api/characters", json={"project_id": pid, "name": "角色"}).json()
    profile = VoiceProfile(id=ids.voice_profile_id(), project_id=pid, character_id=character["id"], voice_library_id=voice["id"], voice_id="old")
    db.add(profile)
    db.commit()
    deleted = client.delete(f"/api/voice-library/{voice['id']}")
    assert deleted.status_code == 200 and deleted.json() == {
        "deleted": False, "disabled": True, "voice": deleted.json()["voice"],
    }
    assert db.get(VoiceLibrary, voice["id"]).enabled is False

    from app.services import tts_params
    resolved = tts_params.resolve_voice_profile(VoiceProfile(voice_library_id=voice["id"]), db)
    params = tts_params.build_preview_params(resolved, "测试")
    assert resolved.mode == "voice_clone"
    assert params["tts_voice_ref"].endswith(".wav")
    assert params["tts_text"] == "测试"


def test_narration_accepts_global_voice_and_legacy_speaker(env):
    client, _, _ = env
    voice = client.post("/api/voice-library", json={
        "name": "薇薇安", "source_type": "preset", "voice_code": "female_f", "speaker_id": "Vivian",
    }).json()
    pid = client.post("/api/projects", json={"name": "旁白音色", "aspect_ratio": "16:9"}).json()["id"]
    response = client.put(f"/api/audio/projects/{pid}/narrator-voice", json={
        "narrator_voice": {"voice_library_id": voice["id"]},
    })
    assert response.status_code == 200, response.text
    assert response.json()["narrator_voice"]["speaker"] == "female_f"
    assert response.json()["narrator_voice"]["voice_library_id"] == voice["id"]
    legacy = client.put(f"/api/audio/projects/{pid}/narrator-voice", json={"narrator_voice": {"speaker": "Dylan"}})
    assert legacy.status_code == 200
