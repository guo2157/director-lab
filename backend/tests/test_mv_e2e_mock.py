"""MV 全流程 mock 端到端测试：走 worker 真实入口串联整条流水线。

覆盖：创建任务 -> 认领 -> 关键帧 -> 人工确认 -> 逐段视频（串行约束）-> 拼接 -> 成片，
以及中途取消、孤立上传清理。

与 test_mv_state_machine.py 的分工：
- 后者直接调用 service 的 claim/complete，只验证状态机本身；
- 本文件调用 executor.execute_task / execute_subtask（worker 线程真实入口），
  验证执行器与状态机、文件落盘、FFmpeg 拼接链路之间的衔接。

ComfyUI / GPU / LLM 全部 mock；FFmpeg 真实调用（标准化 / 拼接 / 混音 / 探测）。
"""
from __future__ import annotations

import io
import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models.base import Base
from app.models.mv import MvTask
from app.mv import executor as mv_executor
from app.mv import media as mv_media
from app.mv import service


def _make_wav(path: Path, seconds: float) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=" + str(seconds),
            "-c:a", "pcm_s16le", str(path),
        ],
        check=True, capture_output=True, timeout=120,
    )


def _make_mp4(path: Path, seconds: float) -> bytes:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-nostdin",
            "-f", "lavfi",
            "-i", "testsrc=size=512x288:rate=24:duration=" + str(seconds),
            "-r", "24", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True, capture_output=True, timeout=300,
    )
    return path.read_bytes()


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def mock_env(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine("sqlite:///" + str(tmp_path / "mv_e2e.db"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        data_dir=tmp_path,
        media_dir=media_dir,
        render_mock=True,
        mv_tool_enabled=True,
        mv_history_limit=5,
        mv_max_segments=8,
        mv_min_free_bytes=0,
        mv_segment_max_attempts=2,
    )
    # executor / service / media 各自 import 了 get_settings，需分别替换
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_executor, "get_settings", lambda: settings)
    monkeypatch.setattr(mv_media, "get_settings", lambda: settings)
    # executor 内部用 SessionLocal 开短事务，指向同一个临时库
    monkeypatch.setattr(mv_executor, "SessionLocal", factory)
    # 资产阶段不发起真实 LLM：固定 1 角色 + 1 场景，走 mock 渲染生成资产图
    monkeypatch.setattr(
        "app.mv.assets.generate_asset_specs",
        lambda theme, lyrics="": {
            "characters": [{"name": "主角", "description": "测试角色描述"}],
            "scenes": [{"name": "场景", "description": "测试场景描述"}],
            "props": [],
        },
    )
    db = factory()
    try:
        yield db, settings, media_dir, tmp_path
    finally:
        db.close()


def _create_task(db, tmp_path: Path, seconds: float) -> MvTask:
    wav = tmp_path / ("src_" + str(int(seconds * 10)) + ".wav")
    _make_wav(wav, seconds)
    duration_ms = int(round(seconds * 1000))
    plan = mv_media.build_segment_plan(total_duration_ms=duration_ms)
    for index, item in enumerate(plan, start=1):
        item["description"] = "第 " + str(index) + " 段端到端描述"
    return service.create_task(
        db,
        audio_tmp_path=wav,
        audio_hash="e2e-" + str(int(seconds * 10)),
        audio_source="upload",
        audio_duration_ms=duration_ms,
        audio_size_bytes=wav.stat().st_size,
        theme="端到端 mock 测试主题",
        lyrics="端到端 mock 测试歌词",
        reference_tmp_paths=[],
        segment_seconds=service.SEGMENT_SECONDS,
        segment_frames=service.SEGMENT_FRAMES,
        segment_plan=plan,
    )


def _keyframes_ready(db, task_id: str) -> None:
    # 阶段一：形象资产（角色定妆 / 场景基准）生成完成后进入关键帧阶段
    claimed = service.claim_next_task(db)
    assert claimed is not None and claimed.id == task_id
    assert claimed.status == "generating_assets"
    mv_executor.execute_task(task_id)
    db.expire_all()
    # 阶段二：关键帧生成
    claimed = service.claim_next_task(db)
    assert claimed is not None and claimed.id == task_id
    assert claimed.status == "generating_keyframes"
    mv_executor.execute_task(task_id)
    db.expire_all()


def _drain_segments(db, task_id: str) -> int:
    """逐段认领并执行；每次认领后立刻再认领一次，验证全局只允许 1 段并发。"""
    done = 0
    while True:
        picked = service.claim_next_subtask(db)
        if picked is None:
            return done
        assert service.claim_next_subtask(db) is None
        _task, seg = picked
        mv_executor.execute_subtask(task_id, seg.id)
        db.expire_all()
        done += 1


def test_e2e_full_flow_single_segment(mock_env, monkeypatch):
    db, _settings, _media_dir, tmp_path = mock_env
    png = _png_bytes()
    clip = _make_mp4(tmp_path / "clip_long.mp4", 20.0)

    def fake_outputs(outputs, job_id):
        name = next(iter(outputs))
        return [{"content": png if name == "cover" else clip}]

    monkeypatch.setattr("app.services.mock_render.mock_outputs", fake_outputs)

    task = _create_task(db, tmp_path, 10.0)
    task_id = task.id
    assert task.status == "queued"
    assert len(service.list_segments(db, task_id)) == 1

    _keyframes_ready(db, task_id)
    task = db.get(MvTask, task_id)
    assert task.status == "awaiting_keyframe_confirmation"
    assert task.progress == pytest.approx(0.3, abs=1e-6)
    seg = service.list_segments(db, task_id)[0]
    assert seg.status == "keyframe_ready"
    assert seg.keyframe_path and Path(seg.keyframe_path).is_file()

    service.confirm_keyframes(db, task_id)
    assert db.get(MvTask, task_id).status == "generating_segments"

    assert _drain_segments(db, task_id) == 1
    db.expire_all()
    task = db.get(MvTask, task_id)
    assert task.status == "concatenating"
    seg = service.list_segments(db, task_id)[0]
    assert seg.status == "succeeded"
    assert seg.video_path and Path(seg.video_path).is_file()

    assert service.claim_next_task(db) is not None
    mv_executor.execute_task(task_id)
    db.expire_all()

    final = db.get(MvTask, task_id)
    assert final.status == "succeeded", final.error_message
    assert final.error_code is None
    assert final.output_path and Path(final.output_path).is_file()
    assert abs((final.output_duration_ms or 0) - 10_000) <= 200
    assert final.progress == pytest.approx(1.0, abs=1e-6)


def test_e2e_multi_segment_progress_and_concat(mock_env, monkeypatch):
    db, _settings, _media_dir, tmp_path = mock_env
    png = _png_bytes()
    clip = _make_mp4(tmp_path / "clip_long2.mp4", 20.0)

    def fake_outputs(outputs, job_id):
        name = next(iter(outputs))
        return [{"content": png if name == "cover" else clip}]

    monkeypatch.setattr("app.services.mock_render.mock_outputs", fake_outputs)

    task = _create_task(db, tmp_path, 20.0)
    task_id = task.id
    assert len(service.list_segments(db, task_id)) == 2

    _keyframes_ready(db, task_id)
    assert db.get(MvTask, task_id).status == "awaiting_keyframe_confirmation"

    service.confirm_keyframes(db, task_id)

    assert _drain_segments(db, task_id) == 2
    db.expire_all()
    task = db.get(MvTask, task_id)
    assert task.status == "concatenating"
    assert all(seg.status == "succeeded" for seg in service.list_segments(db, task_id))

    assert service.claim_next_task(db) is not None
    mv_executor.execute_task(task_id)
    db.expire_all()
    final = db.get(MvTask, task_id)
    assert final.status == "succeeded", final.error_message
    assert abs((final.output_duration_ms or 0) - 20_000) <= 200


def test_e2e_concat_failure_then_retry_reuses_segments(mock_env, monkeypatch):
    """拼接阶段失败后走 retry_concatenation 恢复：分段视频复用，不再占用显卡。"""
    db, _settings, _media_dir, tmp_path = mock_env
    png = _png_bytes()
    clip = _make_mp4(tmp_path / 'clip_ok.mp4', 20.0)

    def fake_outputs(outputs, job_id):
        name = next(iter(outputs))
        return [{'content': png if name == 'cover' else clip}]

    monkeypatch.setattr('app.services.mock_render.mock_outputs', fake_outputs)

    task = _create_task(db, tmp_path, 10.0)
    task_id = task.id
    _keyframes_ready(db, task_id)
    service.confirm_keyframes(db, task_id)
    assert _drain_segments(db, task_id) == 1
    db.expire_all()

    seg = service.list_segments(db, task_id)[0]
    video_path = seg.video_path
    keyframe_path = seg.keyframe_path
    assert video_path and Path(video_path).is_file()

    # 模拟拼接失败（FFmpeg 异常 / 成片时长校验超差 / 磁盘不足都会走到这里）
    task = db.get(MvTask, task_id)
    service.fail_concatenation(
        db, task, error_code='mv_processing_failed', error_message='模拟拼接失败'
    )
    db.expire_all()
    task = db.get(MvTask, task_id)
    assert task.status == 'failed' and task.error_code == 'mv_processing_failed'

    # 修复前的路径全部失效
    assert service.claim_next_task(db) is None
    with pytest.raises(HTTPException) as regen_exc:
        service.regenerate_keyframes(db, task_id, force=True)
    assert regen_exc.value.detail['code'] == 'mv_videos_already_succeeded'

    # 新路径：复用已成功分段重新拼接
    service.retry_concatenation(db, task_id)
    db.expire_all()
    assert db.get(MvTask, task_id).status == 'concatenating'
    seg_after = service.list_segments(db, task_id)[0]
    assert seg_after.video_path == video_path
    assert seg_after.keyframe_path == keyframe_path
    assert Path(video_path).is_file()

    assert service.claim_next_task(db) is not None
    mv_executor.execute_task(task_id)
    db.expire_all()
    final = db.get(MvTask, task_id)
    assert final.status == 'succeeded', final.error_message
    assert final.output_path and Path(final.output_path).is_file()
    assert abs((final.output_duration_ms or 0) - 10_000) <= 200


def test_e2e_restart_interrupted_concat_can_retry(mock_env, monkeypatch):
    """worker 重启把 concatenating 置为 failed(interrupted) 后，仍能复用分段重新拼接。"""
    db, _settings, _media_dir, tmp_path = mock_env
    png = _png_bytes()
    clip = _make_mp4(tmp_path / 'clip_restart.mp4', 20.0)

    def fake_outputs(outputs, job_id):
        name = next(iter(outputs))
        return [{'content': png if name == 'cover' else clip}]

    monkeypatch.setattr('app.services.mock_render.mock_outputs', fake_outputs)

    task = _create_task(db, tmp_path, 10.0)
    task_id = task.id
    _keyframes_ready(db, task_id)
    service.confirm_keyframes(db, task_id)
    assert _drain_segments(db, task_id) == 1
    db.expire_all()
    assert db.get(MvTask, task_id).status == 'concatenating'

    # 模拟 worker 重启恢复
    assert service.recover_interrupted(db) >= 1
    db.expire_all()
    task = db.get(MvTask, task_id)
    assert task.status == 'failed' and task.error_code == 'interrupted'
    seg = service.list_segments(db, task_id)[0]
    assert seg.status == 'succeeded'
    assert seg.video_path and Path(seg.video_path).is_file()
    # 中断后不会被自动重新认领
    assert service.claim_next_task(db) is None

    service.retry_concatenation(db, task_id)
    db.expire_all()
    assert db.get(MvTask, task_id).status == 'concatenating'
    assert service.claim_next_task(db) is not None
    mv_executor.execute_task(task_id)
    db.expire_all()
    final = db.get(MvTask, task_id)
    assert final.status == 'succeeded', final.error_message
    assert final.output_path and Path(final.output_path).is_file()


def test_e2e_cancel_midway_blocks_claim_and_retry(mock_env, monkeypatch):
    db, _settings, _media_dir, tmp_path = mock_env
    png = _png_bytes()

    monkeypatch.setattr(
        "app.services.mock_render.mock_outputs", lambda outputs, job_id: [{"content": png}]
    )

    task = _create_task(db, tmp_path, 10.0)
    task_id = task.id
    _keyframes_ready(db, task_id)
    service.confirm_keyframes(db, task_id)

    picked = service.claim_next_subtask(db)
    assert picked is not None

    service.cancel_task(db, task_id)
    task = db.get(MvTask, task_id)
    assert task.status == "failed" and task.error_code == "cancelled"
    assert service.claim_next_subtask(db) is None

    seg = service.list_segments(db, task_id)[0]
    with pytest.raises(HTTPException) as exc:
        service.retry_segment(db, task_id, seg.id)
    assert exc.value.detail["code"] == "mv_task_cancelled"


def test_cleanup_orphan_uploads(mock_env):
    _db, _settings, _media_dir, _tmp = mock_env
    root = mv_media.uploads_dir()
    stale = root / "stale.bin"
    stale.write_bytes(b"x")
    past = time.time() - 25 * 3600
    os.utime(stale, (past, past))
    fresh = root / "fresh.bin"
    fresh.write_bytes(b"y")

    assert mv_media.cleanup_orphan_uploads() == 1
    assert not stale.exists()
    assert fresh.exists()


def _create_digital_task(db, tmp_path: Path, references: list[Path]) -> MvTask:
    audio = tmp_path / "digital.wav"
    _make_wav(audio, 20)
    return service.create_task(
        db,
        audio_tmp_path=audio,
        audio_hash=f"digital-{len(references)}",
        audio_source="upload",
        audio_duration_ms=20000,
        audio_size_bytes=audio.stat().st_size,
        theme="数字人口播",
        lyrics="第一段\n第二段",
        reference_tmp_paths=[(path, f"ref-{index}") for index, path in enumerate(references)],
        task_type="digital",
        segment_seconds=service.SEGMENT_SECONDS,
        segment_frames=service.SEGMENT_FRAMES,
        segment_plan=[
            {"start_ms": 0, "end_ms": 10000, "target_frames": 240},
            {"start_ms": 10000, "end_ms": 20000, "target_frames": 240},
        ],
    )


def test_digital_single_reference_reused_without_keyframe_render(mock_env, monkeypatch):
    db, _settings, _media_dir, tmp = mock_env
    reference = tmp / "speaker.png"
    reference.write_bytes(_png_bytes())
    task = _create_digital_task(db, tmp, [reference])
    monkeypatch.setattr(
        mv_executor, "_generate_keyframe",
        lambda **kwargs: pytest.fail("单图口播不应重新生成关键帧"),
    )
    monkeypatch.setattr(
        mv_executor, "_generate_digital_master",
        lambda **kwargs: pytest.fail("单图 composite 口播不应重绘母版"),
    )

    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    segments = service.list_segments(db, task.id)
    assert db.get(MvTask, task.id).status == "generating_segments"
    assert len(segments) == 2
    # 母版复制到任务 keyframes 目录并按画幅归一化（16:9 → 1792×1024），不再指向上传原图
    masters = {seg.keyframe_path for seg in segments}
    assert len(masters) == 1
    master = Path(next(iter(masters)))
    assert master.is_file() and "keyframes" in master.parts
    with Image.open(master) as image:
        assert image.size == (1792, 1024)
    assert all(seg.status == "keyframe_ready" for seg in segments)


def test_digital_two_references_render_one_shared_master(mock_env, monkeypatch):
    db, _settings, _media_dir, tmp = mock_env
    scene = tmp / "scene.png"
    person = tmp / "person.png"
    scene.write_bytes(_png_bytes())
    person.write_bytes(_png_bytes())
    task = _create_digital_task(db, tmp, [scene, person])
    calls = []

    def fake_master(**kwargs):
        calls.append(kwargs)
        return _png_bytes()

    monkeypatch.setattr(mv_executor, "_generate_digital_master", fake_master)
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    segments = service.list_segments(db, task.id)
    assert len(calls) == 1
    stored_scene, stored_person = service.reference_paths(task)
    assert calls[0]["scene"] == stored_scene
    assert calls[0]["portrait"] == stored_person
    assert calls[0]["aspect_ratio"] == "16:9"
    assert len({seg.keyframe_path for seg in segments}) == 1
    assert all(seg.status == "keyframe_ready" for seg in segments)
