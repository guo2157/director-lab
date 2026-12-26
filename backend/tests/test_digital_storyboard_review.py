"""数字人口播分镜接入状态机：分段视频全部成功后停在 awaiting_storyboard_review，
用户确认分镜（POST /tasks/{id}/storyboard/confirm）后才进入 concatenating 合成成片。
"""
from __future__ import annotations

import io
import subprocess
import uuid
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
from app.mv import service, storyboard_store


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
    engine = make_engine(f"sqlite:///{tmp_path / 'review.db'}")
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
    import app.integrations.llm as llm_module

    monkeypatch.setattr(llm_module, "LLMClient", lambda *a, **k: None)
    db = factory()
    try:
        yield db, factory, tmp_path
    finally:
        db.close()


def _create_digital(
    db, tmp_path: Path, *, task_type="digital", lyrics="第一段\n第二段", review_mode="manual"
):
    tag = uuid.uuid4().hex[:8]
    audio = tmp_path / f"a-{tag}.wav"
    _make_wav(audio, 12)
    ref = tmp_path / f"ref-{tag}.png"
    ref.write_bytes(_png_bytes())
    return service.create_task(
        db,
        audio_tmp_path=audio,
        audio_hash=f"hash-{tag}",
        audio_source="upload",
        audio_duration_ms=12000,
        audio_size_bytes=audio.stat().st_size,
        theme="数字人口播",
        lyrics=lyrics,
        reference_tmp_paths=[(ref, f"hash-{tag}-0")],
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


def _drive_to_segments(db, task):
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    assert db.get(MvTask, task.id).status == "awaiting_master_confirmation"
    assert service.confirm_master(db, task.id).status == "generating_segments"
    db.expire_all()
    return db.get(MvTask, task.id)


def _finish_segment_videos(db, task_id: str) -> MvTask:
    for seg in service.list_segments(db, task_id):
        service._set_segment_status(seg, "generating_video")
        db.commit()
        task = db.get(MvTask, task_id)
        service.complete_segment_video(db, task, seg, f"/tmp/{seg.id}.mp4")
    db.expire_all()
    return db.get(MvTask, task_id)


def _save_storyboard(db, task) -> None:
    storyboard_store.save_plan(
        db,
        task,
        [
            {"shot_type": "presenter", "start_ms": 0, "end_ms": 6000,
             "script_text": "开场", "caption_text": "开场"},
            {"shot_type": "broll_image", "start_ms": 6000, "end_ms": 12000,
             "script_text": "图解", "caption_text": "图解"},
        ],
        None,
    )


def test_storyboard_gate_pauses_task_before_concatenation(env):
    db, _factory, tmp = env
    task = _drive_to_segments(db, _create_digital(db, tmp))
    _save_storyboard(db, task)

    task = _finish_segment_videos(db, task.id)
    assert task.status == "awaiting_storyboard_review"
    payload = service.serialize_task(task, service.list_segments(db, task.id), db)
    assert payload["can_confirm_storyboard"] is True
    assert payload["status_label"] == "待确认分镜"
    assert payload["has_output"] is False

    confirmed = service.confirm_storyboard(db, task.id)
    assert confirmed.status == "concatenating"
    payload = service.serialize_task(confirmed, service.list_segments(db, task.id), db)
    assert payload["can_confirm_storyboard"] is False

    # 再次确认是非法状态迁移
    with pytest.raises(HTTPException) as exc:
        service.confirm_storyboard(db, task.id)
    assert exc.value.detail["code"] == "mv_invalid_status"


def test_without_storyboard_goes_straight_to_concatenation(env):
    db, _factory, tmp = env
    # 上传音频模式没有文案 → 不会自动生成分镜 → 不经过待确认分镜关口
    task = _drive_to_segments(db, _create_digital(db, tmp, lyrics=""))
    task = _finish_segment_videos(db, task.id)
    assert task.status == "concatenating"
    payload = service.serialize_task(task, service.list_segments(db, task.id), db)
    assert payload["can_confirm_storyboard"] is False


def test_sing_task_never_pauses_for_storyboard_review(env):
    db, _factory, tmp = env
    task = _create_digital(db, tmp, task_type="sing")
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    assert db.get(MvTask, task.id).status == "awaiting_keyframe_confirmation"
    assert service.confirm_keyframes(db, task.id).status == "generating_segments"
    db.expire_all()
    task = _finish_segment_videos(db, task.id)
    assert task.status == "concatenating"


def test_keyframes_auto_plan_storyboard_for_digital_with_script(env):
    db, _factory, tmp = env
    task = _drive_to_segments(db, _create_digital(db, tmp))
    plan = storyboard_store.get_plan(db, task.id)
    assert not plan["shots"], "口播只需要字幕，不再自动生成分镜镜头"
    assert plan["captions"], "关键帧完成后应自动生成与口播文案对应的字幕"
    assert all(0 <= cap["start_ms"] < cap["end_ms"] <= 12000 for cap in plan["captions"])


def test_auto_review_mode_never_pauses_for_storyboard(env):
    db, _factory, tmp = env
    task = _create_digital(db, tmp, review_mode="auto")
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    task = db.get(MvTask, task.id)
    assert task.status == "generating_segments"
    assert storyboard_store.get_plan(db, task.id)["captions"], "auto 模式也应自动生成字幕"
    task = _finish_segment_videos(db, task.id)
    assert task.status == "concatenating", "auto 模式不经过待确认分镜关口"


def test_existing_storyboard_not_overwritten_by_auto_plan(env):
    db, _factory, tmp = env
    task = _create_digital(db, tmp)
    storyboard_store.save_plan(
        db, task,
        [{"shot_type": "presenter", "start_ms": 0, "end_ms": 12000,
          "script_text": "整段", "caption_text": "整段"}],
        None,
    )
    assert service.claim_next_task(db).id == task.id
    mv_executor.execute_task(task.id)
    db.expire_all()
    shots = storyboard_store.get_plan(db, task.id)["shots"]
    assert len(shots) == 1 and shots[0]["script_text"] == "整段"


def test_confirm_storyboard_rejected_before_segments(env):
    db, _factory, tmp = env
    task = _create_digital(db, tmp)
    with pytest.raises(HTTPException) as exc:
        service.confirm_storyboard(db, task.id)
    assert exc.value.detail["code"] == "mv_invalid_status"


def test_regenerate_segment_returns_to_storyboard_gate(env):
    """待确认分镜时单段重新生成：回到分段阶段，该段完成后重新停在待确认分镜。"""
    db, _factory, tmp = env
    task = _drive_to_segments(db, _create_digital(db, tmp))
    _save_storyboard(db, task)
    task = _finish_segment_videos(db, task.id)
    assert task.status == "awaiting_storyboard_review"

    target = service.list_segments(db, task.id)[0]
    service.regenerate_segment(db, task.id, target.id)
    db.expire_all()
    task = db.get(MvTask, task.id)
    assert task.status == "generating_segments"
    assert db.get(MvSegment, target.id).status == "pending"

    seg = db.get(MvSegment, target.id)
    service._set_segment_status(seg, "generating_video")
    db.commit()
    service.complete_segment_video(db, task, seg, f"/tmp/{seg.id}.mp4")
    db.expire_all()
    assert db.get(MvTask, task.id).status == "awaiting_storyboard_review"
