"""P1：TTS 音频任务/草稿持久化（DigitalAudioJob）。

现状缺陷：
- job 状态只在进程内 `mv_progress._DIGITAL_AUDIO`，后端重启后查询 404；
- 生成的 draft WAV 放在 `media/mv/_uploads`，`cleanup_orphan_uploads` 24h 后无条件删除，
  用户已生成但未提交的音频会静默消失；
- 无过期/消费标记，无法区分「未提交草稿」「已消费」「已过期」。

本文件锁定新的持久化契约。
"""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models import Base
from app.models.mv import DigitalAudioJob
from app.mv import api as mv_api
from app.mv import audio_jobs
from app.mv import media as mv_media


@pytest.fixture()
def env(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'audio_jobs.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        data_dir=tmp_path, media_dir=media_dir, render_mock=True, mv_tool_enabled=True,
        mv_history_limit=20, mv_max_segments=8, mv_min_free_bytes=0,
    )
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    monkeypatch.setattr(mv_api, "SessionLocal", factory)
    monkeypatch.setattr(mv_api, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_media, "get_settings", lambda: settings)
    monkeypatch.setattr("app.mv.service.get_settings", lambda: settings)
    monkeypatch.setattr(audio_jobs, "get_settings", lambda: settings)

    wav = tmp_path / "voice.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=1", "-c:a", "pcm_s16le", str(wav)],
        check=True, capture_output=True, timeout=120,
    )
    captured: dict = {}

    def fake_synth(workflow, params, job_id):
        captured.update(params)
        return wav.read_bytes(), ".wav"

    monkeypatch.setattr(mv_api, "_synthesize_digital_audio", fake_synth)
    monkeypatch.setattr(mv_api.mv_media, "probe_audio", lambda path: SimpleNamespace(duration_ms=1000))
    monkeypatch.setattr(mv_api.tts_workflow, "resolve_preset_workflow", lambda db: SimpleNamespace(
        id="wf_preset", name="wf_preset", definition={}, capabilities={}, parsed_schema={},
    ))
    monkeypatch.setattr(mv_api.tts_workflow, "workflow_speakers", lambda db, wf: ["Vivian"])
    from app.main import app

    return TestClient(app), factory, settings, tmp_path


def test_job_persisted_and_survives_memory_reset(env, monkeypatch):
    client, factory, _settings, _tmp_path = env
    from app.models.audio import VoiceLibrary

    db = factory()
    db.add(VoiceLibrary(
        id="vl_job", name="持久化音色", source_type="preset", enabled=True,
        language="Chinese", gender_presentation="female", description="",
        speaker_id="Vivian", voice_code="Vivian",
    ))
    db.commit()
    db.close()

    response = client.post("/api/mv/digital/audio", json={
        "text": "持久化任务测试文案", "voice_library_id": "vl_job", "speaker": "Vivian",
    })
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]

    db = factory()
    row = db.get(DigitalAudioJob, job_id)
    assert row is not None
    assert row.status == "succeeded"
    assert row.audio_path and row.audio_hash and row.duration_ms == 1000
    assert row.expires_at is not None and row.consumed_at is None
    db.close()

    # 模拟后端重启：进程内进度表清空后，仍能从库里读到最终状态与结果
    from app.mv import progress as mv_progress

    mv_progress._DIGITAL_AUDIO.clear()
    after = client.get(f"/api/mv/digital/audio/jobs/{job_id}")
    assert after.status_code == 200, after.text
    payload = after.json()
    assert payload["status"] == "succeeded"
    assert payload["result"]["audio_id"]
    assert payload["result"]["audio_url"].endswith(payload["result"]["audio_id"])


def test_stale_running_job_reported_as_recoverable_failure(env):
    client, factory, _settings, _tmp_path = env
    db = factory()
    row = audio_jobs.create_job(db, job_id="stale-job-1", request={"text": "旧任务"})
    row.status = "running"
    db.commit()
    db.close()

    from app.mv import progress as mv_progress

    mv_progress._DIGITAL_AUDIO.clear()
    response = client.get("/api/mv/digital/audio/jobs/stale-job-1")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["error_code"] == "interrupted"


def test_cleanup_keeps_referenced_draft_and_removes_consumed(env):
    _client, factory, _settings, _tmp_path = env
    db = factory()
    live = audio_jobs.create_job(db, job_id="draft-live", request={"text": "草稿"})
    live.status = "succeeded"
    live.audio_path = "digital_tts_live.wav"
    live.expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=24)
    consumed = audio_jobs.create_job(db, job_id="draft-consumed", request={"text": "已用"})
    consumed.status = "succeeded"
    consumed.audio_path = "digital_tts_consumed.wav"
    consumed.consumed_at = datetime.now(UTC).replace(tzinfo=None)
    consumed.expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=24)
    db.commit()
    protected = audio_jobs.protected_upload_names(db)
    db.close()

    uploads = mv_media.uploads_dir()
    uploads.mkdir(parents=True, exist_ok=True)
    import os
    import time as _time

    live_file = uploads / "digital_tts_live.wav"
    consumed_file = uploads / "digital_tts_consumed.wav"
    for path in (live_file, consumed_file):
        path.write_bytes(b"wav")
        old = _time.time() - 48 * 3600
        os.utime(path, (old, old))

    assert "digital_tts_live.wav" in protected
    assert "digital_tts_consumed.wav" not in protected
    mv_media.cleanup_orphan_uploads(protect=protected)
    assert live_file.exists()
    assert not consumed_file.exists()


def test_consumed_by_audio_id_marks_draft_and_drops_protection(env):
    _client, factory, _settings, _tmp = env
    db = factory()
    row = audio_jobs.create_job(db, job_id="draft-consume", request={"text": "草稿"})
    row.status = "succeeded"
    row.audio_path = "digital_tts_deadbeef.wav"
    row.expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=24)
    db.commit()
    assert "digital_tts_deadbeef.wav" in audio_jobs.protected_upload_names(db)

    consumed = audio_jobs.mark_consumed_by_audio_id(db, "digital_tts_deadbeef", "task_1")
    assert consumed is not None and consumed.consumed_at is not None
    assert consumed.consumed_by_task_id == "task_1"
    assert "digital_tts_deadbeef.wav" not in audio_jobs.protected_upload_names(db)
    # 未知 audio_id 不报错
    assert audio_jobs.mark_consumed_by_audio_id(db, "digital_tts_unknown", "task_2") is None
    db.close()
