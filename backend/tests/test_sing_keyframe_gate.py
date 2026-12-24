"""唱歌/普通 MV 关键帧人工确认门禁回归（P0）。

约束：
- mv、sing 全部关键帧就绪后必须停在 awaiting_keyframe_confirmation，
  用户确认前不得出现任何分段视频生成任务；
- digital manual 停在 awaiting_master_confirmation（母版确认），
  digital auto 是显式 opt-in 的批量模式直接继续；
- 确认接口只允许待确认状态、要求全部关键帧就绪，重复确认 409；
- 重新生成全部关键帧后必须重新审核，不能沿用旧的确认状态；
- worker 重启恢复不得把待确认任务改成失败或自动推进。
"""
from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models.base import Base
from app.models.mv import MvSegment, MvTask
from app.mv import executor as mv_executor
from app.mv import media as mv_media
from app.mv import service


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _make_wav(path: Path, seconds: float) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "pcm_s16le", str(path)],
        check=True, capture_output=True, timeout=120,
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'gate.db'}")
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
        mv_segment_max_attempts=2,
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


def _create(
    db,
    tmp_path: Path,
    *,
    task_type: str,
    refs: int = 1,
    review_mode: str | None = None,
    tag: str = "",
) -> MvTask:
    audio = tmp_path / f"a-{task_type}-{refs}.wav"
    if not audio.exists():
        _make_wav(audio, 12)
    references = []
    for index in range(refs):
        path = tmp_path / f"ref-{task_type}-{index}.png"
        path.write_bytes(_png_bytes())
        references.append((path, f"hash-{task_type}-{index}"))
    lyrics = "第一段\n第二段"
    return service.create_task(
        db,
        audio_tmp_path=audio,
        audio_hash=f"hash-{task_type}-{refs}-{review_mode}",
        audio_source="upload",
        audio_duration_ms=12000,
        audio_size_bytes=audio.stat().st_size,
        theme=("唱歌视频" if task_type == "sing" else "测试主题") + tag,
        lyrics=lyrics,
        reference_tmp_paths=references,
        task_type=task_type,
        aspect_ratio="9:16" if task_type != "mv" else "16:9",
        review_mode=review_mode,
        segment_seconds=service.SEGMENT_SECONDS,
        segment_frames=service.SEGMENT_FRAMES,
        segment_plan=[
            {"start_ms": 0, "end_ms": 6000, "target_frames": 145},
            {"start_ms": 6000, "end_ms": 12000, "target_frames": 145},
        ],
    )


def _run_keyframes(db, task: MvTask) -> MvTask:
    """驱动 worker 入口直到关键帧阶段结束（普通 MV 需先过形象资产阶段）。"""
    for _ in range(4):
        db.expire_all()
        row = db.get(MvTask, task.id)
        if row.status not in ("queued", "generating_assets", "generating_keyframes"):
            return row
        if row.status == "queued":
            assert service.claim_next_task(db).id == task.id
        mv_executor.execute_task(task.id)
    db.expire_all()
    return db.get(MvTask, task.id)


@pytest.mark.parametrize("task_type", ["mv", "sing"])
def test_mv_and_sing_stop_at_keyframe_confirmation(env, task_type):
    db, _factory, tmp = env
    task = _create(db, tmp, task_type=task_type)
    row = _run_keyframes(db, task)
    assert row.status == "awaiting_keyframe_confirmation"
    payload = service.serialize_task(row, service.list_segments(db, task.id), db)
    assert payload["can_confirm_keyframes"] is True
    assert payload["can_confirm_master"] is False
    # 待确认期间不可被任何 worker 当成可执行任务 / 可执行分段
    assert service.claim_next_task(db) is None
    assert service.claim_next_subtask(db) is None
    # 所有分段都已就绪但仍无视频产物
    segments = service.list_segments(db, task.id)
    assert all(seg.status == "keyframe_ready" and seg.keyframe_path for seg in segments)
    assert all(not seg.video_path for seg in segments)


def test_sing_confirm_moves_to_segments_once(env):
    db, _factory, tmp = env
    task = _create(db, tmp, task_type="sing")
    row = _run_keyframes(db, task)
    assert row.status == "awaiting_keyframe_confirmation"

    confirmed = service.confirm_keyframes(db, task.id)
    assert confirmed.status == "generating_segments"
    # 重复确认必须 409，不能重复触发生成
    with pytest.raises(HTTPException) as exc:
        service.confirm_keyframes(db, task.id)
    assert exc.value.detail["code"] == "mv_invalid_status"
    # 确认后才允许 worker 认领分段视频生成
    claimed = service.claim_next_subtask(db)
    assert claimed is not None and claimed[0].id == task.id
    assert claimed[1].status == "generating_video"


def test_digital_manual_waits_master_and_auto_is_explicit_opt_in(env):
    db, _factory, tmp = env
    manual = _create(db, tmp, task_type="digital", review_mode="manual")
    row = _run_keyframes(db, manual)
    assert row.status == "awaiting_master_confirmation"
    assert service.claim_next_task(db) is None and service.claim_next_subtask(db) is None
    with pytest.raises(HTTPException) as exc:
        service.confirm_keyframes(db, manual.id)
    assert exc.value.detail["code"] == "mv_invalid_status"
    assert service.confirm_master(db, manual.id).status == "generating_segments"

    auto = _create(db, tmp, task_type="digital", review_mode="auto")
    row = _run_keyframes(db, auto)
    assert row.status == "generating_segments"


def test_sing_confirm_rejected_when_keyframes_incomplete(env):
    db, _factory, tmp = env
    task = _create(db, tmp, task_type="sing")
    _run_keyframes(db, task)
    segments = service.list_segments(db, task.id)
    # 人为破坏一段：缺关键帧文件路径
    broken = db.get(MvSegment, segments[1].id)
    broken.keyframe_path = None
    db.commit()
    with pytest.raises(HTTPException) as exc:
        service.complete_keyframes(db, db.get(MvTask, task.id))
    assert exc.value.detail["code"] == "mv_keyframes_incomplete"
    with pytest.raises(HTTPException) as exc:
        service.confirm_keyframes(db, task.id)
    assert exc.value.detail["code"] == "mv_keyframes_incomplete"
    assert db.get(MvTask, task.id).status == "awaiting_keyframe_confirmation"


def test_sing_regenerate_keyframes_requires_reconfirm(env):
    db, _factory, tmp = env
    task = _create(db, tmp, task_type="sing")
    _run_keyframes(db, task)

    regenerated = service.regenerate_keyframes(db, task.id)
    assert regenerated.status == "generating_keyframes"
    assert int(regenerated.keyframe_regenerate_count) == 1
    segments = service.list_segments(db, task.id)
    assert all(seg.status == "pending" and not seg.keyframe_path for seg in segments)

    # 重新生成后仍必须回到待确认，而不是沿用旧的确认状态直接生成
    row = _run_keyframes(db, task)
    assert row.status == "awaiting_keyframe_confirmation"
    assert service.claim_next_subtask(db) is None
    assert service.confirm_keyframes(db, task.id).status == "generating_segments"


def test_sing_worker_recovery_keeps_awaiting_states(env):
    db, _factory, tmp = env
    waiting = _create(db, tmp, task_type="sing")
    _run_keyframes(db, waiting)
    pending = _create(db, tmp, task_type="sing", tag="-pending")
    service.claim_next_task(db)
    db.expire_all()
    assert db.get(MvTask, pending.id).status == "generating_keyframes"

    changed = service.recover_interrupted(db)
    assert changed >= 1
    db.expire_all()
    assert db.get(MvTask, waiting.id).status == "awaiting_keyframe_confirmation"
    assert db.get(MvTask, waiting.id).error_code is None
    broken = db.get(MvTask, pending.id)
    assert broken.status == "failed" and broken.error_code == "interrupted"


def test_sing_review_mode_is_ignored(env):
    db, _factory, tmp = env
    # 非数字人任务一律不落母版审核模式，唱歌仍走关键帧确认
    task = _create(db, tmp, task_type="sing", review_mode="manual")
    assert (task.review_mode or "auto") == "auto"
    row = _run_keyframes(db, task)
    assert row.status == "awaiting_keyframe_confirmation"


def test_sing_audio_ref_enabled_forced_on_create(env):
    db, _factory, tmp = env
    task = _create(db, tmp, task_type="sing")
    assert bool(task.audio_ref_enabled) is True
