"""MV 状态机 mock 单元测试（文档 §9 测试策略）。

覆盖：创建 / 指纹复用 / 历史上限 → 关键帧 → 人工确认 → 分段流转 → 部分失败重试 →
全失败出口 → 重试上限 → 取消 → 重启恢复 → 拼接完成。
不调用真实 ComfyUI / GPU / LLM / FFmpeg。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.core.machine import get_machine_id
from app.models import ids
from app.models.base import Base
from app.models.mv import MvSegment, MvTask
from app.mv import service


@pytest.fixture()
def env(tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'mv.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        data_dir=tmp_path,
        media_dir=media,
        mv_tool_enabled=True,
        mv_history_limit=5,
        mv_max_segments=8,
        mv_min_free_bytes=0,
        mv_segment_max_attempts=2,
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    db = session_factory()
    try:
        yield db, settings, media, session_factory
    finally:
        db.close()


def _seed_task(
    db,
    media,
    *,
    status: str = "queued",
    segment_statuses: tuple[str, ...] = ("pending", "pending"),
    keyframe: bool = True,
    video: bool = False,
    attempts: int = 0,
    created_at: datetime | None = None,
    fingerprint: str | None = None,
    audio_hash: str = "audio-hash",
    theme: str = "测试主题",
    lyrics: str = "测试歌词",
) -> tuple[MvTask, list[MvSegment]]:
    task_id = ids.mv_task_id()
    task = MvTask(
        id=task_id,
        machine_id=get_machine_id(),
        audio_source="upload",
        audio_path=(media / "mv" / task_id / "audio.wav").as_posix(),
        audio_hash=audio_hash,
        audio_duration_ms=len(segment_statuses) * 10_000,
        audio_size_bytes=1024,
        theme=theme,
        lyrics=lyrics,
        reference_paths="[]",
        reference_hash="",
        fingerprint=fingerprint
        or service.build_fingerprint(
            machine_id=get_machine_id(),
            audio_hash=audio_hash,
            reference_hash="",
            theme=theme,
            lyrics=lyrics,
        ),
        status=status,
        progress=0.9 if status == "concatenating" else 0.0,
        segment_count=len(segment_statuses),
        segment_seconds=10.0,
        segment_frames=243,
        created_at=created_at,
    )
    db.add(task)
    db.flush()
    segments: list[MvSegment] = []
    for index, seg_status in enumerate(segment_statuses, start=1):
        seg = MvSegment(
            id=ids.mv_segment_id(),
            task_id=task.id,
            seq=index,
            start_ms=(index - 1) * 10_000,
            end_ms=index * 10_000,
            target_frames=243,
            description=f"第 {index} 段描述",
            status=seg_status,
            attempts=attempts if seg_status == "failed" else 0,
            keyframe_path=(
                (media / "mv" / task_id / f"kf_{index}.png").as_posix() if keyframe else None
            ),
            video_path=(
                (media / "mv" / task_id / f"seg_{index}.mp4").as_posix()
                if video and seg_status == "succeeded"
                else None
            ),
        )
        db.add(seg)
        segments.append(seg)
    db.commit()
    return task, segments


def _plan(count: int = 1) -> list[dict]:
    return [
        {"start_ms": index * 1000, "end_ms": (index + 1) * 1000, "target_frames": 124}
        for index in range(count)
    ]


def _audio_tmp(tmp_path, name: str):
    path = tmp_path / name
    path.write_bytes(b"fake-audio")
    return path


def test_full_flow_to_success(env):
    db, _settings, media, _ = env
    task, _ = _seed_task(db, media)

    claimed = service.claim_next_task(db)
    assert claimed is not None and claimed.id == task.id
    assert task.status == "generating_assets"
    assert task.progress == pytest.approx(0.02)

    # 形象资产阶段完成 → 进入关键帧阶段（无资产也允许，直接进入关键帧）
    service.complete_assets(db, task)
    assert task.status == "generating_keyframes"
    assert task.progress == pytest.approx(0.05)

    claimed = service.claim_next_task(db)
    assert claimed is not None and claimed.id == task.id
    assert task.status == "generating_keyframes"

    for seg in service.list_segments(db, task.id):
        service.start_segment_keyframe(db, seg)
        service.complete_segment_keyframe(db, seg, (media / f"{seg.id}.png").as_posix())

    service.complete_keyframes(db, task)
    assert task.status == "awaiting_keyframe_confirmation"
    assert task.progress == pytest.approx(0.3)

    service.confirm_keyframes(db, task.id)
    assert task.status == "generating_segments"

    first = service.claim_next_subtask(db)
    assert first is not None
    # 同一时间只允许一个分段处于 generating_video
    assert service.claim_next_subtask(db) is None
    first_task, first_seg = first
    service.complete_segment_video(db, first_task, first_seg, (media / "s1.mp4").as_posix())
    assert task.status == "generating_segments"
    assert task.progress == pytest.approx(0.6)

    second = service.claim_next_subtask(db)
    assert second is not None
    second_task, second_seg = second
    service.complete_segment_video(db, second_task, second_seg, (media / "s2.mp4").as_posix())
    assert task.status == "concatenating"
    assert task.progress == pytest.approx(0.9)

    claimed_concat = service.claim_next_task(db)
    assert claimed_concat is not None and claimed_concat.id == task.id
    assert claimed_concat.progress == pytest.approx(0.9)

    service.complete_concatenation(
        db, task, output_path=(media / "mv.mp4").as_posix(), output_duration_ms=20_000
    )
    assert task.status == "succeeded"
    assert task.progress == 1.0
    assert task.output_path and task.output_duration_ms == 20_000

    payload = service.serialize_task(task, service.list_segments(db, task.id))
    assert payload["status"] == "succeeded"
    assert payload["audio_url"] and payload["output_url"]
    assert all(seg["keyframe_url"] and seg["video_url"] for seg in payload["segments"])


def test_partial_failure_retry_reuses_success(env):
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db, media, status="generating_segments", segment_statuses=("keyframe_ready", "keyframe_ready")
    )

    first = service.claim_next_subtask(db)
    assert first is not None
    service.complete_segment_video(db, first[0], first[1], (media / "ok.mp4").as_posix())

    second = service.claim_next_subtask(db)
    assert second is not None
    service.fail_segment(db, second[0], second[1], error_code="comfy_failed", error_message="boom")
    assert task.status == "failed"
    assert task.error_code == "mv_all_segments_failed"
    assert "可重试失败段" in (task.error_message or "")
    assert segments[0].status == "succeeded"
    assert segments[0].video_path == (media / "ok.mp4").as_posix()

    service.retry_segment(db, task.id, segments[1].id)
    assert task.status == "generating_segments"
    assert segments[1].status == "pending"
    assert segments[1].attempts == 1

    retried = service.claim_next_subtask(db)
    assert retried is not None and retried[1].id == segments[1].id
    service.complete_segment_video(db, retried[0], retried[1], (media / "retry.mp4").as_posix())
    assert task.status == "concatenating"
    # 已成功分段不被重新生成
    assert segments[0].video_path == (media / "ok.mp4").as_posix()


def test_retry_attempts_require_force(env):
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db,
        media,
        status="generating_segments",
        segment_statuses=("succeeded", "failed"),
        video=True,
        attempts=2,
    )

    with pytest.raises(HTTPException) as exc:
        service.retry_segment(db, task.id, segments[1].id)
    assert exc.value.detail["code"] == "mv_attempts_exceeded"

    service.retry_segment(db, task.id, segments[1].id, force=True)
    assert segments[1].status == "pending"
    assert segments[1].attempts == 3


def test_cancel_stops_claim_and_blocks_retry(env):
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db, media, status="generating_segments", segment_statuses=("generating_video", "pending")
    )

    cancelled, remote = service.cancel_task(db, task.id)
    assert cancelled.status == "failed"
    assert cancelled.error_code == "cancelled"
    assert remote == []
    assert all(seg.status == "failed" and seg.error_code == "cancelled" for seg in segments)

    assert service.claim_next_task(db) is None
    assert service.claim_next_subtask(db) is None
    with pytest.raises(HTTPException) as exc:
        service.retry_segment(db, task.id, segments[1].id)
    assert exc.value.detail["code"] == "mv_task_cancelled"


def test_recover_interrupted_keeps_awaiting(env):
    db, _settings, media, _ = env
    running_task, running_segments = _seed_task(
        db,
        media,
        status="generating_keyframes",
        segment_statuses=("generating_keyframe",),
        created_at=datetime(2026, 1, 1, 0, 0, 1),
    )
    concat_task, _ = _seed_task(
        db,
        media,
        status="concatenating",
        segment_statuses=("succeeded",),
        video=True,
        created_at=datetime(2026, 1, 1, 0, 0, 2),
    )
    awaiting_task, awaiting_segments = _seed_task(
        db,
        media,
        status="awaiting_keyframe_confirmation",
        segment_statuses=("keyframe_ready",),
        created_at=datetime(2026, 1, 1, 0, 0, 3),
    )

    changed = service.recover_interrupted(db)
    assert changed == 3

    assert running_task.status == "failed" and running_task.error_code == "interrupted"
    assert running_segments[0].status == "failed"
    assert running_segments[0].error_code == "interrupted"
    assert concat_task.status == "failed" and concat_task.error_code == "interrupted"
    assert awaiting_task.status == "awaiting_keyframe_confirmation"
    assert awaiting_segments[0].status == "keyframe_ready"


def test_regenerate_keyframes_clears_artifacts(env):
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db,
        media,
        status="awaiting_keyframe_confirmation",
        segment_statuses=("keyframe_ready",),
        attempts=2,
    )

    service.regenerate_keyframes(db, task.id)
    assert task.status == "generating_keyframes"
    assert task.progress == 0.0
    assert segments[0].status == "pending"
    assert segments[0].keyframe_path is None
    assert segments[0].video_path is None
    assert segments[0].attempts == 0
    assert task.keyframe_regenerate_count == 1

    claimed = service.claim_next_task(db)
    assert claimed is not None and claimed.id == task.id
    assert task.status == "generating_keyframes"


def test_regenerate_keyframes_rejected_when_videos_exist(env):
    """已有分段成功产出视频时禁止整体重生成，避免误点清空已完成成果。"""
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db,
        media,
        status="failed",
        segment_statuses=("succeeded", "failed"),
        video=True,
    )
    task.error_code = "mv_all_segments_failed"
    db.commit()
    assert segments[0].video_path is not None

    with pytest.raises(HTTPException) as exc:
        service.regenerate_keyframes(db, task.id)
    assert exc.value.detail["code"] == "mv_videos_already_succeeded"
    # 拒绝后不得改动任何产物
    db.refresh(task)
    db.refresh(segments[0])
    assert segments[0].video_path is not None
    assert segments[0].status == "succeeded"
    assert task.status == "failed"


def test_regenerate_keyframes_requires_force_after_limit(env):
    """累计重生成次数达到上限后要求 force 二次确认。"""
    db, settings, media, _ = env
    task, _ = _seed_task(
        db,
        media,
        status="failed",
        segment_statuses=("failed",),
        keyframe=False,
    )
    for _ in range(int(settings.mv_keyframe_max_attempts)):
        service.regenerate_keyframes(db, task.id)
        task.status = "failed"
        db.commit()
    assert task.keyframe_regenerate_count == int(settings.mv_keyframe_max_attempts)

    with pytest.raises(HTTPException) as exc:
        service.regenerate_keyframes(db, task.id)
    assert exc.value.detail["code"] == "mv_keyframe_attempts_exceeded"

    service.regenerate_keyframes(db, task.id, force=True)
    assert task.keyframe_regenerate_count == int(settings.mv_keyframe_max_attempts) + 1
    assert task.status == "generating_keyframes"


def test_create_task_history_limit_and_eviction(env, tmp_path):
    db, _settings, media, _ = env
    base = datetime(2026, 1, 1, 0, 0, 0)
    seeded = []
    for index in range(5):
        task, _ = _seed_task(
            db,
            media,
            status="succeeded",
            segment_statuses=("succeeded",),
            video=True,
            created_at=base + timedelta(minutes=index),
            audio_hash=f"old-{index}",
            theme=f"旧主题 {index}",
        )
        seeded.append(task)

    with pytest.raises(HTTPException) as exc:
        service.create_task(
            db,
            audio_tmp_path=_audio_tmp(tmp_path, "a1.mp3"),
            audio_hash="new-audio",
            audio_source="upload",
            audio_duration_ms=1000,
            audio_size_bytes=10,
            theme="新主题",
            lyrics="测试歌词",
            reference_tmp_paths=[],
            segment_seconds=1.0,
            segment_frames=124,
            segment_plan=_plan(1),
        )
    detail = exc.value.detail
    assert detail["code"] == "history_limit_reached"
    assert detail["history_limit"] == 5
    assert detail["oldest_task_id"] == seeded[0].id

    created = service.create_task(
        db,
        audio_tmp_path=_audio_tmp(tmp_path, "a2.mp3"),
        audio_hash="new-audio",
        audio_source="upload",
        audio_duration_ms=1000,
        audio_size_bytes=10,
        theme="新主题",
        lyrics="测试歌词",
        reference_tmp_paths=[],
        segment_seconds=1.0,
        segment_frames=124,
        segment_plan=_plan(1),
        overwrite_oldest=True,
    )
    assert created.status == "queued"
    assert db.get(MvTask, seeded[0].id) is None
    # 进行中任务不会被淘汰：新任务 + 剩余 4 条历史
    assert len(service.list_tasks(db)) == 5


def test_history_filters_by_task_type_before_limit(env):
    db, _settings, media, _ = env
    base = datetime(2026, 1, 1, 0, 0, 0)
    digital, _ = _seed_task(db, media, audio_hash="digital", created_at=base)
    digital.task_type = "digital"
    for index in range(5):
        task, _ = _seed_task(
            db, media, audio_hash=f"mv-{index}", created_at=base + timedelta(minutes=index + 1),
        )
        task.task_type = "mv"
    db.commit()

    items = service.list_tasks(db, task_type="digital")
    assert [item.id for item in items] == [digital.id]
    with pytest.raises(HTTPException) as exc:
        service.list_tasks(db, task_type="unknown")
    assert exc.value.status_code == 422


def test_eviction_prefers_failed_over_older_succeeded(env, tmp_path):
    """覆盖目标优先失败记录，避免先删掉更早的成片。"""
    db, _settings, media, _ = env
    base = datetime(2026, 1, 1, 0, 0, 0)
    succeeded, _ = _seed_task(
        db,
        media,
        status="succeeded",
        segment_statuses=("succeeded",),
        video=True,
        created_at=base,
        audio_hash="succeeded",
        theme="最旧的成片",
    )
    failed, _ = _seed_task(
        db,
        media,
        status="failed",
        segment_statuses=("failed",),
        created_at=base + timedelta(minutes=1),
        audio_hash="failed",
        theme="较新的失败",
    )
    for index in range(3):
        _seed_task(
            db,
            media,
            status="awaiting_keyframe_confirmation",
            segment_statuses=("keyframe_ready",),
            created_at=base + timedelta(minutes=10 + index),
            audio_hash=f"pending-{index}",
            theme=f"待确认 {index}",
        )

    with pytest.raises(HTTPException) as exc:
        service.create_task(
            db,
            audio_tmp_path=_audio_tmp(tmp_path, "a1.mp3"),
            audio_hash="new-audio",
            audio_source="upload",
            audio_duration_ms=1000,
            audio_size_bytes=10,
            theme="新主题",
            lyrics="测试歌词",
            reference_tmp_paths=[],
            segment_seconds=1.0,
            segment_frames=124,
            segment_plan=_plan(1),
        )
    assert exc.value.detail["oldest_task_id"] == failed.id

    service.create_task(
        db,
        audio_tmp_path=_audio_tmp(tmp_path, "a2.mp3"),
        audio_hash="new-audio",
        audio_source="upload",
        audio_duration_ms=1000,
        audio_size_bytes=10,
        theme="新主题",
        lyrics="测试歌词",
        reference_tmp_paths=[],
        segment_seconds=1.0,
        segment_frames=124,
        segment_plan=_plan(1),
        overwrite_oldest=True,
    )
    assert db.get(MvTask, failed.id) is None
    assert db.get(MvTask, succeeded.id) is not None


def test_create_task_reuses_same_fingerprint(env, tmp_path):
    db, _settings, media, _ = env
    fingerprint = service.build_fingerprint(
        machine_id=get_machine_id(),
        audio_hash="same",
        reference_hash=service.build_reference_hash([]),
        theme="同一主题",
        lyrics="测试歌词",
    )
    old, _ = _seed_task(
        db,
        media,
        status="succeeded",
        segment_statuses=("succeeded",),
        video=True,
        fingerprint=fingerprint,
        audio_hash="same",
        theme="同一主题",
    )

    task = service.create_task(
        db,
        audio_tmp_path=_audio_tmp(tmp_path, "same.mp3"),
        audio_hash="same",
        audio_source="upload",
        audio_duration_ms=1000,
        audio_size_bytes=10,
        theme="同一主题",
        lyrics="测试歌词",
        reference_tmp_paths=[],
        segment_seconds=1.0,
        segment_frames=124,
        segment_plan=_plan(1),
    )
    assert task.id == old.id
    assert task.status == "queued"
    assert task.segment_count == 1
    assert len(service.list_segments(db, task.id)) == 1


def test_retry_concatenation_recovers_after_concat_failure(env):
    """拼接阶段失败：三条旧路径全堵，只有新增的重新拼接能救回。"""
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db, media, status="concatenating", segment_statuses=("succeeded",), video=True
    )
    assert segments[0].video_path is not None

    service.fail_concatenation(
        db, task, error_code="mv_processing_failed", error_message="模拟拼接失败"
    )
    assert task.status == "failed" and task.error_code == "mv_processing_failed"

    # 旧路径一：无法被认领
    assert service.claim_next_task(db) is None
    # 旧路径二：分段已成功，不能重试
    with pytest.raises(HTTPException) as retry_exc:
        service.retry_segment(db, task.id, segments[0].id)
    assert retry_exc.value.detail["code"] == "mv_invalid_status"
    # 旧路径三：整体重生成被视频保护拦下，且文案指向「重新拼接成片」
    with pytest.raises(HTTPException) as regen_exc:
        service.regenerate_keyframes(db, task.id, force=True)
    assert regen_exc.value.detail["code"] == "mv_videos_already_succeeded"
    assert "重新拼接成片" in regen_exc.value.detail["message"]

    # 新路径：复用已成功分段重新拼接
    recovered = service.retry_concatenation(db, task.id)
    assert recovered.status == "concatenating"
    assert recovered.progress == pytest.approx(0.9)
    assert recovered.error_code is None and recovered.error_message is None

    claimed = service.claim_next_task(db)
    assert claimed is not None and claimed.id == task.id


def test_retry_concatenation_requires_all_segments_succeeded(env):
    """还存在失败分段时不允许直接重拼，必须先把分段补成功。"""
    db, _settings, media, _ = env
    task, _segments = _seed_task(
        db, media, status="failed", segment_statuses=("succeeded", "failed"), video=True
    )
    task.error_code = "mv_all_segments_failed"
    db.commit()

    with pytest.raises(HTTPException) as exc:
        service.retry_concatenation(db, task.id)
    assert exc.value.detail["code"] == "mv_segments_incomplete"
    assert "2" in exc.value.detail["message"]
    # 拒绝后状态不变
    assert task.status == "failed" and task.error_code == "mv_all_segments_failed"


def test_cancelled_task_cannot_regenerate_keyframes(env):
    """已取消任务不允许通过重生成关键帧复活，与 retry_segment 守卫对齐。"""
    db, _settings, media, _ = env
    task, _segments = _seed_task(
        db, media, status="awaiting_keyframe_confirmation", segment_statuses=("keyframe_ready",)
    )
    service.cancel_task(db, task.id)
    assert task.status == "failed" and task.error_code == "cancelled"

    with pytest.raises(HTTPException) as exc:
        service.regenerate_keyframes(db, task.id)
    assert exc.value.detail["code"] == "mv_task_cancelled"
    assert task.status == "failed" and task.error_code == "cancelled"


def test_cancelled_task_cannot_retry_concatenation(env):
    """已取消任务不允许通过重新拼接复活。"""
    db, _settings, media, _ = env
    task, _segments = _seed_task(
        db, media, status="concatenating", segment_statuses=("succeeded",), video=True
    )
    service.cancel_task(db, task.id)
    assert task.status == "failed" and task.error_code == "cancelled"

    with pytest.raises(HTTPException) as exc:
        service.retry_concatenation(db, task.id)
    assert exc.value.detail["code"] == "mv_task_cancelled"


def test_regenerate_keyframes_message_distinguishes_segment_failure(env):
    """有失败分段时，提示应指向「仅重试本段」而不是重新拼接。"""
    db, _settings, media, _ = env
    task, _ = _seed_task(
        db, media, status="failed", segment_statuses=("succeeded", "failed"), video=True
    )
    task.error_code = "mv_all_segments_failed"
    db.commit()

    with pytest.raises(HTTPException) as exc:
        service.regenerate_keyframes(db, task.id)
    assert exc.value.detail["code"] == "mv_videos_already_succeeded"
    assert "仅重试本段" in exc.value.detail["message"]


def test_retry_failed_segments_resumes_cancelled_task(env):
    """一键生成视频：已取消任务可重排全部未成功分段，已成功分段与首帧复用。"""
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db,
        media,
        status="generating_segments",
        segment_statuses=("succeeded", "generating_video", "pending"),
        video=True,
    )
    service.cancel_task(db, task.id)
    assert task.status == "failed" and task.error_code == "cancelled"

    service.retry_failed_segments(db, task.id)
    assert task.status == "generating_segments"
    assert task.error_code is None
    assert task.finished_at is None
    assert segments[0].status == "succeeded"
    assert segments[1].status == "pending" and segments[1].attempts == 1
    assert segments[2].status == "pending" and segments[2].attempts == 1


def test_retry_failed_segments_requires_keyframes_and_force(env):
    db, _settings, media, _ = env
    no_kf_task, _ = _seed_task(
        db, media, status="failed", segment_statuses=("failed",), keyframe=False
    )
    with pytest.raises(HTTPException) as exc:
        service.retry_failed_segments(db, no_kf_task.id)
    assert exc.value.detail["code"] == "mv_keyframes_incomplete"

    task, segments = _seed_task(
        db, media, status="failed", segment_statuses=("failed",), attempts=2
    )
    with pytest.raises(HTTPException) as exc:
        service.retry_failed_segments(db, task.id)
    assert exc.value.detail["code"] == "mv_attempts_exceeded"

    service.retry_failed_segments(db, task.id, force=True)
    assert task.status == "generating_segments"
    assert segments[0].status == "pending" and segments[0].attempts == 3


def test_regenerate_segment_from_succeeded_restarts_and_recomposes(env):
    """已完成任务可单段重新生成：清空旧成片、只重跑目标段，其余分段复用。"""
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db,
        media,
        status="succeeded",
        segment_statuses=("succeeded", "succeeded"),
        video=True,
    )
    task.output_path = (media / "out.mp4").as_posix()
    task.output_duration_ms = 20_000
    task.progress = 1.0
    db.commit()

    result = service.regenerate_segment(db, task.id, segments[1].id)
    assert result.status == "generating_segments"
    assert result.progress == pytest.approx(0.6)
    assert result.output_path is None and result.output_duration_ms is None
    assert segments[0].status == "succeeded"
    assert segments[1].status == "pending"
    assert segments[1].attempts == 1
    # 旧分段视频记录保留，重新生成失败时可继续预览
    assert segments[1].video_path is not None

    claimed = service.claim_next_subtask(db)
    assert claimed is not None and claimed[1].id == segments[1].id
    service.complete_segment_video(
        db, claimed[0], claimed[1], (media / "new.mp4").as_posix()
    )
    assert task.status == "concatenating"
    assert task.progress == pytest.approx(0.9)


def test_regenerate_segment_allows_awaiting_storyboard_review(env):
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db,
        media,
        status="awaiting_storyboard_review",
        segment_statuses=("succeeded", "succeeded"),
        video=True,
    )
    service.regenerate_segment(db, task.id, segments[0].id)
    assert task.status == "generating_segments"
    assert segments[0].status == "pending"


def test_regenerate_segment_rejects_invalid_status_and_non_succeeded(env):
    db, _settings, media, _ = env
    running, running_segs = _seed_task(
        db, media, status="concatenating", segment_statuses=("succeeded",), video=True
    )
    with pytest.raises(HTTPException) as exc:
        service.regenerate_segment(db, running.id, running_segs[0].id)
    assert exc.value.detail["code"] == "mv_invalid_status"

    failed_task, failed_segs = _seed_task(
        db,
        media,
        status="succeeded",
        segment_statuses=("succeeded", "failed"),
        video=True,
    )
    with pytest.raises(HTTPException) as exc:
        service.regenerate_segment(db, failed_task.id, failed_segs[1].id)
    assert exc.value.detail["code"] == "mv_invalid_status"

    cancelled_task, cancelled_segs = _seed_task(
        db, media, status="generating_segments", segment_statuses=("succeeded",), video=True
    )
    service.cancel_task(db, cancelled_task.id)
    with pytest.raises(HTTPException) as exc:
        service.regenerate_segment(db, cancelled_task.id, cancelled_segs[0].id)
    assert exc.value.detail["code"] == "mv_task_cancelled"


def test_regenerate_segment_requires_force_after_attempt_limit(env):
    db, _settings, media, _ = env
    task, segments = _seed_task(
        db, media, status="succeeded", segment_statuses=("succeeded",), video=True
    )
    segments[0].attempts = 2
    db.commit()

    with pytest.raises(HTTPException) as exc:
        service.regenerate_segment(db, task.id, segments[0].id)
    assert exc.value.detail["code"] == "mv_attempts_exceeded"

    service.regenerate_segment(db, task.id, segments[0].id, force=True)
    assert task.status == "generating_segments"
    assert segments[0].status == "pending" and segments[0].attempts == 3
