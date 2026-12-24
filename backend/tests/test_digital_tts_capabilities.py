"""P0：TTS 能力以工作流声明为唯一事实来源。

要求（方案 §2.4）：
- capabilities 由真实 workflow 标记解析，不写死；
- 未声明的参数（默认 CustomVoice 模板没有 $tts_speed）不得出现在「实际生效参数」里，
  必须作为 ignored_params 可追踪；
- Clone/Design 没有独立 emotion/speed，服务端明确忽略并记录。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from app.core.config import get_settings
from app.services import tts_capabilities
from app.services.workflow_inject import parse_workflow

WORKFLOW_DIR = Path(get_settings().workflow_dir)


def _definition(name: str) -> dict:
    return json.loads((WORKFLOW_DIR / name).read_text(encoding="utf-8"))


def _workflow(name: str) -> SimpleNamespace:
    definition = _definition(name)
    parsed = parse_workflow(definition)
    return SimpleNamespace(
        id=name.removesuffix(".json"),
        name=name.removesuffix(".json"),
        definition=definition,
        capabilities={},
        parsed_schema={"params": parsed.params, "outputs": [], "errors": [], "warnings": []},
    )


def test_capabilities_follow_workflow_markers():
    preset = tts_capabilities.workflow_capabilities(_workflow("wf_tts_qwen3_custom_voice.json"))
    assert preset["supports_emotion"] is True
    assert preset["supports_speed"] is False
    assert preset["supports_voice"] is True
    assert preset["supports_voice_ref"] is False

    clone = tts_capabilities.workflow_capabilities(_workflow("wf_tts_qwen3_voice_clone.json"))
    assert clone["supports_voice_ref"] is True and clone["supports_ref_text"] is True
    assert clone["supports_emotion"] is False and clone["supports_speed"] is False

    design = tts_capabilities.workflow_capabilities(_workflow("wf_tts_qwen3_voice_design.json"))
    assert design["supports_design_prompt"] is True
    assert design["supports_emotion"] is False and design["supports_speed"] is False


def test_capabilities_fall_back_to_definition_when_schema_missing():
    wf = SimpleNamespace(
        id="wf_x",
        definition=_definition("wf_tts_qwen3_custom_voice.json"),
        parsed_schema=None,
    )
    caps = tts_capabilities.workflow_capabilities(wf)
    assert caps["supports_emotion"] is True and caps["supports_speed"] is False


def test_unknown_workflow_reports_no_declared_params():
    caps = tts_capabilities.workflow_capabilities(
        SimpleNamespace(id="wf_empty", definition={}, parsed_schema=None)
    )
    assert caps["declared"] is False
    assert caps["supports_emotion"] is False and caps["supports_speed"] is False


def test_filter_params_drops_undeclared_and_reports_them():
    wf = _workflow("wf_tts_qwen3_custom_voice.json")
    effective, ignored = tts_capabilities.filter_declared_params(
        wf, {"tts_text": "正文", "tts_voice": "Vivian", "tts_emotion": "语气自然", "tts_speed": 0.75}
    )
    assert "tts_speed" not in effective
    assert ignored == ["tts_speed"]
    assert effective["tts_emotion"] == "语气自然"

    clone = _workflow("wf_tts_qwen3_voice_clone.json")
    effective, ignored = tts_capabilities.filter_declared_params(
        clone,
        {"tts_text": "正文", "tts_ref_text": "参考", "tts_emotion": "语气开心", "tts_speed": 1.5},
    )
    assert set(ignored) == {"tts_emotion", "tts_speed"}
    assert set(effective) == {"tts_text", "tts_ref_text"}


def test_filter_params_keeps_unknown_workflow_untouched():
    """无法判定声明（空定义/测试替身）时不静默丢参数，原样透传。"""
    wf = SimpleNamespace(id="wf_unknown", definition={}, parsed_schema=None)
    effective, ignored = tts_capabilities.filter_declared_params(
        wf, {"tts_text": "正文", "tts_speed": 0.75}
    )
    assert effective["tts_speed"] == 0.75 and ignored == []


def test_digital_audio_reports_ignored_params_for_real_workflow(tmp_path, monkeypatch):
    """接口层：默认 CustomVoice 模板未声明 $tts_speed → 语速被剔除且可追踪，情绪照常生效。"""
    import subprocess

    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from app.core.config import Settings
    from app.core.database import make_engine
    from app.models import Base
    from app.models.audio import VoiceLibrary
    from app.mv import api as mv_api

    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'cap.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(data_dir=tmp_path, media_dir=media_dir, render_mock=True, mv_tool_enabled=True)
    for mod in (mv_api,):
        monkeypatch.setattr(mod, "get_settings", lambda: settings)
    monkeypatch.setattr("app.mv.service.get_settings", lambda: settings)
    import app.core.database as db_mod
    from app.main import app

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    monkeypatch.setattr(mv_api, "SessionLocal", factory)
    db = factory()
    db.add(VoiceLibrary(
        id="vl_preset", name="测试预设音色", source_type="preset", enabled=True,
        language="Chinese", gender_presentation="female", description="",
        speaker_id="Vivian", voice_code="Vivian",
    ))
    db.commit()
    db.close()

    wav = tmp_path / "voice.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=1", "-c:a", "pcm_s16le", str(wav)],
        check=True, capture_output=True, timeout=120,
    )
    captured = {}

    def fake_synth(workflow, params, job_id):
        captured.update(params)
        return wav.read_bytes(), ".wav"

    monkeypatch.setattr(mv_api, "_synthesize_digital_audio", fake_synth)
    monkeypatch.setattr(mv_api.mv_media, "probe_audio", lambda path: SimpleNamespace(duration_ms=1000))
    monkeypatch.setattr(mv_api.tts_workflow, "resolve_tts_workflow_for_voice", lambda db, voice: _workflow(
        "wf_tts_qwen3_custom_voice.json"
    ))
    monkeypatch.setattr(mv_api.tts_workflow, "resolve_preset_workflow", lambda db: _workflow(
        "wf_tts_qwen3_custom_voice.json"
    ))
    monkeypatch.setattr(mv_api.tts_workflow, "workflow_speakers", lambda db, wf: ["Vivian"])

    client = TestClient(app)
    caps = client.get("/api/mv/digital/capabilities")
    assert caps.status_code == 200
    body = caps.json()
    assert body["tts"]["preset"]["supports_emotion"] is True
    assert body["tts"]["preset"]["supports_speed"] is False
    assert "composite" in body["reference_roles"]

    response = client.post("/api/mv/digital/audio", json={
        "text": "这是口播文案", "voice_library_id": "vl_preset", "emotion": "happy", "speed": 1.5,
    })
    assert response.status_code == 202, response.text
    progress = client.get(f"/api/mv/digital/audio/jobs/{response.json()['job_id']}").json()
    assert progress["status"] == "succeeded", progress
    result = progress["result"]
    assert "tts_speed" not in result["effective_params"]
    assert result["ignored_params"] == ["tts_speed"]
    assert "语速" in result["effective_params"]["tts_emotion"]
    assert "tts_speed" not in captured
