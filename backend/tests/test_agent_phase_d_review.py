"""Phase D D2 验收：资产审核服务与接口。"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.models import Asset, AssetReviewLog, Character, Project, WorkspaceEvent, ids
from app.services import asset_review


def _now():
    return datetime.now()


def _project(db, *, asset_review_on: bool = True) -> Project:
    p = Project(
        id=ids.project_id(),
        name="D2 审核项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        settings={"review_policy": {"asset_review": asset_review_on, "keyframe_review": asset_review_on}},
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(p)
    db.commit()
    return p


def _asset(
    db,
    tmp_path,
    project_id: str,
    *,
    asset_type: str = "character",
    name: str = "角色1",
    version: int = 1,
    validity: str = "current",
    review_status: str | None = None,
    review_round: int | None = None,
) -> Asset:
    media = tmp_path / f"{ids.asset_id()}.png"
    media.write_bytes(b"fake-png")
    asset = Asset(
        id=ids.asset_id(),
        project_id=project_id,
        asset_type=asset_type,
        name=name,
        version=version,
        validity=validity,
        file_path=str(media),
        review_status=review_status,
        review_round=review_round,
    )
    db.add(asset)
    db.commit()
    return asset


def _events(db) -> list[WorkspaceEvent]:
    return db.query(WorkspaceEvent).filter(WorkspaceEvent.event_type == "review.asset_updated").all()


def test_approve_current_asset(db, tmp_path):
    p = _project(db)
    a = _asset(db, tmp_path, p.id)

    asset_review.review_asset(db, project_id=p.id, asset_id=a.id, action="approve")
    db.commit()

    assert a.review_status == "approved"
    assert a.reviewer == "user"
    assert a.reviewed_at is not None
    assert a.review_round == 1
    events = _events(db)
    assert len(events) == 1
    assert events[0].payload["asset_id"] == a.id
    assert events[0].payload["review_status"] == "approved"


def test_cannot_review_superseded_version(db, tmp_path):
    p = _project(db)
    a = _asset(db, tmp_path, p.id, version=1, validity="superseded")

    with pytest.raises(HTTPException) as ei:
        asset_review.review_asset(db, project_id=p.id, asset_id=a.id, action="approve")
    assert ei.value.status_code == 409
    assert ei.value.detail["code"] == "review_target_not_current"


def test_expected_version_mismatch_rejected(db, tmp_path):
    p = _project(db)
    a = _asset(db, tmp_path, p.id, version=2)

    with pytest.raises(HTTPException) as ei:
        asset_review.review_asset(
            db, project_id=p.id, asset_id=a.id, action="approve", expected_version=1
        )
    assert ei.value.detail["code"] == "review_version_mismatch"
    assert ei.value.status_code == 409
    assert a.review_status is None


def test_new_version_starts_unreviewed(db, tmp_path):
    p = _project(db)
    v1 = _asset(db, tmp_path, p.id, version=1)
    asset_review.review_asset(db, project_id=p.id, asset_id=v1.id, action="approve")
    db.commit()

    v1.validity = "superseded"
    v2 = _asset(db, tmp_path, p.id, version=2)
    db.commit()

    assert v1.review_status == "approved"
    assert v2.review_status is None


def test_approve_candidate_adopts_then_approves(db, tmp_path):
    p = _project(db)
    current = _asset(db, tmp_path, p.id, version=1)
    db.add(
        Character(
            id=ids.character_id(),
            project_id=p.id,
            name="角色1",
            portrait_asset_id=current.id,
        )
    )
    db.commit()
    candidate = _asset(db, tmp_path, p.id, version=2, validity="candidate")

    asset_review.review_asset(db, project_id=p.id, asset_id=candidate.id, action="approve")
    db.commit()
    db.refresh(current)
    db.refresh(candidate)
    character = db.query(Character).filter(Character.project_id == p.id).one()

    assert candidate.validity == "current"
    assert candidate.review_status == "approved"
    assert current.validity == "superseded"
    assert current.review_status is None
    assert character.portrait_asset_id == candidate.id


def test_batch_all_or_nothing(db, tmp_path):
    p = _project(db)
    ok = _asset(db, tmp_path, p.id, name="角色1")
    bad = _asset(db, tmp_path, p.id, name="角色2", validity="superseded")

    with pytest.raises(HTTPException):
        asset_review.review_assets(
            db,
            project_id=p.id,
            items=[
                {"asset_id": ok.id, "action": "approve"},
                {"asset_id": bad.id, "action": "approve"},
            ],
        )
    db.rollback()
    db.refresh(ok)
    assert ok.review_status is None
    assert _events(db) == []


def test_idempotent_no_duplicate_event(db, tmp_path):
    p = _project(db)
    a = _asset(db, tmp_path, p.id)

    asset_review.review_asset(db, project_id=p.id, asset_id=a.id, action="approve")
    db.commit()
    first_at = a.reviewed_at

    asset_review.review_asset(db, project_id=p.id, asset_id=a.id, action="approve")
    db.commit()
    assert a.reviewed_at == first_at
    assert a.review_round == 1
    assert len(_events(db)) == 1


def test_keyframe_approve_records_refs(db, tmp_path):
    p = _project(db)
    kf = _asset(db, tmp_path, p.id, asset_type="keyframe", name="第1镜")

    asset_review.review_asset(db, project_id=p.id, asset_id=kf.id, action="approve")
    assert kf.review_refs == {"asset_ids": []}

    asset_review.review_asset(db, project_id=p.id, asset_id=kf.id, action="revise", comment="重画")
    assert kf.review_status == "revision_required"
    assert kf.review_refs is None
    assert kf.review_comment == "重画"


def test_queue_empty_when_policy_off(db, tmp_path):
    p = _project(db, asset_review_on=False)
    _asset(db, tmp_path, p.id)

    out = asset_review.list_review_queue(db, p.id, "assets")
    assert out["policy_off"] is True
    assert out["items"] == []


def test_queue_lists_unreviewed_current_assets(db, tmp_path):
    p = _project(db)
    pending = _asset(db, tmp_path, p.id, name="角色1")
    approved = _asset(db, tmp_path, p.id, name="角色2", review_status="approved")
    _asset(db, tmp_path, p.id, name="角色3", validity="superseded")

    out = asset_review.list_review_queue(db, p.id, "assets")
    ids_in_queue = [i["asset_id"] for i in out["items"]]
    assert pending.id in ids_in_queue
    assert approved.id not in ids_in_queue
    assert len(ids_in_queue) == 1


def test_review_writes_append_only_history(db, tmp_path):
    """每次审核动作追加一行历史，旧结论被覆盖后仍可回溯。"""
    p = _project(db)
    a = _asset(db, tmp_path, p.id)

    asset_review.review_asset(db, project_id=p.id, asset_id=a.id, action="approve")
    asset_review.review_asset(
        db, project_id=p.id, asset_id=a.id, action="reject", comment="构图不对"
    )
    db.commit()

    logs = (
        db.query(AssetReviewLog)
        .filter(AssetReviewLog.asset_id == a.id)
        .order_by(AssetReviewLog.created_at)
        .all()
    )
    assert [row.action for row in logs] == ["approve", "reject"]
    assert logs[0].review_status == "approved"
    assert logs[1].review_status == "rejected"
    assert logs[1].comment == "构图不对"


def test_in_place_overwrite_clears_review(tmp_path, monkeypatch):
    """replace 接口原地覆盖四种审核资产时，必须清空审核字段。"""
    from fastapi.testclient import TestClient

    from app.core.database import make_engine
    from app.main import app
    from app.models import Base

    engine = make_engine(f"sqlite:///{tmp_path / 'd2_api.db'}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    db = factory()
    try:
        p = _project(db)
        a = _asset(db, tmp_path, p.id, review_status="approved", review_round=1)
        a.reviewed_at = _now()
        a.reviewer = "user"
        db.commit()

        client = TestClient(app)
        r = client.post(
            f"/api/assets/{a.id}/replace",
            files={"file": ("new.png", b"new-bytes", "image/png")},
        )
        assert r.status_code == 200, r.text
        db.expire_all()
        fresh = db.get(Asset, a.id)
        assert fresh.review_status is None
        assert fresh.reviewed_at is None
        assert fresh.review_round is None
    finally:
        db.close()
