"""P5 过期传播测试：只有改章节原文或实体标准名/外形才让相关集过期。"""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, Series, SeriesAsset, SeriesEpisode


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'stale.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    client = TestClient(app)
    yield client, factory
    engine.dispose()


def _setup(factory):
    from app.models import ids

    db = factory()
    now = datetime(2026, 12, 1)
    s = Series(
        id=ids.series_id(), name="过期测试", language="zh-CN", status="active",
        mainline_id="main", state_version=1, asset_library_version=1,
        target_episode_seconds=120, target_shots_min=1, target_shots_max=30,
        created_at=now, updated_at=now,
    )
    db.add(s)
    db.flush()
    eps = []
    for i in (1, 2, 3):
        ep = SeriesEpisode(
            id=ids.series_episode_id(), series_id=s.id, episode_number=i,
            title=f"第{i}章", chapter_title=f"第{i}章",
            chapter_text=f"第{i}章正文，林动出场，苏婉同行。",
            chapter_hash=f"h{i}", source_kind="import", content_kind="novel",
            generation_status="passed", generation_round=1, is_stale=False,
            script_status="draft", production_status="not_started",
            continuity_status="not_checked", narrative_status="not_submitted",
            knowledge_status="knowledge_not_started", mainline_id="main",
            created_at=now, updated_at=now,
        )
        db.add(ep)
        eps.append(ep)
    entity = SeriesAsset(
        id=ids.series_asset_id(), series_id=s.id, asset_id=None, created_at=now,
        asset_type="character", canonical_name="林动", aliases=["小动"],
        appearance="黑衣少年", lifecycle_status="active", entity_status="confirmed",
        source_chapters=[1, 2], updated_at=now,
    )
    db.add(entity)
    db.commit()
    ids_out = [e.id for e in eps]
    sid, eid = s.id, entity.id
    db.close()
    return sid, ids_out, eid


def test_chapter_edit_marks_downstream_unanalyzed_only(env):
    _, factory = env
    sid, ep_ids, eid = _setup(factory)
    db = factory()
    try:
        ep1, ep2, ep3 = [db.get(SeriesEpisode, i) for i in ep_ids]
        ep2.narrative_status = "confirmed"  # 已分析的后续集只提示、不改数据
        ep2.generation_status = "confirmed"
        db.commit()
    finally:
        db.close()

    client, _ = env
    r = client.patch(
        f"/api/episodes/{ep_ids[0]}/chapter",
        json={"text": "第一章修改后的原文，林动离家。"},
    )
    assert r.status_code == 200, r.text
    affected = r.json()["stale_affected"]
    assert ep_ids[0] in affected
    assert ep_ids[2] in affected
    # 已分析的后续集不被标过期、业务数据保持不变
    assert ep_ids[1] not in affected

    db = factory()
    try:
        ep1, ep2, ep3 = [db.get(SeriesEpisode, i) for i in ep_ids]
        assert ep1.is_stale is True and ep1.stale_reason
        assert ep3.is_stale is True
        assert ep2.is_stale is False
        assert ep2.generation_status == "confirmed"
    finally:
        db.close()


def test_entity_edit_only_name_or_appearance_triggers_stale(env):
    _, factory = env
    sid, ep_ids, eid = _setup(factory)
    db = factory()
    try:
        ep1, ep2, ep3 = [db.get(SeriesEpisode, i) for i in ep_ids]
        ep2.narrative_status = "confirmed"  # 第 2 集已分析
        ep2.generation_status = "confirmed"
        db.commit()
        ep2_round = ep2.generation_round
        ep2_script_version = ep2.script_current_version_id
    finally:
        db.close()

    client, _ = env
    # 只改 aliases：不应触发过期
    r = client.patch(
        f"/api/series/{sid}/entities/{eid}",
        json={"aliases": ["小动", "动哥"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["stale_affected"] == []
    db = factory()
    try:
        assert db.get(SeriesEpisode, ep_ids[0]).is_stale is False
    finally:
        db.close()

    # 改外形描述：引用该实体的第 1、2 集标过期；已分析的第 2 集只设提示不改数据
    r = client.patch(
        f"/api/series/{sid}/entities/{eid}",
        json={"appearance": "黑衣少年，眉目清秀，左臂有旧伤"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body["stale_affected"]) == {ep_ids[0], ep_ids[1]}
    assert body["stale_analyzed"] == [ep_ids[1]]
    assert ep_ids[2] not in body["stale_affected"]
    db = factory()
    try:
        ep1, ep2, ep3 = [db.get(SeriesEpisode, i) for i in ep_ids]
        assert ep1.is_stale and ep2.is_stale
        assert ep3.is_stale is False
        # 已分析集只提示，业务数据未改
        assert ep2.generation_status == "confirmed"
        assert ep2.generation_round == ep2_round
        assert ep2.script_current_version_id == ep2_script_version
        entity = db.get(SeriesAsset, eid)
        assert entity.appearance == "黑衣少年，眉目清秀，左臂有旧伤"
    finally:
        db.close()

    # 改标准名同样触发
    r = client.patch(
        f"/api/series/{sid}/entities/{eid}",
        json={"canonical_name": "林动（改）"},
    )
    assert r.status_code == 200
    assert set(r.json()["stale_affected"]) == {ep_ids[0], ep_ids[1]}


def test_editing_episode_script_does_not_propagate_stale(env):
    _, factory = env
    sid, ep_ids, eid = _setup(factory)
    client, _ = env
    # 先清掉之前的 stale
    db = factory()
    try:
        for i in ep_ids:
            ep = db.get(SeriesEpisode, i)
            ep.is_stale = False
        db.commit()
        # 让第 1 集有可检查内容（实体表有 林动）
    finally:
        db.close()
    valid_script = (
        "第1集\n场次1 夜·山门\n造型：林动=常服\n"
        "林动：你来了。\n"
    )
    r = client.put(f"/api/episodes/{ep_ids[0]}/script-draft", json={"content": valid_script})
    assert r.status_code == 200, r.text
    db = factory()
    try:
        ep1, ep2, ep3 = [db.get(SeriesEpisode, i) for i in ep_ids]
        assert ep2.is_stale is False
        assert ep3.is_stale is False
    finally:
        db.close()
