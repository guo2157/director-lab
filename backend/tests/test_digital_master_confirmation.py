"""P0：数字人母版审核关口（awaiting_master_confirmation）。

要求（方案 §2.3）：
- digital 任务在 review_mode=manual 时，母版生成完成后停在 awaiting_master_confirmation，
  不自动进入 H3 视频生成；confirm 后才继续，regenerate 可重来；
- review_mode=auto 保持自动继续（批量场景）；
- sing 不受影响（永不进入该状态）；
- 状态迁移有服务端校验，不允许状态跳跃。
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
from app.models.mv import MvTask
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
    engine = make_engine(f"sqlite:///{tmp_path / 'master.db'}")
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


def _create_digital(db, tmp_path: Path, *, task_type="digital", review_mode="manual", refs=1):
    audio = tmp_path / f"a-{task_type}-{review_mode}-{refs}.wav"
    if not audio.exists():
        _make_wav(audio, 12)
    references = []
    for index in range(refs):
        path = tmp_path / f"ref-{task_type}-{index}.png"
        path.write_bytes(_png_bytes())
        references.append((path, f"hash-{task_type}-{index}"))
    return service.create_task(
        db,
        audio_tmp_path=audio,
        audio_hash=f"hash-{task_type}-{review_mode}-{refs}",
        audio_source="upload",
        audio_duration_ms=12000,
        audio_size_bytes=audio.stat().st_size,
        theme="数字人口播",
        lyrics="第一段\n第二段",
        reference_tmp_paths=references,
        task_type=task_type,
        aspect_ratio="9:16",
        review_mode=review_mode,
        segment_seconds=service.SEGMENT_SECONDS,
        segment_frames=service.SEGMENT_FRAMES,
        segment_plan=[
            {"start_ms": 0, "end_ms": 6000, "target_frames": 145},
            {"start_ms": 6000, "end_ms": 12000, "target_frames": 145},
        ],
    )


def test_manual_review_stops_at_master_confirmation(env, monkeypatch):
    db, _factory, tmp = env
    task = _create_digital(db, tmp, review_mode="manual", refs=1)
    monkeypatch.setattr(
        mv_executor, "_generate_keyframe", lambda **kwargs: pytest.fail("单图 composite 不应重绘")
    )
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    row = db.get(MvTask, task.id)
    assert row.status == "awaiting_master_confirmation"
    payload = service.serialize_task(row, service.list_segments(db, task.id), db)
    assert payload["can_confirm_master"] is True
    assert payload["review_mode"] == "manual"
    assert payload["master_url"]
    assert payload["status_label"] == "待确认数字人母版"

    # 确认后才进入分段视频
    confirmed = service.confirm_master(db, task.id)
    assert confirmed.status == "generating_segments"

    # 再点确认是非法状态迁移
    with pytest.raises(HTTPException) as exc:
        service.confirm_master(db, task.id)
    assert exc.value.detail["code"] == "mv_invalid_status"


def test_regenerate_master_resets_to_keyframes(env, monkeypatch):
    db, _factory, tmp = env
    task = _create_digital(db, tmp, review_mode="manual", refs=1)
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    assert db.get(MvTask, task.id).status == "awaiting_master_confirmation"

    regenerated = service.regenerate_master(db, task.id)
    assert regenerated.status == "generating_keyframes"
    assert regenerated.keyframe_regenerate_count == 1
    segments = service.list_segments(db, task.id)
    assert all(seg.status == "pending" and not seg.keyframe_path for seg in segments)

    # 重新执行后再次停在母版确认
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    assert db.get(MvTask, task.id).status == "awaiting_master_confirmation"


def test_auto_review_goes_straight_to_segments(env):
    db, _factory, tmp = env
    task = _create_digital(db, tmp, review_mode="auto", refs=1)
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    row = db.get(MvTask, task.id)
    assert row.status == "generating_segments"
    payload = service.serialize_task(row, service.list_segments(db, task.id), db)
    assert payload["can_confirm_master"] is False


def test_sing_task_never_waits_for_master_confirmation(env):
    """唱歌不进母版确认关口，但必须停在关键帧人工确认（不再是直接 generating_segments）。"""
    db, _factory, tmp = env
    task = _create_digital(db, tmp, task_type="sing", review_mode="manual", refs=1)
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    row = db.get(MvTask, task.id)
    assert row.status == "awaiting_keyframe_confirmation"
    payload = service.serialize_task(row, service.list_segments(db, task.id), db)
    assert payload["can_confirm_master"] is False
    assert payload["can_confirm_keyframes"] is True
    # 用户确认关键帧后才进入分段视频生成
    assert service.confirm_keyframes(db, task.id).status == "generating_segments"


def test_confirm_master_rejected_before_keyframes_ready(env):
    db, _factory, tmp = env
    task = _create_digital(db, tmp, review_mode="manual", refs=1)
    with pytest.raises(HTTPException) as exc:
        service.confirm_master(db, task.id)
    assert exc.value.detail["code"] == "mv_invalid_status"
