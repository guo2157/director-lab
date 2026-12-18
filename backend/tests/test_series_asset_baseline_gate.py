"""基线资产门与增量实体首图自动入库测试。"""
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import (
    Asset,
    Base,
    Character,
    EpisodeAssetRef,
    Series,
    SeriesAsset,
    SeriesEntityBinding,
    SeriesEntityMergeCandidate,
    SeriesEpisode,
    SeriesLibraryAsset,
)
from app.services.series import (
    continue_service,
    entity_asset_service,
    library_service,
)
from app.services.series import entity_extraction_service as merge_svc


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'gate.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    yield factory, tmp_path
    engine.dispose()


def _series(db, name="基线门测试"):
    from app.models import ids

    now = datetime(2026, 12, 1)
    row = Series(
        id=ids.series_id(), name=name, language="zh-CN", status="active",
        mainline_id="main", state_version=1, asset_library_version=1,
        created_at=now, updated_at=now,
    )
    db.add(row)
    db.flush()
    return row


def _episode(db, series, number=1, extraction=None):
    from app.models import ids

    now = datetime(2026, 12, 1)
    ep = SeriesEpisode(
        id=ids.series_episode_id(), series_id=series.id, episode_number=number,
        title=f"第{number}章", chapter_title=f"第{number}章", chapter_text="正文",
        chapter_hash=f"hash{number}", source_kind="import", content_kind="novel",
        generation_status="confirmed", generation_round=1, is_stale=False,
        entity_extraction=extraction, script_status="draft",
        production_status="not_started", continuity_status="not_checked",
        narrative_status="not_submitted", knowledge_status="knowledge_not_started",
        mainline_id="main", created_at=now, updated_at=now,
    )
    db.add(ep)
    db.flush()
    return ep


def _identity(db, series, name, *, status="confirmed", approved=None, incremental=False, **kw):
    from app.models import ids

    now = datetime(2026, 12, 1)
    row = SeriesAsset(
        id=ids.series_asset_id(), series_id=series.id, asset_id=kw.pop("asset_id", None),
        created_at=now,
        asset_type=kw.pop("asset_type", "character"), canonical_name=name, aliases=[],
        appearance="少年", lifecycle_status="active", entity_status=status,
        approved_asset_version=approved, is_incremental=incremental,
        source_chapters=[1], updated_at=now, **kw,
    )
    db.add(row)
    db.flush()
    return row


def _asset(db, project_id, name, version, path, *, entity_id=None):
    from app.models import ids

    row = Asset(
        id=ids.asset_id(), project_id=project_id, asset_type="character", name=name,
        version=version, file_path=str(path), validity="current",
        entity_id=entity_id, updated_at=datetime(2026, 12, 1),
    )
    db.add(row)
    db.flush()
    return row


# ---------------------------------------------------------------- gate


def test_baseline_gate_auto_passes_and_never_relocks(env):
    factory, _ = env
    db = factory()
    try:
        series = _series(db)
        base = _identity(db, series, "林动", approved=1, canonical_asset_id="asset_1",
                         canonical_asset_version=1)
        db.commit()

        state = entity_asset_service.asset_readiness(db, series.id)
        assert state["gate_passed"] is True
        assert state["ready"] is True
        assert state["baseline_total"] == 1
        assert state["baseline_approved"] == 1
        assert state["incremental_total"] == 0
        db.expire_all()
        assert db.get(Series, series.id).assets_gate_passed_at is not None

        # 通过后新增未入库增量实体 + pending 合并候选，不参与门控、不回锁
        inc = _identity(db, series, "新角色", approved=None, incremental=True,
                        canonical_asset_id="asset_2", canonical_asset_version=1)
        db.add(SeriesEntityMergeCandidate(
            series_id=series.id, entity_a_id=base.id, entity_b_id=inc.id,
            kind="candidate", status="pending", created_at=datetime(2026, 12, 1),
        ))
        db.commit()

        state = entity_asset_service.asset_readiness(db, series.id)
        assert state["gate_passed"] is True
        assert state["ready"] is True
        assert state["entities_confirmed"] is True
        assert state["baseline_pending_approval"] == 0
        assert state["incremental_total"] == 1
        assert state["incremental_pending"] == 1
    finally:
        db.close()


def test_baseline_gate_blocks_until_baseline_ready(env):
    factory, _ = env
    db = factory()
    try:
        series = _series(db)
        _identity(db, series, "林动", approved=None)
        db.commit()
        state = entity_asset_service.asset_readiness(db, series.id)
        assert state["gate_passed"] is False
        assert state["ready"] is False
        assert state["baseline_approved"] == 0
        assert state["baseline_pending_approval"] == 0
        assert state["baseline_unrendered"] == 1
        db.expire_all()
        assert db.get(Series, series.id).assets_gate_passed_at is None

        # 审核已通过但存在更新的待审核候选版本：仍不通过
        row = db.query(SeriesAsset).filter(SeriesAsset.series_id == series.id).one()
        row.approved_asset_version = 1
        row.canonical_asset_id = "asset_new"
        row.canonical_asset_version = 2
        db.commit()
        state = entity_asset_service.asset_readiness(db, series.id)
        assert state["gate_passed"] is False
        assert state["baseline_pending_approval"] == 1
        db.expire_all()
        assert db.get(Series, series.id).assets_gate_passed_at is None
    finally:
        db.close()


def test_gate_pass_then_bind_creates_incremental_confirmed(env):
    factory, _ = env
    db = factory()
    try:
        from app.models import ids

        series = _series(db)
        ep = _episode(db, series)
        _identity(db, series, "林动", approved=1)
        project = continue_service.ensure_project(db, series, ep)
        db.add(Character(id=ids.character_id(), project_id=project.id, name="新角色"))
        db.commit()

        res = library_service.bind_series_entities(db, project.id)
        assert res["created_entities"] == 1
        db.expire_all()
        assert db.get(Series, series.id).assets_gate_passed_at is not None
        row = (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == series.id,
                    SeriesAsset.canonical_name == "新角色")
            .one()
        )
        assert row.entity_status == "confirmed"
        assert row.is_incremental is True
    finally:
        db.close()


def test_gate_pass_then_merge_matches_approved_baseline(env):
    factory, tmp_path = env
    db = factory()
    try:
        series = _series(db)
        ep = _episode(db, series)
        project = continue_service.ensure_project(db, series, ep)
        img = tmp_path / "lin.png"
        img.write_bytes(b"LIN")
        asset = _asset(db, project.id, "林动", 1, img)
        baseline = _identity(
            db, series, "林动", approved=1, asset_id=asset.id,
            canonical_asset_id=asset.id, canonical_asset_version=1,
        )
        # 触发 gate 自动通过
        assert entity_asset_service.asset_readiness(db, series.id)["gate_passed"] is True
        ep.entity_extraction = {
            "characters": [
                {"name": "林动", "aliases": [], "appearance": "黑衣", "evidence": "林动"},
                {"name": "新角色", "aliases": [], "appearance": "白衣", "evidence": "新角色"},
            ],
            "scenes": [], "props": [], "costumes": [], "summary": "摘要",
        }
        db.commit()

        res = merge_svc.merge_series_entities(
            db, series, judge=lambda *a, **k: ("different", ""), commit=True
        )
        assert res["entities_created"] == 1
        active = (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == series.id,
                    SeriesAsset.entity_status != "merged")
            .all()
        )
        lin = [r for r in active if r.canonical_name == "林动"]
        assert len(lin) == 1 and lin[0].id == baseline.id
        assert lin[0].approved_asset_version == 1
        new = [r for r in active if r.canonical_name == "新角色"]
        assert len(new) == 1
        assert new[0].entity_status == "confirmed"
        assert new[0].is_incremental is True
    finally:
        db.close()


# ---------------------------------------------------------------- 增量自动入库


def test_incremental_first_candidate_auto_approves_without_refs(env):
    factory, tmp_path = env
    db = factory()
    try:
        from app.models import ids

        series = _series(db)
        ep = _episode(db, series)
        project = continue_service.ensure_project(db, series, ep)
        char = Character(id=ids.character_id(), project_id=project.id, name="新角色")
        db.add(char)
        identity = _identity(db, series, "新角色", approved=None, incremental=True)
        db.add(SeriesEntityBinding(
            id=ids.new_id("seb"), series_id=series.id, episode_id=ep.id,
            project_id=project.id, entity_type="character", entity_id=char.id,
            entity_name="新角色", series_asset_id=identity.id,
            skip_generation=False, created_at=datetime(2026, 12, 1),
        ))
        # 基线通过（仅这个增量实体存在时不自动通过，这里直接标记已通过）
        series.assets_gate_passed_at = datetime(2026, 12, 1)
        first = tmp_path / "first.png"
        first.write_bytes(b"FIRST")
        second = tmp_path / "second.png"
        second.write_bytes(b"SECOND")
        a1 = _asset(db, project.id, "新角色", 1, first, entity_id=char.id)
        a2 = _asset(db, project.id, "新角色", 2, second, entity_id=char.id)
        db.commit()
        sid, iid, pid = series.id, identity.id, project.id
        a1_id, a2_id = a1.id, a2.id

        res = entity_asset_service.register_project_asset_candidates(
            db, pid, [{"asset_id": a1_id}]
        )
        db.commit()
        cand = res["candidates"][0]
        assert cand["auto_approved"] is True and cand["library_item_id"]
        identity = db.get(SeriesAsset, iid)
        assert identity.approved_asset_version == 1
        assert identity.asset_id == a1_id
        assert identity.entity_status == "confirmed"
        item = db.get(SeriesLibraryAsset, cand["library_item_id"])
        assert Path(item.file_path).read_bytes() == b"FIRST"
        assert db.query(EpisodeAssetRef).count() == 0

        # 第二张候选不自动审核，仍走人工审核
        res2 = entity_asset_service.register_project_asset_candidates(
            db, pid, [{"asset_id": a2_id}]
        )
        db.commit()
        cand2 = res2["candidates"][0]
        assert "auto_approved" not in cand2
        db.expire_all()
        identity = db.get(SeriesAsset, iid)
        assert identity.canonical_asset_id == a2_id
        assert identity.canonical_asset_version == 2
        assert identity.approved_asset_version == 1
        item = db.get(SeriesLibraryAsset, cand["library_item_id"])
        assert Path(item.file_path).read_bytes() == b"FIRST"

        # 增量实体手工审核：入库公共素材，但不写任何已有集引用
        out = entity_asset_service.approve_asset(
            db, db.get(Series, sid), target_id=iid, version=2
        )
        assert out["approved_version"] == 2
        assert out["affected_episodes"] == []
        db.expire_all()
        identity = db.get(SeriesAsset, iid)
        assert identity.approved_asset_version == 2
        assert identity.asset_id == a2_id
        assert Path(db.get(SeriesLibraryAsset, cand["library_item_id"]).file_path).read_bytes() == b"SECOND"
        assert db.query(EpisodeAssetRef).count() == 0
    finally:
        db.close()
