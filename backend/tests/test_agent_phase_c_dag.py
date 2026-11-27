"""C1 验收测试：生产 DAG 阶段判定。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.models import (
    Asset,
    Character,
    Composition,
    Export,
    Job,
    ParseVersion,
    Project,
    Prop,
    Scene,
    SceneEpisode,
    ScriptVersion,
    Shot,
    ids,
)
from app.services import production_dag as dag


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _png(tmp_path, name: str = "a") -> str:
    f = tmp_path / f"{name}_{ids.asset_id()}.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    return str(f)


def _project(db, *, with_script: bool = False, with_parse: bool = False, confirmed: bool = False) -> Project:
    p = Project(
        id=ids.project_id(),
        name="DAG 测试项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(p)
    db.flush()
    if with_script:
        sv = ScriptVersion(
            id=ids.script_version_id(),
            project_id=p.id,
            version=1,
            content_snapshot="剧本",
            content_hash="h1",
            created_at=_now(),
        )
        db.add(sv)
        db.flush()
        p.current_script_version_id = sv.id
    if with_parse:
        pv = ParseVersion(
            id=ids.parse_version_id(),
            project_id=p.id,
            script_version_id=p.current_script_version_id,
            version=1,
            status="current" if confirmed else "candidate",
            created_at=_now(),
        )
        db.add(pv)
        db.flush()
        if confirmed:
            p.current_parse_version_id = pv.id
    db.commit()
    return p


def _entity_with_asset(db, project_id, tmp_path, *, kind="character", name="角色", with_file=True):
    if kind == "character":
        ent = Character(id=ids.character_id(), project_id=project_id, name=name)
        db.add(ent)
        db.flush()
        a = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="character",
            name=f"{name}-定妆图",
            version=1,
            validity="current",
            file_path=_png(tmp_path, "char") if with_file else str(tmp_path / "missing.png"),
        )
        db.add(a)
        db.flush()
        ent.portrait_asset_id = a.id
    elif kind == "scene":
        ent = Scene(id=ids.scene_id(), project_id=project_id, title=name, episode=1, seq=1)
        db.add(ent)
        db.flush()
        a = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="scene",
            name=f"{name}-基准图",
            version=1,
            validity="current",
            file_path=_png(tmp_path, "scene") if with_file else str(tmp_path / "missing.png"),
        )
        db.add(a)
        db.flush()
        ent.baseline_asset_id = a.id
    else:
        ent = Prop(id=ids.prop_id(), project_id=project_id, name=name, anchor_required=True)
        db.add(ent)
        db.flush()
        a = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="prop",
            name=f"{name}-锚定图",
            version=1,
            validity="current",
            file_path=_png(tmp_path, "prop") if with_file else str(tmp_path / "missing.png"),
        )
        db.add(a)
        db.flush()
        ent.anchor_asset_id = a.id
    db.commit()
    return ent, a


def _scene_with_shots(db, project_id, count: int, *, episode: int = 1, shot_kind: str = "visual", seq: int = 1):
    sc = Scene(id=ids.scene_id(), project_id=project_id, title=f"场景{episode}", episode=episode, seq=seq)
    db.add(sc)
    db.flush()
    db.add(SceneEpisode(scene_id=sc.id, episode=episode, seq_in_episode=1))
    shots = []
    for i in range(count):
        s = Shot(
            id=ids.shot_id(),
            scene_id=sc.id,
            episode=episode,
            seq=i + 1,
            shot_kind=shot_kind,
            duration=5,
        )
        db.add(s)
        shots.append(s)
    db.commit()
    return sc, shots


def _attach_scene_baseline(db, project_id, scene, tmp_path):
    a = Asset(
        id=ids.asset_id(),
        project_id=project_id,
        asset_type="scene",
        name=f"{scene.title}-基准图",
        version=1,
        validity="current",
        file_path=_png(tmp_path, "scene"),
    )
    db.add(a)
    db.flush()
    scene.baseline_asset_id = a.id
    db.commit()
    return a


def _shot_asset(db, project_id, shot_id, asset_type, tmp_path, *, job_status="succeeded"):
    job = Job(
        id=ids.job_id(),
        project_id=project_id,
        shot_id=shot_id,
        job_type="generate_keyframe" if asset_type == "keyframe" else "generate_clip",
        status=job_status,
        params={},
        created_at=_now(),
    )
    db.add(job)
    db.flush()
    a = Asset(
        id=ids.asset_id(),
        project_id=project_id,
        asset_type=asset_type,
        name=f"{shot_id}-{asset_type}",
        version=1,
        file_path=_png(tmp_path, asset_type),
        validity="current",
        source_job_id=job.id,
    )
    db.add(a)
    db.commit()
    return a, job


# ---------------- 阶段判定 ----------------


def test_empty_project_first_unsatisfied_is_script(db):
    p = _project(db)
    state = dag.first_unsatisfied_stage(db, p.id)
    assert state is not None
    assert state.stage == dag.STAGE_SCRIPT
    assert state.missing_units and state.missing_units[0].kind == "script"


def test_script_review_rejected_blocks(db):
    p = _project(db, with_script=True)
    p.settings = {"script_review": {"status": "rejected", "reviewed_version": 1}}
    db.commit()

    state = dag.stage_state(db, p.id, dag.STAGE_SCRIPT_REVIEW)
    assert state.satisfied_for_downstream is False
    assert state.blocked_reason and "审核" in state.blocked_reason
    # 前沿阶段就是 script_review
    assert dag.first_unsatisfied_stage(db, p.id).stage == dag.STAGE_SCRIPT_REVIEW


def test_script_review_pending_passes(db):
    """未记录审核状态时不阻断（与 pipeline_state 原口径一致）。"""
    p = _project(db, with_script=True)
    assert dag.stage_state(db, p.id, dag.STAGE_SCRIPT_REVIEW).satisfied_for_downstream is True


def test_parsed_not_confirmed(db):
    p = _project(db, with_script=True, with_parse=True, confirmed=False)
    parse_state = dag.stage_state(db, p.id, dag.STAGE_PARSE)
    assert parse_state.satisfied_for_downstream is True

    confirm_state = dag.stage_state(db, p.id, dag.STAGE_PARSE_CONFIRM)
    assert confirm_state.satisfied_for_downstream is False
    assert confirm_state.missing_units[0].kind == "parse_version"
    assert confirm_state.missing_units[0].target_id  # 候选版本 id 带出

    assert dag.first_unsatisfied_stage(db, p.id).stage == dag.STAGE_PARSE_CONFIRM


def test_parse_confirm_satisfied(db):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    assert dag.stage_state(db, p.id, dag.STAGE_PARSE_CONFIRM).satisfied_for_downstream is True


def test_assets_partial_missing_units(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _entity_with_asset(db, p.id, tmp_path, kind="character", name="角色A")
    _entity_with_asset(db, p.id, tmp_path, kind="character", name="角色B")
    missing_ents = [
        _entity_with_asset(db, p.id, tmp_path, kind="character", name=f"角色{i}")[0]
        for i in range(3)
    ]
    # 3 个缺资产的角色：清掉指针
    for ent in missing_ents:
        ent.portrait_asset_id = None
    db.commit()

    state = dag.stage_state(db, p.id, dag.STAGE_ASSETS)
    assert state.satisfied_for_downstream is False
    assert state.total == 5 and state.done == 2
    assert len(state.missing_units) == 3
    assert {u.target_id for u in state.missing_units} == {e.id for e in missing_ents}
    assert all(u.kind == "character" for u in state.missing_units)


def test_assets_ready(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _entity_with_asset(db, p.id, tmp_path, kind="character", name="角色A")
    _entity_with_asset(db, p.id, tmp_path, kind="scene", name="场景A")
    _entity_with_asset(db, p.id, tmp_path, kind="prop", name="道具A")
    state = dag.stage_state(db, p.id, dag.STAGE_ASSETS)
    assert state.satisfied_for_downstream is True
    assert state.missing_units == []


def test_inflight_job_not_in_missing(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    ent, _asset = _entity_with_asset(db, p.id, tmp_path, kind="character", name="角色A")
    ent.portrait_asset_id = None
    db.add(
        Job(
            id=ids.job_id(),
            project_id=p.id,
            job_type="generate_keyframe",
            status="queued",
            params={"__character_id__": ent.id},
            created_at=_now(),
        )
    )
    db.commit()

    state = dag.stage_state(db, p.id, dag.STAGE_ASSETS)
    assert [u.target_id for u in state.inflight_units] == [ent.id]
    assert state.missing_units == []


def test_keyframes_downstream_vs_target(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _sc, shots = _scene_with_shots(db, p.id, 10)
    _shot_asset(db, p.id, shots[0].id, "keyframe", tmp_path)

    state = dag.stage_state(db, p.id, dag.STAGE_KEYFRAMES)
    assert state.satisfied_for_downstream is True   # _STAGE_MIN_DONE = 1
    assert state.complete_as_target is False        # 10 镜只做了 1 镜
    assert state.total == 10 and state.done == 1
    assert len(state.missing_units) == 9


def test_keyframes_no_shots_not_satisfied(db):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    state = dag.stage_state(db, p.id, dag.STAGE_KEYFRAMES)
    assert state.satisfied_for_downstream is False
    assert state.complete_as_target is False


def test_clip_units_ordered_by_episode_and_seq(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _sc1, _shots1 = _scene_with_shots(db, p.id, 2, episode=1, seq=1)
    _sc2, _shots2 = _scene_with_shots(db, p.id, 2, episode=2, seq=2)

    state = dag.stage_state(db, p.id, dag.STAGE_CLIPS)
    assert state.satisfied_for_downstream is False
    assert len(state.missing_units) == 4
    keys = [u.order_key for u in state.missing_units]
    assert keys == sorted(keys)
    assert keys[0] == (1, 1) and keys[-1] == (2, 2)
    assert [u.episode for u in state.missing_units] == [1, 1, 2, 2]


def test_clips_ready_when_all_generated(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _sc, shots = _scene_with_shots(db, p.id, 2)
    for s in shots:
        _shot_asset(db, p.id, s.id, "clip", tmp_path)
    state = dag.stage_state(db, p.id, dag.STAGE_CLIPS)
    assert state.satisfied_for_downstream is True
    assert state.complete_as_target is True


def test_audio_stage_counts_dialogue_shots(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _sc, _visual = _scene_with_shots(db, p.id, 1, episode=1, shot_kind="visual", seq=1)
    _sc2, dialogue = _scene_with_shots(db, p.id, 1, episode=1, shot_kind="dialogue", seq=2)

    state = dag.stage_state(db, p.id, dag.STAGE_AUDIO)
    # 只有对白镜头需要单独音频
    assert state.total == 1
    assert state.satisfied_for_downstream is False
    assert [u.target_id for u in state.missing_units] == [dialogue[0].id]


def test_audio_ready_with_h3_va_source(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _sc, dialogue = _scene_with_shots(db, p.id, 1, episode=1, shot_kind="dialogue")
    shot = dialogue[0]
    shot.audio_source = "h3_va"
    db.commit()
    _shot_asset(db, p.id, shot.id, "clip", tmp_path)

    state = dag.stage_state(db, p.id, dag.STAGE_AUDIO)
    assert state.satisfied_for_downstream is True
    assert state.total == 1 and state.done == 1


def test_compose_needs_current_composition(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _sc, shots = _scene_with_shots(db, p.id, 1)
    _shot_asset(db, p.id, shots[0].id, "clip", tmp_path)

    state = dag.stage_state(db, p.id, dag.STAGE_COMPOSE)
    assert state.satisfied_for_downstream is False
    assert any(u.kind == "composition" for u in state.missing_units)

    db.add(
        Composition(
            id=ids.composition_id(),
            project_id=p.id,
            status="succeeded",
            stale=False,
            file_path=_png(tmp_path, "comp"),
            created_at=_now(),
        )
    )
    db.commit()
    assert dag.stage_state(db, p.id, dag.STAGE_COMPOSE).satisfied_for_downstream is True


def test_export_needs_export_record(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    comp = Composition(
        id=ids.composition_id(),
        project_id=p.id,
        status="succeeded",
        stale=False,
        file_path=_png(tmp_path, "comp"),
        created_at=_now(),
    )
    db.add(comp)
    db.commit()

    state = dag.stage_state(db, p.id, dag.STAGE_EXPORT)
    assert state.satisfied_for_downstream is False
    assert state.missing_units[0].kind == "export"

    db.add(
        Export(
            id=ids.export_id(),
            project_id=p.id,
            composition_id=comp.id,
            format="mp4",
            delivery_profile="standard",
            file_name="out.mp4",
            status="done",
            created_at=_now(),
        )
    )
    db.commit()
    assert dag.stage_state(db, p.id, dag.STAGE_EXPORT).satisfied_for_downstream is True


def test_all_stages_satisfied_returns_none(db, tmp_path):
    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _entity_with_asset(db, p.id, tmp_path, kind="character", name="角色A")
    _sc, shots = _scene_with_shots(db, p.id, 1)
    # 场景也需要基准图才算资产齐全
    _attach_scene_baseline(db, p.id, _sc, tmp_path)
    _shot_asset(db, p.id, shots[0].id, "keyframe", tmp_path)
    _shot_asset(db, p.id, shots[0].id, "clip", tmp_path)
    comp = Composition(
        id=ids.composition_id(),
        project_id=p.id,
        status="succeeded",
        stale=False,
        file_path=_png(tmp_path, "comp"),
        created_at=_now(),
    )
    db.add(comp)
    db.flush()
    db.add(
        Export(
            id=ids.export_id(),
            project_id=p.id,
            composition_id=comp.id,
            format="mp4",
            delivery_profile="standard",
            file_name="out.mp4",
            status="done",
            created_at=_now(),
        )
    )
    db.commit()
    assert dag.first_unsatisfied_stage(db, p.id) is None


def test_stage_defs_are_consistent():
    stages = [d.stage for d in dag.STAGE_DEFS]
    assert stages == dag.STAGE_ORDER
    # depends_on 必须只指向更早的阶段
    seen: set[str] = set()
    for d in dag.STAGE_DEFS:
        for dep in d.depends_on:
            assert dep in seen, f"{d.stage} 依赖了未定义的更早阶段 {dep}"
        seen.add(d.stage)


def test_review_gate_disabled(db):
    p = _project(db)
    for stage in dag.STAGE_ORDER:
        assert dag.review_gate_enabled(db, p.id, stage) is False


def test_dag_functions_are_read_only(db, tmp_path):
    """判定函数只读：调用后 session 无脏对象、无新增、无删除。"""
    from sqlalchemy import event

    p = _project(db, with_script=True, with_parse=True, confirmed=True)
    _entity_with_asset(db, p.id, tmp_path, kind="character", name="角色A")
    _sc, shots = _scene_with_shots(db, p.id, 2)
    _shot_asset(db, p.id, shots[0].id, "keyframe", tmp_path)
    db.commit()

    changes: list[str] = []

    def _before_flush(session, flush_context, instances):
        if session.new:
            changes.append(f"new:{len(session.new)}")
        if session.dirty:
            changes.append(f"dirty:{len(session.dirty)}")
        if session.deleted:
            changes.append(f"deleted:{len(session.deleted)}")

    event.listen(db, "before_flush", _before_flush)
    try:
        dag.stage_states(db, p.id)
        dag.first_unsatisfied_stage(db, p.id)
        dag.stage_state(db, p.id, dag.STAGE_AUDIO)
        db.flush()
    finally:
        event.remove(db, "before_flush", _before_flush)
    assert changes == []


def test_unknown_stage_raises(db):
    p = _project(db)
    with pytest.raises(ValueError):
        dag.stage_state(db, p.id, "not_a_stage")


def test_missing_project_returns_blocked_state(db):
    state = dag.stage_state(db, "prj_not_exist", dag.STAGE_SCRIPT)
    assert state.satisfied_for_downstream is False
    assert state.blocked_reason == "项目不存在"
