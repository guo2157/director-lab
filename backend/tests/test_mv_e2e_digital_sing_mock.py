"""数字人口播(digital) + 唱歌(sing) 全流程 mock 端到端测试。

与 test_mv_e2e_mock.py 同一套范式：走 worker 真实入口
`executor.execute_task` / `executor.execute_subtask`，串联
创建任务 -> 认领 -> 形象资产 -> 数字人母版关键帧 -> 人工确认 ->
逐段视频(全局串行) -> 拼接 -> 成片。

只 mock 两个边界：
- 外部 ComfyUI / GPU：用内置 `render_mock`（占位图/视频，但**真实**跑
  digital/sing 的分段提示词构建，能抓住提示词构造错误）；
- 形象资产 LLM 提取：固定空（口播/唱歌不依赖它）。
FFmpeg、任务状态机、切片、拼接、探测、入库全部真实调用。

补齐点：此前 e2e 覆盖的是 task_type=mv；本文件补 digital / sing 两条独立主路径，
其中 sing 的演唱风格/情绪/动作幅度提示词与 theme 编码、digital 的母版与字幕链路
都被真实执行器驱动。
"""
from __future__ import annotations

import hashlib
import io
import subprocess
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models.base import Base
from app.models.mv import MvTask
from app.mv import executor as mv_executor
from app.mv import media as mv_media
from app.mv import references as mv_refs
from app.mv import service
from app.mv import singing as mv_singing


# --------------------------------------------------------------------------- #
# 素材构造（真实文件，喂给真实 ffmpeg / 解码链路）
# --------------------------------------------------------------------------- #
def _make_wav(path: Path, seconds: float) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-c:a", "pcm_s16le", str(path),
        ],
        check=True, capture_output=True, timeout=120,
    )


def _make_mp4(path: Path, seconds: float) -> bytes:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", f"testsrc=size=512x288:rate=24:duration={seconds}",
            "-r", "24", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True, capture_output=True, timeout=300,
    )
    return path.read_bytes()


def _png_bytes(color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _ref(tmp_path: Path, tag: str, color) -> tuple[Path, str]:
    p = tmp_path / f"ref_{tag}.png"
    data = _png_bytes(color)
    p.write_bytes(data)
    return p, hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- #
# 装置：临时库 + 临时媒体目录 + render_mock
# --------------------------------------------------------------------------- #
@pytest.fixture()
def mock_env(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine("sqlite:///" + str(tmp_path / "digi_sing_e2e.db"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        data_dir=tmp_path,
        media_dir=media_dir,
        render_mock=True,              # 外部 ComfyUI 用占位，但提示词真实构建
        mv_tool_enabled=True,
        mv_history_limit=10,
        mv_max_segments=8,
        mv_digital_max_segments=8,
        mv_audio_max_seconds=60,
        mv_digital_max_seconds=60,
        mv_min_free_bytes=0,
        mv_segment_max_attempts=2,
    )
    # executor / service / media 各自持有 get_settings 引用，分别替换
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_executor, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_media, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_executor, "SessionLocal", factory)
    # 形象资产提取不发起真实 LLM（口播/唱歌母版不依赖资产图）
    monkeypatch.setattr(
        "app.mv.assets.generate_asset_specs",
        lambda theme, lyrics="": {"characters": [], "scenes": [], "props": []},
    )
    db = factory()
    try:
        yield db, settings, media_dir, tmp_path
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# 驱动 helper：模拟 worker 认领 + 执行
# --------------------------------------------------------------------------- #
def _run_to_awaiting(db, task_id: str) -> None:
    """认领并执行数字人母版关键帧（digital/sing 跳过资产阶段），直到等待关键帧确认。"""
    claimed = service.claim_next_task(db)
    assert claimed is not None and claimed.id == task_id
    # digital / sing 在 claim 时由 queued 直接推进到 generating_keyframes（无资产阶段）
    assert claimed.status == "generating_keyframes", claimed.status
    mv_executor.execute_task(task_id)
    db.expire_all()


def _drain_segments(db, task_id: str) -> int:
    """逐段认领执行；每次认领后立即再认领验证全局只允许 1 段并发。"""
    done = 0
    while True:
        picked = service.claim_next_subtask(db)
        if picked is None:
            return done
        assert service.claim_next_subtask(db) is None  # 全局串行
        _task, seg = picked
        mv_executor.execute_subtask(task_id, seg.id)
        db.expire_all()
        done += 1


def _finish_concat(db, task_id: str) -> MvTask:
    """认领 concatenating 阶段并执行，产出成片。"""
    claimed = service.claim_next_task(db)
    assert claimed is not None and claimed.id == task_id
    mv_executor.execute_task(task_id)
    db.expire_all()
    return db.get(MvTask, task_id)


# --------------------------------------------------------------------------- #
# 数字人口播：digital 主路径
# --------------------------------------------------------------------------- #
def test_digital_e2e_full_flow(mock_env, monkeypatch):
    db, _settings, _media_dir, tmp_path = mock_env
    portrait, ph = _ref(tmp_path, "portrait", (120, 80, 40))
    scene, sh = _ref(tmp_path, "scene", (40, 80, 120))

    clip = _make_mp4(tmp_path / "clip_d.mp4", 20.0)
    png = _png_bytes((5, 5, 5))

    def fake_outputs(outputs, job_id):
        name = next(iter(outputs))
        return [{"content": png if name == "cover" else clip}]

    monkeypatch.setattr("app.services.mock_render.mock_outputs", fake_outputs)

    wav = tmp_path / "talk.wav"
    _make_wav(wav, 8.0)

    task = service.create_task_from_paths(
        db,
        audio_tmp_path=wav,
        audio_source="upload",
        theme="口播测试主题",
        lyrics="大家好，这是一段口播测试文案。",
        reference_tmp_paths=[(portrait, ph), (scene, sh)],
        reference_roles=["portrait", "scene"],
        task_type="digital",
        aspect_ratio="9:16",
        review_mode="manual",
        expression_style="lively",
        commit=True,
    )
    task_id = task.id
    assert task.task_type == "digital"
    assert task.status == "queued"
    assert task.expression_style == "lively"
    assert task.review_mode == "manual"

    # 数字人母版关键帧就绪 -> 停在母版确认（manual 审核）
    _run_to_awaiting(db, task_id)
    task = db.get(MvTask, task_id)
    assert task.status == "awaiting_master_confirmation", task.error_message
    assert task.progress == pytest.approx(0.3, abs=1e-6)
    seg = service.list_segments(db, task_id)[0]
    assert seg.status == "keyframe_ready"
    assert seg.keyframe_path and Path(seg.keyframe_path).is_file()

    # 用户确认母版 -> 逐段视频 -> 拼接
    service.confirm_master(db, task_id)
    assert db.get(MvTask, task_id).status == "generating_segments"
    n = _drain_segments(db, task_id)
    assert n >= 1
    db.expire_all()
    assert db.get(MvTask, task_id).status == "concatenating"
    assert all(s.status == "succeeded" for s in service.list_segments(db, task_id))

    final = _finish_concat(db, task_id)
    assert final.status == "succeeded", final.error_message
    assert final.error_code is None
    assert final.output_path and Path(final.output_path).is_file()
    assert final.progress == pytest.approx(1.0, abs=1e-6)


# --------------------------------------------------------------------------- #
# 数字人唱歌：sing 主路径（真实演唱提示词 + theme 编码）
# --------------------------------------------------------------------------- #
def test_sing_e2e_full_flow(mock_env, monkeypatch):
    db, _settings, _media_dir, tmp_path = mock_env
    # 唱歌 1 张参考图 = 场景人物融合图（composite）
    composite, ch = _ref(tmp_path, "composite", (90, 60, 30))

    clip = _make_mp4(tmp_path / "clip_s.mp4", 20.0)
    png = _png_bytes((7, 7, 7))

    def fake_outputs(outputs, job_id):
        name = next(iter(outputs))
        return [{"content": png if name == "cover" else clip}]

    monkeypatch.setattr("app.services.mock_render.mock_outputs", fake_outputs)

    wav = tmp_path / "song.wav"
    _make_wav(wav, 9.0)

    task = service.create_task_from_paths(
        db,
        audio_tmp_path=wav,
        audio_source="upload",
        theme="唱歌测试主题",
        lyrics="啦啦啦 这是一段测试歌词",
        reference_tmp_paths=[(composite, ch)],
        reference_roles=["composite"],
        task_type="sing",
        aspect_ratio="9:16",
        singing_style="rock",
        singing_mood="passionate",
        motion_level="large",
        commit=True,
    )
    task_id = task.id
    assert task.task_type == "sing"
    assert task.status == "queued"
    # theme 被编码为演唱风格/情绪/动作幅度三元组
    assert task.theme == mv_singing.singing_theme("rock", "passionate", "large")
    # expression_style 追踪情绪
    assert task.expression_style == "passionate"
    # 角色清单显式 -> 新 schema
    assert task.input_schema_version == mv_refs.SCHEMA_ROLES
    # 每段描述来自真实 performance_prompt（非空、含演唱表现）
    segs = service.list_segments(db, task_id)
    assert segs and all(s.description and len(s.description) > 10 for s in segs)

    # 母版关键帧 -> 确认 -> 逐段 -> 拼接
    _run_to_awaiting(db, task_id)
    task = db.get(MvTask, task_id)
    assert task.status == "awaiting_keyframe_confirmation", task.error_message
    seg = service.list_segments(db, task_id)[0]
    assert seg.status == "keyframe_ready" and Path(seg.keyframe_path).is_file()

    service.confirm_keyframes(db, task_id)
    n = _drain_segments(db, task_id)
    assert n >= 1
    db.expire_all()
    assert db.get(MvTask, task_id).status == "concatenating"

    final = _finish_concat(db, task_id)
    assert final.status == "succeeded", final.error_message
    assert final.output_path and Path(final.output_path).is_file()
    assert final.progress == pytest.approx(1.0, abs=1e-6)


def test_sing_segment_prompt_is_singing_specific(mock_env, monkeypatch):
    """证明 sing 分段确实走 build_singing_prompt（而非通用 mv 提示词）。"""
    db, _settings, _media_dir, tmp_path = mock_env
    composite, ch = _ref(tmp_path, "c2", (1, 2, 3))
    clip = _make_mp4(tmp_path / "c.mp4", 20.0)
    png = _png_bytes()
    monkeypatch.setattr(
        "app.services.mock_render.mock_outputs",
        lambda outputs, job_id: [{"content": png if next(iter(outputs)) == "cover" else clip}],
    )
    captured = {}
    real_build = mv_singing.build_singing_prompt

    def spy(**kwargs):
        captured.update(kwargs)
        return real_build(**kwargs)

    monkeypatch.setattr(mv_singing, "build_singing_prompt", spy)

    wav = tmp_path / "s2.wav"
    _make_wav(wav, 5.0)
    task = service.create_task_from_paths(
        db, audio_tmp_path=wav, audio_source="upload",
        theme="唱歌", lyrics="测试歌词一句",
        reference_tmp_paths=[(composite, ch)], reference_roles=["composite"],
        task_type="sing", aspect_ratio="16:9",
        singing_style="bel_canto", singing_mood="gentle", motion_level="subtle",
        commit=True,
    )
    _run_to_awaiting(db, task.id)
    service.confirm_keyframes(db, task.id)
    _drain_segments(db, task.id)
    assert captured, "sing 分段未调用 build_singing_prompt"
    assert captured.get("style") == "bel_canto"
    assert captured.get("mood") == "gentle"
    assert captured.get("motion") == "subtle"
