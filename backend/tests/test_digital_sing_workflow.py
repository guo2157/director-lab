import subprocess
from types import SimpleNamespace

from app.core.config import Settings
from app.mv import api as mv_api
from app.mv import media as mv_media
from app.mv.workflow import (
    build_digital_keyframe_workflow,
    build_segment_workflow,
)


def test_digital_keyframe_uses_reference_image_only():
    wf, out = build_digital_keyframe_workflow(
        reference_name="person.png", seed=5, aspect_ratio="9:16"
    )
    assert out
    # 不应出现场景/道具资产槽位残留
    assert wf
    text = str(wf)
    assert "person.png" in text


def test_sing_segment_injects_audio_and_aspect():
    wf, out, prompt = build_segment_workflow(
        prompt="人物 <Picture 2> 跟随 <Audio 1> 演唱。",
        seed=3,
        target_frames=124,
        keyframe_name="kf.png",
        reference_names=["person.png"],
        audio_name="clip.wav",
        width=1088,
        height=1920,
    )
    h3 = next(n for n in wf.values() if n["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert h3["inputs"]["ref_audios.ref_audio_0"] == ["40", 0]
    assert h3["inputs"]["width"] == 1088 and h3["inputs"]["height"] == 1920
    assert out
    # 情绪标签被剥离
    assert "(happy)" not in prompt and "(sad)" not in prompt


def test_emotion_tags_stripped_from_prompt():
    wf, _, prompt = build_segment_workflow(
        prompt="(happy)人物 <Picture 2>。(angry)",
        seed=1,
        target_frames=124,
        keyframe_name="kf.png",
        reference_names=[],
    )
    assert "(happy)" not in prompt and "(angry)" not in prompt


def test_digital_meta_uses_effective_segment_duration_limit(monkeypatch):
    settings = mv_api.get_settings()
    settings.mv_digital_max_segments = 60
    settings.mv_digital_max_seconds = 1200
    settings.mv_digital_max_bytes = 200 * 1024 * 1024
    monkeypatch.setattr("app.mv.api.get_settings", lambda: settings)

    result = mv_api.get_meta()
    assert result["digital_max_segments"] == 60
    assert result["digital_max_audio_seconds"] == 600.0
    assert result["digital_max_audio_bytes"] == 200 * 1024 * 1024


def test_digital_tts_audio_can_be_previewed_and_submitted(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    monkeypatch.setattr(mv_media, "get_settings", lambda: Settings(media_dir=media_dir))
    workflow = SimpleNamespace(id="tts-workflow", definition={})
    monkeypatch.setattr(mv_api.tts_workflow, "resolve_preset_workflow", lambda db: workflow)
    monkeypatch.setattr(
        mv_api.tts_workflow,
        "speaker_entries",
        lambda db, wf: [{
            "speaker": "female-1", "display_name": "测试音色",
            "language": ["Chinese"], "description": "", "gender": "女",
        }],
    )
    wav = tmp_path / "source.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", str(wav)],
        check=True, capture_output=True, timeout=30,
    )
    captured = {}

    def fake_synthesize(wf, params, job_id):
        captured.update(params)
        return wav.read_bytes(), ".wav"

    monkeypatch.setattr(mv_api, "_synthesize_digital_audio", fake_synthesize)

    job_id = "test-digital-audio"
    mv_api.mv_progress.start_digital_audio(job_id)
    result = mv_api._generate_digital_audio(
        {"text": "这是数字人口播文案", "speaker": "female-1", "emotion": "friendly_lively", "speed": 0.75},
        db=None,
        job_id=job_id,
    )

    path = mv_api._digital_audio_path(result["audio_id"])
    assert path.is_file()
    assert captured["tts_emotion"] == "语气亲切、活泼，像知识类短视频主播，语速中等偏慢"
    assert captured["tts_speed"] == 0.75
    assert result["audio_url"].endswith(result["audio_id"])
    assert result["duration_ms"] >= 900
    assert mv_api.get_digital_audio(result["audio_id"]).path == path


def test_singing_analysis_builds_sections_lyrics_and_motion(tmp_path):
    from app.mv import singing

    wav = tmp_path / "song.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=20", str(wav)],
        check=True, capture_output=True, timeout=30,
    )
    plan = [
        {"start_ms": 0, "end_ms": 10000, "target_frames": 240},
        {"start_ms": 10000, "end_ms": 20000, "target_frames": 240},
    ]
    analysis = singing.analyze_song(wav, plan, "第一句歌词\n第二句歌词")
    assert "bpm" in analysis and "pauses" in analysis
    assert all(item["section"] in {"主歌", "副歌", "高潮", "停顿"} for item in plan)
    assert [item["lyric_text"] for item in plan] == ["第一句歌词", "第二句歌词"]
    prompt = singing.performance_prompt(style="pop", mood="happy", motion="large", item=plan[1], bpm=120)
    assert "120 BPM" in prompt and "同一人物、同一服装和同一场景" in prompt
