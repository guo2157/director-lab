"""P5 公共库审核测试：同名不覆盖转候选版本、审核后才入库、快照引用、别名引入、绑定。"""
import json
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import (
    Asset,
    Base,
    Character,
    EpisodeAssetRef,
    Project,
    Series,
    SeriesAsset,
    SeriesEntityBinding,
    SeriesEpisode,
    SeriesLibraryAsset,
    Workflow,
)
from app.services.series import (
    continue_service,
    entity_asset_service,
    library_service,
)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'approval.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    client = TestClient(app)
    yield client, factory, tmp_path
    engine.dispose()


def _make_series(db, *, name="审核测试"):
    from app.models import ids

    now = datetime(2026, 12, 1)
    s = Series(
        id=ids.series_id(), name=name, language="zh-CN", status="active",
        mainline_id="main", state_version=1, asset_library_version=1,
        created_at=now, updated_at=now,
    )
    db.add(s)
    db.flush()
    return s


def _episode(db, series, number, *, text="林动出场。"):
    from app.models import ids

    now = datetime(2026, 12, 1)
    ep = SeriesEpisode(
        id=ids.series_episode_id(), series_id=series.id, episode_number=number,
        title=f"第{number}章", chapter_title=f"第{number}章", chapter_text=text,
        chapter_hash=f"hash{number}", source_kind="import", content_kind="novel",
        generation_status="confirmed", generation_round=1, is_stale=False,
        script_status="draft", production_status="not_started",
        continuity_status="not_checked", narrative_status="not_submitted",
        knowledge_status="knowledge_not_started", mainline_id="main",
        created_at=now, updated_at=now,
    )
    db.add(ep)
    db.flush()
    return ep


def _png(tmp_path: Path, name: str, content: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


def _library_item(db, series, asset_type, name, source_file: Path):
    from app.models import ids

    item_id = ids.series_library_asset_id()
    fp, tp = library_service._write_library_file(series.id, item_id, source_file)
    row = SeriesLibraryAsset(
        id=item_id,
        series_id=series.id,
        asset_type=asset_type,
        name=name,
        normalized_name=library_service.normalize_name(name),
        file_path=fp,
        thumb_path=tp,
        created_at=datetime(2026, 12, 1),
    )
    db.add(row)
    db.flush()
    return row


def test_approved_only_no_overwrite_candidate_and_approve(env):
    client, factory, tmp_path = env
    db = factory()
    try:
        from app.models import ids

        series = _make_series(db)
        ep1 = _episode(db, series, 1, text="林动走进房间。")
        ep2 = _episode(db, series, 2, text="林动与苏婉对话。")
        project = continue_service.ensure_project(db, series, ep1)
        old_file = _png(tmp_path, "old.png", b"OLD-IMAGE")
        new_file = _png(tmp_path, "new.png", b"NEW-IMAGE")
        now = datetime(2026, 12, 1)
        old_asset = Asset(
            id=ids.asset_id(), project_id=project.id, asset_type="character",
            name="林动", version=1, file_path=str(old_file), validity="current",
            updated_at=now,
        )
        new_asset = Asset(
            id=ids.asset_id(), project_id=project.id, asset_type="character",
            name="林动", version=2, file_path=str(new_file), validity="current",
            updated_at=now,
        )
        db.add_all([old_asset, new_asset])
        db.flush()
        item = _library_item(db, series, "character", "林动", old_file)
        item.source_asset_id = old_asset.id
        identity = SeriesAsset(
            id=ids.series_asset_id(), series_id=series.id, asset_id=None,
            created_at=now, asset_type="character", canonical_name="林动",
            aliases=["小动"], appearance="黑衣少年", lifecycle_status="active",
            entity_status="confirmed", source_chapters=[1, 2],
            canonical_asset_id=new_asset.id, canonical_asset_version=2,
            approved_asset_version=1, updated_at=now,
        )
        db.add(identity)
        db.flush()
        # 本集项目实体指针指向新产物（模拟新流程单集出图）
        char = Character(
            id=ids.character_id(), project_id=project.id, name="林动",
            portrait_asset_id=new_asset.id,
        )
        db.add(char)
        db.commit()
        identity_id, project_id, series_id = identity.id, project.id, series.id
        item_id, ep1_id, ep2_id = item.id, ep1.id, ep2.id
        new_asset_id = new_asset.id

        # 同名不覆盖：只登记为候选版本，不覆盖公共库副本
        res = library_service.sync_project_assets(db, project_id, approved_only=True)
        assert res["updated"] == 0
        assert res["skipped"] >= 1
        item = db.get(SeriesLibraryAsset, item_id)
        assert Path(str(item.file_path)).read_bytes() == b"OLD-IMAGE"
        assert item.source_asset_id == old_asset.id
        identity = db.get(SeriesAsset, identity_id)
        assert identity.approved_asset_version == 1

        # 审核通过：写 approved_asset_version、更新公共库、给引用集写 EpisodeAssetRef
        r = client.post(
            f"/api/series/{series_id}/asset-library/{identity_id}/approve",
            json={"version": 2},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["approved_version"] == 2
        affected = {row["episode_id"] for row in body["affected_episodes"]}
        assert ep1_id in affected and ep2_id in affected
        db.expire_all()
        identity = db.get(SeriesAsset, identity_id)
        assert identity.approved_asset_version == 2
        assert identity.asset_id == new_asset_id
        assert identity.canonical_asset_id == new_asset_id
        item = db.get(SeriesLibraryAsset, item_id)
        assert Path(str(item.file_path)).read_bytes() == b"NEW-IMAGE"
        assert item.source_asset_id == new_asset_id
        # 公共库同名条目仍只有一条
        assert (
            db.query(SeriesLibraryAsset)
            .filter(
                SeriesLibraryAsset.series_id == series_id,
                SeriesLibraryAsset.asset_type == "character",
                SeriesLibraryAsset.normalized_name == library_service.normalize_name("林动"),
            )
            .count()
        ) == 1
        refs = db.query(EpisodeAssetRef).all()
        assert refs, "审核通过后应给引用集写 EpisodeAssetRef 快照引用"
        local_asset = db.get(Asset, refs[0].asset_id)
        assert local_asset is not None
        assert local_asset.input_snapshot["series_snapshot_version"] == 2
        char = db.query(Character).filter(Character.project_id == project_id, Character.name == "林动").first()
        assert char is not None and char.portrait_asset_id is not None

        # 有新版本提示：把引用快照版本调低后应提示 has_new_version
        local_asset.input_snapshot = {**local_asset.input_snapshot, "series_snapshot_version": 1}
        db.commit()
        status = entity_asset_service.episode_snapshot_status(db, series, identity)
        assert any(s["has_new_version"] for s in status)

        # 批量同步：同步后不再提示有新版本
        sync_res = entity_asset_service.sync_series_refs(db, series, episode_ids=[ep1_id])
        assert sync_res["updated"] or sync_res["skipped"]
        status2 = entity_asset_service.episode_snapshot_status(db, series, identity)
        assert all(not s["has_new_version"] for s in status2)
    finally:
        db.close()


def test_bind_and_alias_import(env):
    client, factory, tmp_path = env
    db = factory()
    try:
        from app.models import Prop, ids

        series = _make_series(db, name="别名引入")
        ep = _episode(db, series, 1, text="林动与婉儿在镇上。")
        project = continue_service.ensure_project(db, series, ep)
        now = datetime(2026, 12, 1)
        img = _png(tmp_path, "lin.png", b"PNG")
        item_lin = _library_item(db, series, "character", "林动", img)
        item_su = _library_item(db, series, "character", "苏婉", img)
        # 系列实体表：林动（别名小动）已审核；苏婉（别名婉儿）未审核
        sa_lin = SeriesAsset(
            id=ids.series_asset_id(), series_id=series.id, asset_id=None, created_at=now,
            asset_type="character", canonical_name="林动", aliases=["小动"],
            appearance="少年", lifecycle_status="active", entity_status="confirmed",
            source_chapters=[1], approved_asset_version=1, updated_at=now,
        )
        sa_su = SeriesAsset(
            id=ids.series_asset_id(), series_id=series.id, asset_id=None, created_at=now,
            asset_type="character", canonical_name="苏婉", aliases=["婉儿"],
            appearance="少女", lifecycle_status="active", entity_status="confirmed",
            source_chapters=[1], updated_at=now,
        )
        db.add_all([sa_lin, sa_su])
        # 本集项目实体用别名/括号别名命名，指针为空
        c_lin = Character(id=ids.character_id(), project_id=project.id, name="林动（小动）", appearance="少年")
        c_su = Character(id=ids.character_id(), project_id=project.id, name="婉儿", appearance="少女")
        p_new = Prop(id=ids.prop_id(), project_id=project.id, name="新道具", appearance="木牌")
        db.add_all([c_lin, c_su, p_new])
        db.commit()
        lin_id, su_id = sa_lin.id, sa_su.id
        c_lin_id, c_su_id, p_new_id = c_lin.id, c_su.id, p_new.id
        item_lin_id, item_su_id = item_lin.id, item_su.id

        bind = library_service.bind_series_entities(db, project.id)
        assert bind["matched"] == 2
        assert bind["created_entities"] == 1  # 新道具 进实体表待确认
        by_name = {b["entity_name"]: b for b in bind["bound"]}
        assert by_name["林动（小动）"]["series_asset_id"] == lin_id
        assert by_name["林动（小动）"]["skip_generation"] is True
        assert by_name["婉儿"]["series_asset_id"] == su_id
        assert by_name["婉儿"]["skip_generation"] is False
        draft = (
            db.query(SeriesAsset)
            .filter(SeriesAsset.series_id == series.id, SeriesAsset.canonical_name == "新道具")
            .one()
        )
        assert draft.entity_status == "draft" and draft.asset_id is None
        assert draft.asset_type == "prop"
        bindings = db.query(SeriesEntityBinding).filter(
            SeriesEntityBinding.project_id == project.id
        ).all()
        assert len(bindings) == 3

        # 别名引入：项目实体 林动（小动）← 公共素材 林动；婉儿 ← 公共素材 苏婉
        res = library_service.import_matches_for_project(db, project.id)
        assert res["imported"] == 2, res
        imported_items = {i["library_item_id"] for i in res["items"]}
        assert imported_items == {item_lin_id, item_su_id}
        c_lin_db = db.get(Character, c_lin_id)
        c_su_db = db.get(Character, c_su_id)
        assert c_lin_db.portrait_asset_id is not None
        assert c_su_db.portrait_asset_id is not None
        local = db.get(Asset, c_lin_db.portrait_asset_id)
        assert local.input_snapshot["source_series_library_asset_id"] == item_lin_id
    finally:
        db.close()


def test_entity_render_prefers_plain_text2image_workflow(env):
    """带参考槽位的默认/内置工作流不能用于实体出图，应选 0 槽位纯文生图。"""
    _, factory, _ = env
    db = factory()
    try:
        from app.models import ids

        ref_wf = Workflow(
            id=ids.workflow_id(), name="ref-wf", workflow_type="image",
            capabilities={"reference_slots": [{"param": "ref_scene"}]},
            definition={}, version=1, is_default=True, is_builtin=True,
        )
        plain_wf = Workflow(
            id=ids.workflow_id(), name="plain-wf", workflow_type="image",
            capabilities={"reference_slots": []},
            definition={}, version=1, is_default=False, is_builtin=True,
        )
        db.add_all([ref_wf, plain_wf])
        db.commit()
        assert entity_asset_service._match_image_workflow(db).id == plain_wf.id
    finally:
        db.close()


def test_render_only_registers_candidate_and_renders_once(env, monkeypatch):
    client, factory, tmp_path = env
    db = factory()
    try:
        from app.models import ids

        series = _make_series(db, name="出图一次")
        _episode(db, series, 1, text="林动出场。")
        now = datetime(2026, 12, 1)
        identity = SeriesAsset(
            id=ids.series_asset_id(), series_id=series.id, asset_id=None, created_at=now,
            asset_type="character", canonical_name="林动", aliases=[], appearance="黑衣少年",
            lifecycle_status="active", entity_status="confirmed", source_chapters=[1],
            updated_at=now,
        )
        db.add(identity)
        db.commit()
        sid, identity_id = series.id, identity.id
    finally:
        db.close()

    # 建一个可用图片工作流（需要 $~ 参数标记与 $output.* 输出标记）
    wf_def = {
        "1": {
            "class_type": "EmptyLatentImage",
            "_meta": {"title": "$~width, $~height"},
            "inputs": {"width": 512, "height": 512, "batch_size": 1},
        },
        "2": {
            "class_type": "SaveImage",
            "_meta": {"title": "$output.cover"},
            "inputs": {"images": ["1", 0]},
        },
    }
    r = client.post(
        "/api/workflows",
        data={"name": "approval-img", "workflow_type": "image"},
        files={"file": ("wf.json", json.dumps(wf_def), "application/json")},
    )
    assert r.status_code == 201, r.text

    r = client.post(
        f"/api/series/{sid}/assets/render",
        json={"series_asset_ids": [identity_id]},
    )
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    from app.worker import series_novel_executor as executor_mod

    monkeypatch.setattr(
        executor_mod, "_wait_entity_render_job", lambda _cid: ("succeeded", None)
    )
    res = executor_mod.execute_series_render_entities_job(job_id)
    assert res["ok"] is True
    db = factory()
    try:
        from app.models import Job

        identity = db.get(SeriesAsset, identity_id)
        render_jobs = (
            db.query(Job)
            .filter(Job.job_type == "generate_keyframe")
            .all()
        )
        assert len(render_jobs) == 1
        render_job = render_jobs[0]
        sr = render_job.input_snapshot["series_render"]
        assert sr["series_asset_id"] == identity_id
        assert sr["variant_id"] is None
        # 模拟渲染成功：只登记候选版本，不写公共库
        from app.models import Asset, ids as id_mod

        project_id = render_job.project_id
        now2 = datetime(2026, 12, 1)
        cand_file = tmp_path / "candidate.png"
        cand_file.write_bytes(b"CANDIDATE")
        cand = Asset(
            id=id_mod.asset_id(), project_id=project_id, asset_type="character",
            name="林动", version=1, file_path=str(cand_file), validity="current",
            updated_at=now2,
        )
        db.add(cand)
        db.commit()
        entity_asset_service.record_render_candidate(
            db, render_job, [{"asset_id": cand.id, "asset_type": "character"}]
        )
        db.commit()
        identity = db.get(SeriesAsset, identity_id)
        assert identity.canonical_asset_id == cand.id  # 已生成候选并等待审核
        assert identity.approved_asset_version is None
        # 未审核前公共库为空（审核通过才入库）
        assert (
            db.query(SeriesLibraryAsset)
            .filter(SeriesLibraryAsset.series_id == sid)
            .count()
        ) == 0
        # 每个实体只出一次：再次请求被跳过
        again = entity_asset_service.enqueue_entity_render(db, db.get(Series, sid), series_asset_id=identity_id)
        assert again["status"] == "skipped"
        assert again["reason"] == "already_rendered"
    finally:
        db.close()
