"""Phase D D4 验收：分镜图审核门禁 + 审核过期。"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import HTTPException

from app.models import Asset, Job, Project, Scene, Shot, ids
from app.services.keyframe_gate import (
    REASON_MISSING,
    REASON_PENDING,
    REASON_REJECTED,
    REASON_STALE,
    assert_keyframe_gate,
    evaluate_keyframe_gate,
)


def _now():
    return datetime.now()


def _project(db, *, review_on: bool) -> Project:
    p = Project(
        id=ids.project_id(),
        name="D4 分镜门禁",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        settings={"review_policy": {"asset_review": review_on, "keyframe_review": review_on}},
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(p)
    db.commit()
    return p


def _shot(db, tmp_path, project_id: str, *, seq: int = 1) -> tuple[Shot, Scene]:
    scene = Scene(id=ids.scene_id(), project_id=project_id, episode=1, seq=seq, title="客厅")
    db.add(scene)
    db.flush()
    shot = Shot(
        id=ids.shot_id(),
        scene_id=scene.id,
        episode=1,
        seq=seq,
        shot_kind="normal",
        duration=3,
    )
    db.add(shot)
    db.commit()
    return shot, scene


def _job(db, project_id: str, shot_id: str, job_type: str, *, status: str = "succeeded") -> Job:
    j = Job(
        id=ids.job_id(),
        project_id=project_id,
        shot_id=shot_id,
        job_type=job_type,
        status=status,
        created_at=_now(),
    )
    db.add(j)
    db.commit()
    return j


def _asset(
    db,
    tmp_path,
    project_id: str,
    *,
    job: Job | None = None,
    asset_type: str = "keyframe",
    name: str = "第1镜",
    version: int = 1,
    validity: str = "current",
    review_status: str | None = None,
    review_comment: str | None = None,
    review_refs: dict | None = None,
) -> Asset:
    path = tmp_path / f"{ids.asset_id()}.png"
    path.write_bytes(b"x")
    a = Asset(
        id=ids.asset_id(),
        project_id=project_id,
        asset_type=asset_type,
        name=name,
        version=version,
        validity=validity,
        file_path=str(path),
        source_job_id=job.id if job else None,
        review_status=review_status,
        review_comment=review_comment,
        review_refs=review_refs,
    )
    db.add(a)
    db.commit()
    return a


def _keyframe(db, tmp_path, project_id: str, shot: Shot, **kwargs) -> Asset:
    job = _job(db, project_id, shot.id, "generate_keyframe")
    # 每镜分镜图同名会违反 (project,type,name,version) 唯一约束；真实产物名也按镜头区分
    kwargs.setdefault("name", f"第{shot.seq}镜")
    return _asset(db, tmp_path, project_id, job=job, **kwargs)


def test_policy_off_ignores_review(db, tmp_path):
    p = _project(db, review_on=False)
    shot, _ = _shot(db, tmp_path, p.id)
    _keyframe(db, tmp_path, p.id, shot)  # 未审核

    result = evaluate_keyframe_gate(db, p.id, [shot.id])
    assert result.ready is True
    assert result.review_enabled is False
    assert result.blockers == []


def test_unreviewed_keyframe_no_longer_blocks(db, tmp_path):
    """2026-12：审核仅留痕，未审核的分镜图也可以直接生成视频。"""
    p = _project(db, review_on=True)
    shot, _ = _shot(db, tmp_path, p.id)
    _keyframe(db, tmp_path, p.id, shot)

    result = evaluate_keyframe_gate(db, p.id, [shot.id])
    assert result.ready is True
    assert result.blockers == []

    assert_keyframe_gate(db, p.id, [shot.id])  # 不抛异常


def test_rejected_keyframe_no_longer_blocks(db, tmp_path):
    p = _project(db, review_on=True)
    shot, _ = _shot(db, tmp_path, p.id)
    _keyframe(db, tmp_path, p.id, shot, review_status="rejected", review_comment="构图不对")

    result = evaluate_keyframe_gate(db, p.id, [shot.id])
    assert result.ready is True
    assert result.blockers == []


def test_approved_keyframe_with_live_refs_passes(db, tmp_path):
    p = _project(db, review_on=True)
    shot, _ = _shot(db, tmp_path, p.id)
    ref = _asset(
        db, tmp_path, p.id, asset_type="character", name="主角", review_status="approved"
    )
    _keyframe(
        db,
        tmp_path,
        p.id,
        shot,
        review_status="approved",
        review_refs={"asset_ids": [ref.id]},
    )

    result = evaluate_keyframe_gate(db, p.id, [shot.id])
    assert result.ready is True


def test_stale_review_no_longer_blocks(db, tmp_path):
    p = _project(db, review_on=True)
    shot, _ = _shot(db, tmp_path, p.id)
    old_ref = _asset(
        db, tmp_path, p.id, asset_type="character", name="主角", version=1, validity="superseded"
    )
    _asset(db, tmp_path, p.id, asset_type="character", name="主角", version=2)
    _keyframe(
        db,
        tmp_path,
        p.id,
        shot,
        review_status="approved",
        review_refs={"asset_ids": [old_ref.id]},
    )

    result = evaluate_keyframe_gate(db, p.id, [shot.id])
    assert result.ready is True
    assert result.blockers == []


def test_missing_keyframe_uses_missing_reason(db, tmp_path):
    p = _project(db, review_on=True)
    shot, _ = _shot(db, tmp_path, p.id)

    result = evaluate_keyframe_gate(db, p.id, [shot.id])
    assert result.blockers[0].reason == REASON_MISSING


def test_batch_clip_filter_skips_review_blocked(db, tmp_path):
    from app.api.v1.generate import _filter_review_blocked

    p = _project(db, review_on=True)
    s1, _ = _shot(db, tmp_path, p.id, seq=1)
    s2, _ = _shot(db, tmp_path, p.id, seq=2)
    _keyframe(db, tmp_path, p.id, s1, review_status="approved")
    _keyframe(db, tmp_path, p.id, s2)  # 未审核

    ok, skipped = _filter_review_blocked(db, p.id, [s1, s2])
    # 审核不再是门禁：两镜都放行
    assert [s.id for s in ok] == [s1.id, s2.id]
    assert skipped == []


def test_video_stage_counts_clip_even_if_keyframe_pending_review(db, tmp_path):
    from app.services.stage_readiness import STAGE_STORYBOARD_VIDEOS, check_stage_readiness

    p = _project(db, review_on=True)
    shot, _ = _shot(db, tmp_path, p.id)
    _keyframe(db, tmp_path, p.id, shot)
    clip_job = _job(db, p.id, shot.id, "generate_clip")
    _asset(db, tmp_path, p.id, job=clip_job, asset_type="clip", name="第1镜")

    readiness = check_stage_readiness(db, p.id, STAGE_STORYBOARD_VIDEOS)
    assert readiness.done == 1
    assert not any(b.reason == "shot_keyframe_pending_review" for b in readiness.blockers)


def test_video_stage_ignores_stale_review(db, tmp_path):
    from app.services.stage_readiness import STAGE_STORYBOARD_VIDEOS, check_stage_readiness

    p = _project(db, review_on=True)
    shot, _ = _shot(db, tmp_path, p.id)
    old_ref = _asset(
        db, tmp_path, p.id, asset_type="character", name="主角", version=1, validity="superseded"
    )
    _asset(db, tmp_path, p.id, asset_type="character", name="主角", version=2)
    _keyframe(
        db,
        tmp_path,
        p.id,
        shot,
        review_status="approved",
        review_refs={"asset_ids": [old_ref.id]},
    )
    clip_job = _job(db, p.id, shot.id, "generate_clip")
    _asset(db, tmp_path, p.id, job=clip_job, asset_type="clip", name="第1镜")

    readiness = check_stage_readiness(db, p.id, STAGE_STORYBOARD_VIDEOS)
    assert readiness.done == 1
    assert not any(b.reason == "shot_keyframe_review_stale" for b in readiness.blockers)
