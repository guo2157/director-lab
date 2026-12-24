"""唱歌视频执行链路接线回归（P1）：结构化提示词 / 模板质量模式 / 音频切片串段。

用假 ComfyUI 客户端捕获真实提交的工作流与上传参数，验证：
- 每段上传的音频切片是该段自己的 slice_{seq:03d}.wav，不是整首或其他段；
- 唱歌模板按 mv_sing_quality_mode 选择（fast=8 步 Turbo / quality=非 Turbo 20 步），
  且默认不改生产默认值；
- 提示词走结构化唱歌模板：<Picture 1> / <Audio 1> / 字段标题 / 音频参考语义，
  不再出现「精确同步」这种超出模型能力的承诺。
"""
from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models.base import Base
from app.models.mv import MvSegment, MvTask
from app.mv import executor as mv_executor
from app.mv import media as mv_media
from app.mv import service
from app.mv import workflow as mv_workflow


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _wav(path: Path, seconds: float = 1.0) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "pcm_s16le", str(path)],
        check=True, capture_output=True, timeout=120,
    )
    return path


class _FakeClient:
    def __init__(self) -> None:
        self.wf: dict | None = None
        self.client_id: str | None = None
        self.image_uploads: list[str] = []
        self.audio_uploads: list[str] = []

    def upload_image(self, path: str) -> str:
        self.image_uploads.append(str(path))
        return Path(path).name

    def upload_audio(self, path: str) -> str:
        self.audio_uploads.append(str(path))
        return Path(path).name

    def submit_prompt(self, wf: dict, client_id: str | None = None) -> str:
        self.wf = wf
        self.client_id = client_id
        return "prompt-1"

    def wait_for_job_ws(self, prompt_id, on_progress=None, poll_deadline=None):
        return True, None

    def get_history(self, prompt_id):
        return {}

    def is_job_done(self, history):
        return True, None

    def extract_outputs(self, history):
        assert self.wf is not None
        out_id = next(
            node_id
            for node_id, node in self.wf.items()
            if isinstance(node, dict) and (node.get("_meta") or {}).get("title") == "$output.clip"
        )
        return {out_id: [{"filename": "out.mp4", "subfolder": "", "type": "output"}]}

    def download_file(self, filename, subfolder="", type="output"):
        return b"fake-mp4"


def _h3(wf: dict) -> dict:
    return next(node for node in wf.values() if node.get("class_type") == "MiniMaxH3ReferenceToVideo")


def _run_sing_segment(monkeypatch, tmp_path, *, mode: str, audio_role: str, seq: int = 2):
    settings = Settings(
        data_dir=tmp_path,
        media_dir=tmp_path / "media",
        render_mock=False,
        mv_sing_quality_mode=mode,
        mv_sing_audio_role=audio_role,
    )
    monkeypatch.setattr(mv_executor, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_executor, "_record_remote", lambda *a, **k: None)
    monkeypatch.setattr(mv_executor, "_video_running", lambda *a, **k: True)
    client = _FakeClient()
    monkeypatch.setattr(
        mv_executor.comfyui_pool, "acquire_client_by_load", lambda: (client, {"base_url": "http://fake"})
    )
    keyframe = tmp_path / "keyframe.png"
    keyframe.write_bytes(_png_bytes())
    audio = tmp_path / f"slice_{seq:03d}.wav"
    _wav(audio)
    content = mv_executor._generate_segment(
        task_id="t" * 32,
        segment_id="s" * 32,
        seq=seq,
        theme="唱歌视频｜rock｜passionate｜moderate",
        description="歌曲结构为副歌，约 120 BPM，本段落后半强度最高。",
        keyframe=str(keyframe),
        reference_paths=[],
        target_frames=243,
        audio_path=str(audio),
        aspect_ratio="16:9",
        task_type="sing",
        lyric_text="第一句歌词",
    )
    assert content == b"fake-mp4"
    assert client.wf is not None
    return client


def test_sing_segment_uploads_own_slice_and_structured_prompt(monkeypatch, tmp_path):
    client = _run_sing_segment(monkeypatch, tmp_path, mode="fast", audio_role="fully_copy", seq=2)
    assert len(client.audio_uploads) == 1
    assert Path(client.audio_uploads[0]).name == "slice_002.wav"
    assert client.image_uploads == [str(tmp_path / "keyframe.png")]

    h3 = _h3(client.wf)
    audio_ref = h3["inputs"]["ref_audios.ref_audio_0"]
    audio_node = client.wf[str(audio_ref[0])]
    assert audio_node["class_type"] == "LoadAudio"
    assert audio_node["inputs"]["audio"] == "slice_002.wav"
    assert h3["inputs"]["audio_vae"] == ["4", 0]

    prompt = h3["inputs"]["prompt"]
    for fragment in (
        "人物定义：<Picture 1>", "音频参考：<Audio 1>",
        "镜头构图：", "演唱表演：", "情绪与能量：",
        "动作约束：", "连续性：", "禁止：",
        "完整使用 <Audio 1>", "乐段与表演提示（估算）", "歌词上下文（估算", "<lang>Chinese</lang>",
    ):
        assert fragment in prompt, fragment
    assert "摇滚" in prompt and "激情投入" in prompt
    assert "精确同步" not in prompt
    assert "<Picture 2>" not in prompt and "<Audio 2>" not in prompt


def test_sing_fast_mode_keeps_turbo_8step_template(monkeypatch, tmp_path):
    client = _run_sing_segment(monkeypatch, tmp_path, mode="fast", audio_role="reference")
    classes = [node.get("class_type") for node in client.wf.values() if isinstance(node, dict)]
    assert "LoraLoaderModelOnly" in classes
    scheduler = next(
        node for node in client.wf.values()
        if isinstance(node, dict) and node.get("class_type") == "BasicScheduler"
    )
    assert scheduler["inputs"]["steps"] == 8
    assert "不整段复刻" in _h3(client.wf)["inputs"]["prompt"]


def test_sing_quality_mode_uses_non_turbo_20step_template(monkeypatch, tmp_path):
    client = _run_sing_segment(monkeypatch, tmp_path, mode="quality", audio_role="reference")
    classes = [node.get("class_type") for node in client.wf.values() if isinstance(node, dict)]
    assert "LoraLoaderModelOnly" not in classes
    scheduler = next(
        node for node in client.wf.values()
        if isinstance(node, dict) and node.get("class_type") == "BasicScheduler"
    )
    assert scheduler["inputs"]["steps"] == 20
    # 音频参考与 H3 路线不能被模板切换破坏
    h3 = _h3(client.wf)
    assert h3["inputs"]["ref_audios.ref_audio_0"][0] in client.wf
    assert client.wf[str(h3["inputs"]["ref_audios.ref_audio_0"][0])]["inputs"]["audio"] == "slice_002.wav"
    assert h3["inputs"]["audio_vae"] == ["4", 0]


def test_segment_template_for_mode_fallbacks():
    assert mv_workflow.segment_template_for_mode("quality") == ("quality", "sing_h3_ref2va_quality_10s.json")
    assert mv_workflow.segment_template_for_mode("fast") == ("fast", mv_workflow.SEGMENT_TEMPLATE)
    assert mv_workflow.segment_template_for_mode(None) == ("fast", mv_workflow.SEGMENT_TEMPLATE)
    assert mv_workflow.segment_template_for_mode("unknown") == ("fast", mv_workflow.SEGMENT_TEMPLATE)


def test_describe_segment_template_reports_real_params():
    fast = mv_workflow.describe_segment_template(mv_workflow.SEGMENT_TEMPLATE)
    assert fast["steps"] == 8 and fast["lora"] and "turbo" in fast["lora"]
    quality = mv_workflow.describe_segment_template("sing_h3_ref2va_quality_10s.json")
    assert quality["steps"] == 20 and quality["lora"] is None
    assert quality["transition_step"] == 15 and fast["transition_step"] == 6
    assert quality["model"] == fast["model"]


# ---------------------------------------------------------------------------
# execute_subtask：第 N 段读取 slice_{N:03d}.wav（不串段）
# ---------------------------------------------------------------------------


@pytest.fixture()
def env(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'wire.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        data_dir=tmp_path,
        media_dir=media_dir,
        render_mock=True,
        mv_tool_enabled=True,
        mv_history_limit=20,
        mv_max_segments=8,
        mv_min_free_bytes=0,
        mv_keyframe_max_attempts=3,
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_executor, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_media, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_executor, "SessionLocal", factory)
    db = factory()
    try:
        yield db, factory, tmp_path
    finally:
        db.close()


def _create_sing(db, tmp_path: Path) -> MvTask:
    audio = tmp_path / "song.wav"
    if not audio.exists():
        _wav(audio, 12.0)
    ref = tmp_path / "ref-0.png"
    if not ref.exists():
        ref.write_bytes(_png_bytes())
    return service.create_task(
        db,
        audio_tmp_path=audio,
        audio_hash="wire-sing-hash",
        audio_source="upload",
        audio_duration_ms=12000,
        audio_size_bytes=audio.stat().st_size,
        theme="唱歌视频",
        lyrics="第一句\n第二句",
        reference_tmp_paths=[(ref, "wire-ref")],
        task_type="sing",
        aspect_ratio="9:16",
        segment_seconds=service.SEGMENT_SECONDS,
        segment_frames=service.SEGMENT_FRAMES,
        segment_plan=[
            {"start_ms": 0, "end_ms": 6000, "target_frames": 145, "description": "seg-1", "lyric_text": "第一句"},
            {"start_ms": 6000, "end_ms": 12000, "target_frames": 145, "description": "seg-2", "lyric_text": "第二句"},
        ],
    )


def test_execute_subtask_reads_matching_slice_per_segment(env, monkeypatch):
    db, _factory, tmp = env
    task = _create_sing(db, tmp)
    assert bool(task.audio_ref_enabled) is True
    # 生成关键帧（单图直接作为母版，无需重绘）
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    assert db.get(MvTask, task.id).status == "awaiting_keyframe_confirmation"
    service.confirm_keyframes(db, task.id)
    db.expire_all()

    # 为每段准备自己的音频切片文件（模拟创建时已落盘）
    audio_dir = service.task_dir(task.id) / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    for seq in (1, 2):
        _wav(audio_dir / f"slice_{seq:03d}.wav", 0.5)

    captured: list[dict] = []

    def fake_generate(**kwargs):
        captured.append(kwargs)
        return b"video-bytes"

    monkeypatch.setattr(mv_executor, "_generate_segment", fake_generate)

    for seq in (1, 2):
        seg = next(item for item in service.list_segments(db, task.id) if item.seq == seq)
        db2 = _factory()
        try:
            row = db2.get(MvSegment, seg.id)
            row.status = "generating_video"
            db2.commit()
        finally:
            db2.close()
        mv_executor.execute_subtask(task.id, seg.id)

    assert [Path(item["audio_path"]).name for item in captured] == ["slice_001.wav", "slice_002.wav"]
    assert all(Path(item["audio_path"]).parent == audio_dir for item in captured)
    assert all(item["task_type"] == "sing" for item in captured)
    assert [item["lyric_text"] for item in captured] == ["第一句", "第二句"]
