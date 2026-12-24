from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, VoiceLibrary
from app.models.production import Workflow


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    import app.core.database as db_mod
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", session)
    from app.mv import api as mv_api
    monkeypatch.setattr(mv_api, "SessionLocal", session)
    monkeypatch.setenv("DLAB_MEDIA_DIR", str(tmp_path / "media"))
    import app.core.config as cfg_mod
    cfg_mod.clear_settings_cache()
    return TestClient(app), session, tmp_path


def _workflow(source):
    now = datetime.now(UTC).replace(tzinfo=None)
    return Workflow(
        id=f"wf_{source}", name=f"wf_tts_qwen3_{source}", workflow_type="tts",
        definition={"1": {"class_type": "TTS", "inputs": {}}},
        capabilities={"audio": {"voice_mode": source, "accepts_tts_reference_audio": source == "clone"}},
        parsed_schema={"params": {}, "outputs": [], "errors": [], "warnings": []},
        created_at=now, updated_at=now,
    )


def _voice(source, tmp_path, enabled=True):
    values = {
        "name": source, "source_type": source, "enabled": enabled,
        "language": "Chinese", "gender_presentation": "unknown", "description": "",
        "speaker_id": "Vivian" if source == "preset" else f"global_{source}",
        "voice_code": "Vivian" if source == "preset" else f"global_{source}",
    }
    if source == "design":
        values["design_prompt"] = "沉稳克制的女声"
    if source == "clone":
        path = tmp_path / "reference.wav"
        path.write_bytes(b"reference")
        values.update(reference_audio_path=str(path), reference_text="参考文本")
    return VoiceLibrary(**values)


def test_capabilities_expose_workflow_availability_and_models(env, monkeypatch):
    client, _session, _ = env
    import app.api.v1.voice_library as library_api
    monkeypatch.setattr(library_api.tts_workflow, "resolve_preset_workflow", lambda db: object())
    monkeypatch.setattr(library_api.tts_workflow, "resolve_design_workflow", lambda db: None)
    monkeypatch.setattr(library_api.tts_workflow, "resolve_clone_workflow", lambda db: None)
    response = client.get("/api/voice-library/capabilities")
    assert response.status_code == 200
    data = response.json()
    assert data["preset"] == {
        "available": True,
        "model": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
        "install_guide": data["preset"]["install_guide"],
    }
    assert data["design"]["available"] is False and data["design"]["install_guide"]
    assert data["clone"]["available"] is False and data["clone"]["install_guide"]
    assert data["models"]["design"] == "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"


def test_digital_audio_design_uses_design_workflow_without_emotion_speed(env, monkeypatch):
    client, session, _ = env
    db = session()
    db.add(_workflow("design"))
    voice = _voice("design", _)
    db.add(voice)
    db.commit()
    captured = {}
    from app.mv import api as mv_api
    monkeypatch.setattr(mv_api, "_synthesize_digital_audio", lambda workflow, params, job_id: (
        captured.update(workflow_id=workflow.id, params=params) or (b"audio", ".wav")
    ))
    monkeypatch.setattr(mv_api.mv_media, "probe_audio", lambda path: SimpleNamespace(duration_ms=1500))
    response = client.post("/api/mv/digital/audio", json={
        "text": "口播正文", "voice_library_id": voice.id, "emotion": "happy", "speed": 1.5,
    })
    assert response.status_code == 202, response.text
    progress = client.get(f"/api/mv/digital/audio/jobs/{response.json()['job_id']}").json()
    assert progress["status"] == "succeeded", progress
    assert progress["result"]["voice_library_id"] == voice.id
    assert captured["workflow_id"] == "wf_design"
    assert captured["params"]["tts_design_prompt"] == "沉稳克制的女声"
    assert "happy" not in str(captured["params"])
    assert "较快" not in str(captured["params"])
    assert captured["params"]["tts_text"] == "口播正文"


def test_digital_audio_clone_uploads_reference_and_injects_comfy_filename(env, monkeypatch):
    client, session, tmp_path = env
    db = session()
    db.add(_workflow("clone"))
    voice = _voice("clone", tmp_path)
    db.add(voice)
    db.commit()
    captured = {}
    from app.mv import api as mv_api
    monkeypatch.setattr(mv_api, "_synthesize_digital_audio", lambda workflow, params, job_id: (
        captured.update(workflow_id=workflow.id, params=params) or (b"audio", ".wav")
    ))
    monkeypatch.setattr(mv_api.mv_media, "probe_audio", lambda path: SimpleNamespace(duration_ms=1500))
    response = client.post("/api/mv/digital/audio", json={
        "text": "克隆口播", "voice_library_id": voice.id, "emotion": "happy", "speed": 1.5,
    })
    assert response.status_code == 202, response.text
    progress = client.get(f"/api/mv/digital/audio/jobs/{response.json()['job_id']}").json()
    assert progress["status"] == "succeeded", progress
    assert captured["workflow_id"] == "wf_clone"
    assert captured["params"]["tts_ref_text"] == "参考文本"
    assert captured["params"]["__reference_audio_path__"] == tmp_path / "reference.wav"
    assert "tts_voice_ref" not in captured["params"]
    assert captured["params"]["tts_text"] == "克隆口播"


def test_synthesize_uploads_clone_audio_before_prompt_injection(monkeypatch, tmp_path):
    from app.mv import api as mv_api
    reference = tmp_path / "reference.wav"
    reference.write_bytes(b"reference")
    calls = []

    class Client:
        def upload_audio(self, path, filename=""):
            calls.append(("upload", path, filename))
            return "comfy-reference.wav"

        def submit_prompt(self, workflow, client_id):
            calls.append(("submit", workflow, client_id))
            raise RuntimeError("stop after submit")

    monkeypatch.setattr(mv_api.comfyui_pool, "acquire_client_by_load", lambda: (Client(), "m1"))
    monkeypatch.setattr(mv_api, "inject_params", lambda definition, params: (calls.append(("inject", dict(params))) or ({}, set())))
    with pytest.raises(RuntimeError, match="stop after submit"):
        mv_api._synthesize_digital_audio(
            SimpleNamespace(id="wf_clone", definition={}),
            {"tts_text": "正文", "__reference_audio_path__": reference}, "job",
        )
    assert calls[0] == ("upload", str(reference), "reference.wav")
    assert calls[1][1]["tts_voice_ref"] == "comfy-reference.wav"
    assert "__reference_audio_path__" not in calls[1][1]


def test_digital_audio_rejects_missing_disabled_and_legacy_still_works(env, monkeypatch):
    client, session, tmp_path = env
    db = session()
    missing = client.post("/api/mv/digital/audio", json={"text": "正文", "voice_library_id": "missing"})
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "voice_library_not_found"
    db.add(_workflow("preset"))
    disabled = _voice("design", tmp_path, enabled=False)
    db.add(disabled)
    db.commit()
    stopped = client.post("/api/mv/digital/audio", json={"text": "正文", "voice_library_id": disabled.id})
    assert stopped.status_code == 409 and stopped.json()["detail"]["code"] == "voice_library_disabled"
    db.add(_voice("preset", tmp_path))
    db.commit()
    from app.mv import api as mv_api
    monkeypatch.setattr(mv_api, "_synthesize_digital_audio", lambda workflow, params, job_id: (b"audio", ".wav"))
    monkeypatch.setattr(mv_api.mv_media, "probe_audio", lambda path: SimpleNamespace(duration_ms=1500))
    legacy = client.post("/api/mv/digital/audio", json={"text": "正文", "speaker": "Vivian"})
    assert legacy.status_code == 202, legacy.text
    progress = client.get(f"/api/mv/digital/audio/jobs/{legacy.json()['job_id']}").json()
    assert progress["status"] == "succeeded", progress
    assert progress["result"]["voice_library_id"] is None
