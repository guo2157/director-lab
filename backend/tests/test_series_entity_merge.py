"""P3 实体表验收测试：精确合并、候选不自动合并、撤销、幂等 upsert、全书梗概。"""
import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import (
    Base,
    SeriesAsset,
    SeriesAssetVariant,
    SeriesEntityMergeCandidate,
    SeriesEpisode,
)
from app.services.series import entity_extraction_service as svc


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'entities.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    # 执行器模块在导入时绑定了 SessionLocal，测试库需同步替换
    try:
        import app.worker.series_novel_executor as exec_mod

        monkeypatch.setattr(exec_mod, "SessionLocal", factory)
    except Exception:  # noqa: BLE001
        pass

    client = TestClient(app)
    yield client, factory, tmp_path
    engine.dispose()


def _series(db, name="实体测试"):
    from app.models import Series, ids

    now = datetime(2026, 12, 1)
    row = Series(
        id=ids.series_id(),
        name=name,
        language="zh-CN",
        status="active",
        mainline_id="main",
        state_version=1,
        asset_library_version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    return row


def _episode(db, series, number, extraction=None, summary=""):
    from app.models import ids

    now = datetime(2026, 12, 1)
    ep = SeriesEpisode(
        id=ids.series_episode_id(),
        series_id=series.id,
        episode_number=number,
        title=f"第{number}章",
        chapter_title=f"第{number}章",
        chapter_text=f"第{number}章正文",
        chapter_hash=f"hash{number}",
        source_kind="import",
        content_kind="novel",
        generation_status="not_started",
        generation_round=0,
        is_stale=False,
        chapter_summary=summary,
        entity_extraction=extraction,
        script_status="draft",
        production_status="not_started",
        continuity_status="not_checked",
        narrative_status="not_submitted",
        knowledge_status="knowledge_not_started",
        mainline_id="main",
        created_at=now,
        updated_at=now,
    )
    db.add(ep)
    db.flush()
    return ep


def _extraction(characters=None, scenes=None, props=None, costumes=None, summary="摘要"):
    return {
        "characters": characters or [],
        "scenes": scenes or [],
        "props": props or [],
        "costumes": costumes or [],
        "summary": summary,
    }


def _char(name, aliases=None, appearance="", evidence=""):
    return {"name": name, "aliases": aliases or [], "appearance": appearance, "evidence": evidence}


class FakeExtractClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def chat_json(self, system, user, **kwargs):
        self.calls.append((system, user))
        return self.payload


# ---------------------------------------------------------------- 提取


def test_extract_chapter_entities_normalizes_and_single_chapter(env):
    client, factory, _ = env
    db = factory()
    try:
        s = _series(db)
        ep = _episode(db, s, 1)
        db.commit()
        fake = FakeExtractClient(
            {
                "characters": [
                    {"name": "林动（小动）", "aliases": ["动哥"], "appearance": "少年", "evidence": "林动走来"}
                ],
                "scenes": [{"name": "山门", "aliases": [], "appearance": "石阶", "evidence": "山门前"}],
                "props": [],
                "costumes": [{"character": "林动", "name": "受伤", "description": "左臂包扎", "evidence": "他捂着左臂"}],
                "summary": "日，外，山门，林动走上石阶。",
            }
        )
        out = svc.extract_chapter_entities(ep, client=fake)
        assert len(fake.calls) == 1
        assert "第1章正文" in fake.calls[0][1]
        assert out["characters"][0]["name"] == "林动"
        assert set(out["characters"][0]["aliases"]) == {"小动", "动哥"}
        assert out["costumes"][0]["name"] == "受伤"
        assert out["summary"].startswith("日，外")
    finally:
        db.close()


# ---------------------------------------------------------------- 精确合并与幂等


def test_exact_merge_alias_and_idempotent_upsert(env):
    client, factory, _ = env
    db = factory()
    try:
        s = _series(db)
        _episode(
            db, s, 1,
            _extraction(characters=[_char("林动", ["小动"], "黑衣少年")]),
        )
        _episode(
            db, s, 2,
            _extraction(
                characters=[_char("小动", [], "黑衣少年，眉目清秀")],
                costumes=[{"character": "林动", "name": "受伤", "description": "左臂包扎"}],
            ),
        )
        db.commit()

        first = svc.merge_series_entities(db, s)
        assert first["entities_created"] >= 1
        rows = (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == s.id, SeriesAsset.asset_id.is_(None))
            .all()
        )
        active = [r for r in rows if r.entity_status != "merged"]
        absorbed = [r for r in rows if r.entity_status == "merged"]
        assert len(active) == 1
        survivor = active[0]
        assert survivor.canonical_name == "林动"
        assert survivor.asset_id is None
        assert survivor.entity_status == "draft"
        assert "小动" in (survivor.aliases or [])
        assert survivor.source_chapters == [1, 2]
        assert len(absorbed) == 1
        assert absorbed[0].merged_into_id == survivor.id
        assert absorbed[0].asset_id is None

        # 造型变体挂到角色
        variants = (
            db.query(SeriesAssetVariant)
            .filter(SeriesAssetVariant.series_asset_id == survivor.id)
            .all()
        )
        assert [v.name for v in variants] == ["受伤"]

        # 幂等：再跑一次不产生重复实体/重复记录
        second = svc.merge_series_entities(db, s)
        assert second["entities_created"] == 0
        rows2 = (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == s.id, SeriesAsset.asset_id.is_(None))
            .all()
        )
        assert len(rows2) == len(rows)
        active2 = [r for r in rows2 if r.entity_status != "merged"]
        assert len(active2) == 1
        assert active2[0].id == survivor.id
        assert len(
            db.query(SeriesAssetVariant)
            .filter(SeriesAssetVariant.series_asset_id == survivor.id)
            .all()
        ) == 1
    finally:
        db.close()


def test_pending_candidate_not_auto_merged_and_undo(env):
    client, factory, _ = env
    db = factory()
    try:
        s = _series(db)
        _episode(db, s, 1, _extraction(characters=[_char("李明", [], "青年，短发")]))
        _episode(db, s, 2, _extraction(characters=[_char("小明", [], "少年，圆脸")]))
        db.commit()

        calls = []

        def fake_judge(series, a, b, reason, client=None):
            calls.append((a.canonical_name, b.canonical_name, reason))
            return "same", "同一人的不同称呼"

        result = svc.merge_series_entities(db, s, judge=fake_judge)
        assert result["pending_merges"] == 1
        assert len(calls) == 1
        assert set(calls[0][:2]) == {"李明", "小明"}

        active = (
            db.query(SeriesAsset)
            .filter(
                SeriesAsset.series_id == s.id,
                SeriesAsset.entity_status != "merged",
            )
            .all()
        )
        # 不自动合并：两个实体仍是独立记录
        assert len(active) == 2
        assert {r.canonical_name for r in active} == {"李明", "小明"}
        cand = (
            db.query(SeriesEntityMergeCandidate)
            .filter(SeriesEntityMergeCandidate.series_id == s.id)
            .one()
        )
        assert cand.kind == "candidate"
        assert cand.status == "pending"
        assert cand.verdict == "same"

        # 待确认合并组可查
        listing = svc.list_series_entities(db, s.id)
        assert len(listing["pending_merges"]) == 1
        assert listing["pending_merges"][0]["verdict"] == "same"
        # 默认实体表只显示 active 实体
        assert {i["canonical_name"] for i in listing["items"]} == {"李明", "小明"}

        # 用户确认合并
        by_name = {r.canonical_name: r.id for r in active}
        merged = svc.decide_merges(
            db, s, [{"pair": [by_name["李明"], by_name["小明"]], "decision": "merge"}]
        )
        assert len(merged["items"]) == 1
        remaining = db.query(SeriesAsset).filter(
            SeriesAsset.series_id == s.id, SeriesAsset.entity_status == "merged"
        ).one()
        assert remaining.merged_into_id is not None

        # 撤销合并：恢复为两个实体，均可再查
        merge_id = cand.id
        undone = svc.undo_merge(db, s, merge_id)
        assert undone["undone"] == merge_id
        after = (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == s.id)
            .order_by(SeriesAsset.canonical_name.asc())
            .all()
        )
        # 撤销后被合并方恢复（若远行被删则只剩恢复后的两条）
        current = [r for r in after if r.entity_status != "merged"]
        assert {r.canonical_name for r in current} == {"李明", "小明"}
        assert len(current) == 2
    finally:
        db.close()


def test_candidate_different_not_pending(env):
    client, factory, _ = env
    db = factory()
    try:
        s = _series(db)
        _episode(db, s, 1, _extraction(characters=[_char("李明", [])]))
        _episode(db, s, 2, _extraction(characters=[_char("李名", [])]))
        db.commit()
        svc.merge_series_entities(db, s, judge=lambda *a, **k: ("different", "不同人"))
        assert (
            db.query(SeriesEntityMergeCandidate)
            .filter(SeriesEntityMergeCandidate.series_id == s.id)
            .count()
        ) == 0
        assert (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == s.id, SeriesAsset.entity_status != "merged")
            .count()
        ) == 2
    finally:
        db.close()


def test_undo_exact_merge_restores_absorbed_entity(env):
    client, factory, _ = env
    db = factory()
    try:
        s = _series(db)
        _episode(db, s, 1, _extraction(characters=[_char("林动", ["小动"])]))
        _episode(db, s, 2, _extraction(characters=[_char("小动")]))
        db.commit()
        svc.merge_series_entities(db, s)
        cand = (
            db.query(SeriesEntityMergeCandidate)
            .filter(
                SeriesEntityMergeCandidate.series_id == s.id,
                SeriesEntityMergeCandidate.kind == "exact",
            )
            .one()
        )
        svc.undo_merge(db, s, cand.id)
        rows = (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == s.id)
            .order_by(SeriesAsset.canonical_name.asc())
            .all()
        )
        assert len(rows) == 1  # 被吸收行是新建的，撤销即删除；主实体保留
        assert rows[0].entity_status == "draft"
        assert "小动" not in (rows[0].aliases or [])
    finally:
        db.close()


# ---------------------------------------------------------------- 确认与全书梗概


def test_confirm_entities_and_book_summary(env):
    client, factory, _ = env
    db = factory()
    try:
        s = _series(db)
        _episode(
            db, s, 1, _extraction(characters=[_char("林动")], summary="日，外，山村，林动离家。"),
            summary="日，外，山村，林动离家。",
        )
        _episode(
            db, s, 2, _extraction(characters=[_char("林动")], summary="夜，内，客栈，林动遇袭。"),
            summary="夜，内，客栈，林动遇袭。",
        )
        db.commit()
        svc.merge_series_entities(db, s)

        class FakeChat:
            def __init__(self):
                self.calls = []

            def chat(self, system, user, json_mode=False):
                self.calls.append(user)
                return "少年离家远行，夜宿客栈遭遇袭击，最终踏上修行之路。"

        fake = FakeChat()
        out = svc.confirm_series_entities(db, s, client=fake)
        assert out["confirmed"] >= 1
        assert out["book_summary"].startswith("少年离家")
        assert s.book_summary == out["book_summary"]
        assert len(fake.calls) >= 1
        assert "林动离家" in fake.calls[0]
        statuses = {
            r.entity_status
            for r in db.query(SeriesAsset).filter(SeriesAsset.series_id == s.id).all()
        }
        assert statuses == {"confirmed"}
    finally:
        db.close()


# ---------------------------------------------------------------- 接口


def test_entities_api_flow(env, monkeypatch):
    client, factory, _ = env
    r = client.post("/api/series", json={"name": "接口实体"})
    assert r.status_code == 201, r.text
    series_id = r.json()["id"]
    r = client.post(
        f"/api/series/{series_id}/chapters/import",
        json={
            "chapters": [
                {"title": "第一章", "text": "第一章\n林动走出山村。"},
                {"title": "第二章", "text": "第二章\n林动与苏婉相遇。"},
            ]
        },
    )
    assert r.status_code == 201, r.text
    episodes = r.json()["episodes"]

    fixed = {
        episodes[0]["id"]: _extraction(
            characters=[_char("林动", ["小动"], "黑衣少年")],
            summary="日，外，山村，林动离家。",
        ),
        episodes[1]["id"]: _extraction(
            characters=[_char("林动", [], "黑衣少年"), _char("苏婉", [], "白衣女子")],
            summary="日，外，山道，林动与苏婉相遇。",
        ),
    }

    def fake_extract(episode, *, client=None):
        return fixed[episode.id]

    monkeypatch.setattr(svc, "extract_chapter_entities", fake_extract)

    r = client.post(f"/api/series/{series_id}/entities/extract", json={})
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    assert r.json()["episode_count"] == 2

    from app.worker.series_novel_executor import execute_series_extract_entities_job

    res = execute_series_extract_entities_job(job_id)
    assert res["ok"] is True

    r = client.get(f"/api/series/{series_id}/entities")
    assert r.status_code == 200, r.text
    data = r.json()
    names = {i["canonical_name"] for i in data["items"]}
    assert names == {"林动", "苏婉"}
    assert data["total"] == 2
    # 提取完成后自动确认实体表，无需用户手动确认
    assert all(i["entity_status"] == "confirmed" for i in data["items"])
    assert data["pending_merges"] == []

    r = client.post(f"/api/series/{series_id}/entities/confirm")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["confirmed"] == 0
    assert body["book_summary"]

    r = client.patch(
        f"/api/series/{series_id}/settings/targets",
        json={"target_episode_seconds": 150, "target_shots_min": 18, "target_shots_max": 36},
    )
    assert r.status_code == 200, r.text
    assert r.json()["target_episode_seconds"] == 150
    assert r.json()["target_shots_max"] == 36

    # 最少镜头 > 最多镜头 → 400
    r = client.patch(
        f"/api/series/{series_id}/settings/targets",
        json={"target_shots_min": 40, "target_shots_max": 20},
    )
    assert r.status_code == 400


def test_extract_is_idempotent_and_reextracts_changed_chapter(env, monkeypatch):
    client, factory, _ = env
    r = client.post("/api/series", json={"name": "幂等提取"})
    series_id = r.json()["id"]
    r = client.post(
        f"/api/series/{series_id}/chapters/import",
        json={"chapters": [{"title": "第一章", "text": "第一章\n林动走出山村。"}]},
    )
    assert r.status_code == 201, r.text
    ep = r.json()["episodes"][0]

    calls = {"n": 0}

    def fake_extract(episode, *, client=None):
        calls["n"] += 1
        return _extraction(characters=[_char("林动")], summary="日，外，山村，林动离家。")

    monkeypatch.setattr(svc, "extract_chapter_entities", fake_extract)

    r = client.post(f"/api/series/{series_id}/entities/extract", json={})
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    assert job_id
    from app.worker.series_novel_executor import execute_series_extract_entities_job

    assert execute_series_extract_entities_job(job_id)["ok"] is True

    # 已成功提取 → 再次点击不建任务、不重复调用 LLM
    r = client.post(f"/api/series/{series_id}/entities/extract", json={})
    body = r.json()
    assert body["job_id"] is None
    assert body["status"] == "skipped"
    assert body["skipped"] == 1
    assert calls["n"] == 1

    # 章节原文修改后旧快照失效，需要重新提取
    r = client.patch(
        f"/api/episodes/{ep['id']}/chapter",
        json={"text": "第一章\n林动离开山村前往县城。"},
    )
    assert r.status_code == 200, r.text
    r = client.post(f"/api/series/{series_id}/entities/extract", json={})
    body = r.json()
    assert body["job_id"]
    assert body["episode_count"] == 1
    assert body["skipped"] == 0


def test_merge_decisions_http_and_undo(env, monkeypatch):
    client, factory, _ = env
    r = client.post("/api/series", json={"name": "合并接口"})
    series_id = r.json()["id"]
    r = client.post(
        f"/api/series/{series_id}/chapters/import",
        json={
            "chapters": [
                {"title": "第一章", "text": "第一章\n李明来了。"},
                {"title": "第二章", "text": "第二章\n小明来了。"},
            ]
        },
    )
    episodes = r.json()["episodes"]
    fixed = {
        episodes[0]["id"]: _extraction(characters=[_char("李明")]),
        episodes[1]["id"]: _extraction(characters=[_char("小明")]),
    }
    monkeypatch.setattr(svc, "extract_chapter_entities", lambda ep, *, client=None: fixed[ep.id])
    monkeypatch.setattr(svc, "judge_entity_pair", lambda *a, **k: ("unsure", "待人工"))
    r = client.post(f"/api/series/{series_id}/entities/extract", json={})
    job_id = r.json()["job_id"]
    from app.worker.series_novel_executor import execute_series_extract_entities_job

    assert execute_series_extract_entities_job(job_id)["ok"] is True

    # 提取完成后自动裁决合并候选（unsure 自动驳回）并确认整表
    r = client.get(f"/api/series/{series_id}/entities")
    assert r.json()["pending_merges"] == []
    items = r.json()["items"]
    assert len(items) == 2
    assert all(i["entity_status"] == "confirmed" for i in items)
    a, b = sorted(i["id"] for i in items)
    r = client.post(
        f"/api/series/{series_id}/entities/merge-decisions",
        json=[{"pair": [a, b], "decision": "merge"}],
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["items"]) == 1
    merge_id = r.json()["results"][0]["merge_id"]
    r = client.post(f"/api/series/{series_id}/entities/merges/{merge_id}/undo")
    assert r.status_code == 200, r.text
    assert len(r.json()["items"]) == 2
