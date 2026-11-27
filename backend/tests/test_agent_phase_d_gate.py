"""Phase D D3 验收：资产门禁的审核分支。"""
from __future__ import annotations

from datetime import datetime

from app.models import Asset, Character, Job, Project, ids
from app.services.assets_gate import (
    GATE_GENERATING,
    GATE_INCOMPLETE,
    GATE_PENDING_REVIEW,
    GATE_READY,
    evaluate_assets_gate,
)


def _now():
    return datetime.now()


def _project(db, *, review_on: bool) -> Project:
    p = Project(
        id=ids.project_id(),
        name="D3 门禁",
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


def _character(db, project_id: str, *, asset: Asset | None, name: str = "主角") -> Character:
    ch = Character(id=ids.character_id(), project_id=project_id, name=name)
    if asset is not None:
        ch.portrait_asset_id = asset.id
    db.add(ch)
    db.commit()
    return ch


def _asset(
    db,
    tmp_path,
    project_id: str,
    *,
    name: str = "主角",
    status: str | None = None,
    comment: str | None = None,
    version: int = 1,
    validity: str = "current",
    make_file: bool = True,
) -> Asset:
    path = tmp_path / f"{ids.asset_id()}.png"
    if make_file:
        path.write_bytes(b"x")
    a = Asset(
        id=ids.asset_id(),
        project_id=project_id,
        asset_type="character",
        name=name,
        version=version,
        validity=validity,
        file_path=str(path),
        review_status=status,
        review_comment=comment,
    )
    db.add(a)
    db.commit()
    return a


def _inflight(db, project_id: str, character_id: str) -> None:
    db.add(
        Job(
            id=ids.job_id(),
            project_id=project_id,
            job_type="generate_keyframe",
            status="running",
            params={"__character_id__": character_id},
            created_at=_now(),
        )
    )
    db.commit()


def _enable(db, project: Project) -> None:
    project.settings = {
        "review_policy": {"asset_review": True, "keyframe_review": True}
    }
    db.commit()


def test_policy_off_identical_to_phase_c(db, tmp_path):
    p = _project(db, review_on=False)
    _character(db, p.id, asset=_asset(db, tmp_path, p.id))

    result = evaluate_assets_gate(db, p.id)
    assert result.ready is True
    assert result.status == GATE_READY
    assert result.summary == {
        "character": {"total": 1, "done": 1},
        "scene": {"total": 0, "done": 0},
        "prop": {"total": 0, "done": 0},
    }

    _enable(db, p)
    result = evaluate_assets_gate(db, p.id)
    assert result.ready is False
    assert result.status == GATE_PENDING_REVIEW
    assert result.reason_code == "assets_pending_review"
    assert result.blockers[0].reason == "asset_pending_review"
    assert result.summary["character"] == {"total": 1, "done": 1, "reviewed": 0}


def test_approved_asset_passes_and_counts_reviewed(db, tmp_path):
    p = _project(db, review_on=True)
    a = _asset(db, tmp_path, p.id, status="approved")
    _character(db, p.id, asset=a)

    result = evaluate_assets_gate(db, p.id)
    assert result.ready is True
    assert result.summary["character"]["reviewed"] == 1


def test_rejected_asset_blocks_with_comment(db, tmp_path):
    p = _project(db, review_on=True)
    a = _asset(db, tmp_path, p.id, status="rejected", comment="眼睛不对")
    _character(db, p.id, asset=a)

    result = evaluate_assets_gate(db, p.id)
    assert result.ready is False
    assert result.status == GATE_PENDING_REVIEW
    blocker = result.blockers[0]
    assert blocker.reason == "asset_review_rejected"
    assert "眼睛不对" in blocker.detail
    assert blocker.to_dict()["suggestion"]


def test_revision_required_blocks(db, tmp_path):
    p = _project(db, review_on=True)
    a = _asset(db, tmp_path, p.id, status="revision_required")
    _character(db, p.id, asset=a)

    result = evaluate_assets_gate(db, p.id)
    assert result.blockers[0].reason == "asset_review_rejected"


def test_generating_has_priority_over_pending_review(db, tmp_path):
    p = _project(db, review_on=True)
    a = _asset(db, tmp_path, p.id)  # 未审核
    ch = _character(db, p.id, asset=a)
    _inflight(db, p.id, ch.id)

    result = evaluate_assets_gate(db, p.id)
    assert result.status == GATE_GENERATING
    assert result.blockers[0].reason == "asset_generating"


def test_missing_asset_still_incomplete_when_review_on(db, tmp_path):
    p = _project(db, review_on=True)
    pending = _asset(db, tmp_path, p.id, name="主角")
    _character(db, p.id, asset=pending, name="主角")
    _character(db, p.id, asset=None, name="配角")

    result = evaluate_assets_gate(db, p.id)
    assert result.status == GATE_INCOMPLETE
    assert result.reason_code == "assets_incomplete"
    reasons = {b.reason for b in result.blockers}
    assert reasons == {"asset_missing", "asset_pending_review"}


def test_superseded_asset_blocked_as_invalid(db, tmp_path):
    p = _project(db, review_on=True)
    a = _asset(db, tmp_path, p.id, validity="superseded")
    _character(db, p.id, asset=a)

    result = evaluate_assets_gate(db, p.id)
    assert result.status == GATE_INCOMPLETE
    assert result.blockers[0].reason == "asset_invalid"
