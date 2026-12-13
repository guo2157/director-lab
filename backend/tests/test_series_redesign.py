"""系列重构核心流程测试：门禁、next-action、孵化、事实抽取、确认回放与项目同步。"""
from __future__ import annotations

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import (
    Job,
    Project,
    ScriptVersion,
    SeriesRiskOverride,
    SeriesScriptVersion,
    ids,
)
from app.schemas.series import EpisodeCreate, SeriesCreate
from app.services.series import (
    bible_service,
    bible_v2,
    episode_service,
    episode_workflow_service,
    fact_extraction_service,
    incubation_service,
    revision_service,
    series_service,
    state_commit_service,
)

READY_BIBLE = {
    "schema": 2,
    "logline": {"value": "落魄调香师靠气味追查姐姐失踪真相", "origin": "user", "locked": True},
    "core_conflict": {"value": "真相与亲情的冲突", "origin": "user", "locked": True},
    "characters": [
        {
            "key": "c_01",
            "name": "林夏",
            "identity": "落魄调香师",
            "role": "protagonist",
            "origin": "user",
            "locked": True,
        }
    ],
}


@pytest.fixture()
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'redesign.db'}")
    from app.models import Base

    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    yield session
    session.close()
    engine.dispose()


def _new_series(db, *, ready: bool = True):
    series = series_service.create_series(db, SeriesCreate(name="调香师系列"))
    if ready:
        row = bible_service.get_or_create_draft(db, series.id)
        row.content = READY_BIBLE
        db.commit()
        _row, ok, missing = bible_service.confirm_draft(db, series.id)
        assert ok, missing
        db.commit()
        db.refresh(series)
    return series


def _confirmed_episode(db, series, number: int, *, event_key: str = "ev_1"):
    episode = episode_service.create_episode(
        db, series.id, EpisodeCreate(episode_number=number)
    )
    events = [
        {"event_key": event_key, "event_type": "plot_development", "title": f"事件{number}"}
    ]
    version = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=1,
        content=f"第 {number} 集正文",
        status="awaiting_review",
        facts_status="extracted",
        validation_result={"events": events},
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
        created_by="user",
    )
    db.add(version)
    db.flush()
    episode.script_status = "awaiting_review"
    episode.script_current_version_id = version.id
    state_commit_service.confirm_script(
        db,
        series=series,
        episode=episode,
        script_version=version,
        expected_state_version=series.state_version,
        proposal={"events": events},
        review_note=None,
    )
    db.refresh(series)
    db.refresh(episode)
    return episode, version


# ---------------- next-action 与门禁 ----------------


def test_next_action_incubate_then_create_first(db):
    series = _new_series(db, ready=False)
    assert episode_workflow_service.next_action(db, series)["action"] == "incubate"
    with pytest.raises(Exception) as exc:
        episode_workflow_service.assert_can_create_first(db, series)
    assert "SERIES_NOT_READY" in str(getattr(exc.value, "detail", exc.value))

    row = bible_service.get_or_create_draft(db, series.id)
    row.content = READY_BIBLE
    db.commit()
    bible_service.confirm_draft(db, series.id)
    db.commit()
    db.refresh(series)

    action = episode_workflow_service.next_action(db, series)
    assert action["action"] == "create_first"
    assert action["label"] == "创作第 1 集"


def test_create_first_rejects_existing_episode(db):
    series = _new_series(db)
    _confirmed_episode(db, series, 1)
    with pytest.raises(Exception) as exc:
        episode_workflow_service.assert_can_create_first(db, series)
    assert "FIRST_EPISODE_EXISTS" in str(getattr(exc.value, "detail", exc.value))


def test_continue_requires_first_episode(db):
    series = _new_series(db)
    with pytest.raises(Exception) as exc:
        episode_workflow_service.assert_can_continue(db, series)
    assert "FIRST_EPISODE_REQUIRED" in str(getattr(exc.value, "detail", exc.value))


def test_continue_blocks_unconfirmed_previous(db):
    series = _new_series(db)
    episode = episode_service.create_episode(
        db, series.id, EpisodeCreate(episode_number=1)
    )
    version = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=1,
        content="草稿正文",
        status="awaiting_review",
        facts_status="pending",
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(version)
    db.flush()
    episode.script_status = "awaiting_review"
    episode.script_current_version_id = version.id
    db.commit()
    with pytest.raises(Exception) as exc:
        episode_workflow_service.assert_can_continue(db, series)
    assert "PREVIOUS_EPISODE_NOT_CONFIRMED" in str(getattr(exc.value, "detail", exc.value))


def test_continue_rejects_target_number_mismatch(db):
    series = _new_series(db)
    _confirmed_episode(db, series, 1)
    with pytest.raises(Exception) as exc:
        episode_workflow_service.assert_can_continue(
            db, series, target_episode_number=5
        )
    assert "EPISODE_SEQUENCE_INVALID" in str(getattr(exc.value, "detail", exc.value))
    info = episode_workflow_service.assert_can_continue(
        db, series, target_episode_number=2
    )
    assert info["expected_number"] == 2


def test_continue_blocks_needs_review_and_running(db):
    series = _new_series(db)
    _confirmed_episode(db, series, 1)
    ep2, _ = _confirmed_episode(db, series, 2)
    ep2.script_status = "needs_review"
    ep2.review_reason = {"trigger_episode_number": 1}
    db.commit()
    with pytest.raises(Exception) as exc:
        episode_workflow_service.assert_can_continue(db, series)
    assert "IMPACT_REVIEW_REQUIRED" in str(getattr(exc.value, "detail", exc.value))

    ep2.script_status = "confirmed"
    db.commit()
    job = Job(
        id=ids.job_id(),
        project_id=None,
        job_type="series_agent",
        params={"series_id": series.id, "episode_id": ep2.id, "task_id": "tsk_x"},
        status="queued",
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(job)
    db.commit()
    with pytest.raises(Exception) as exc:
        episode_workflow_service.assert_can_continue(db, series)
    assert "EPISODE_ALREADY_RUNNING" in str(getattr(exc.value, "detail", exc.value))
    assert episode_workflow_service.next_action(db, series)["action"] == "wait"


def test_next_action_review_when_draft_ready(db):
    series = _new_series(db)
    episode = episode_service.create_episode(
        db, series.id, EpisodeCreate(episode_number=1)
    )
    version = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=1,
        content="草稿",
        status="awaiting_review",
        facts_status="extracted",
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(version)
    db.flush()
    episode.script_status = "awaiting_review"
    episode.script_current_version_id = version.id
    db.commit()
    action = episode_workflow_service.next_action(db, series)
    assert action["action"] == "review"
    assert action["label"] == "审核第 1 集"


# ---------------- Bible v2 / 孵化 ----------------


def test_bible_ready_and_locked_fields_not_overwritten():
    content = dict(READY_BIBLE)
    assert bible_v2.bible_ready(content) == (True, [])
    merged = bible_v2.merge_patch(
        content, {"logline": "AI 改写", "core_conflict": "AI 冲突", "world": "雾港"}
    )
    assert merged["logline"]["value"] == READY_BIBLE["logline"]["value"]
    assert merged["logline"]["origin"] == "user"
    assert merged["world"]["value"] == "雾港"
    assert merged["world"]["origin"] == "ai"


def test_bible_ready_requires_user_origin():
    content = bible_v2.empty_bible()
    content["logline"] = {"value": "AI 建议", "origin": "ai", "locked": False}
    ready, missing = bible_v2.bible_ready(content)
    assert ready is False
    assert "一句话梗概" in missing


class _IncubationLLM:
    def __init__(self, *args, **kwargs):
        pass

    def chat_json(self, system_prompt: str, user_prompt: str) -> dict:
        return {
            "reply": "先定主角",
            "mode": "refine",
            "directions": [],
            "bible_patch": {
                "logline": "AI 建议的梗概",
                "core_conflict": "AI 建议的冲突",
                "characters": [
                    {"name": "林夏", "identity": "调香师", "role": "protagonist"}
                ],
            },
            "ask": {"field": "core_conflict", "question": "核心冲突是什么？"},
        }


def test_incubation_turn_merges_patch_and_keeps_lock(db, monkeypatch):
    series = _new_series(db, ready=False)
    row = bible_service.get_or_create_draft(db, series.id)
    row.content = {
        **bible_v2.empty_bible(),
        "logline": {"value": "用户写的梗概", "origin": "user", "locked": True},
    }
    db.commit()

    monkeypatch.setattr(incubation_service, "LLMClient", _IncubationLLM)
    result = incubation_service.run_turn(db, series, "我想写一个调香师的故事")
    assert result["bible_draft"]["logline"]["value"] == "用户写的梗概"
    assert result["bible_draft"]["core_conflict"]["origin"] == "ai"
    assert result["ask"]["field"] == "core_conflict"
    assert len(incubation_service.list_messages(db, series.id)) == 2


def test_adopt_direction_marks_user_origin(db, monkeypatch):
    series = _new_series(db, ready=False)
    monkeypatch.setattr(incubation_service, "LLMClient", _IncubationLLM)
    incubation_service.run_turn(db, series, "写个调香师")
    row = bible_service.get_or_create_draft(db, series.id)
    row.content = {
        **bible_v2.empty_bible(),
        "characters": [],
    }
    db.commit()
    # 手动写入一张方向卡，模拟 AI 返回结果
    incubation_service.append_message(
        db,
        series.id,
        role="assistant",
        content="给你三个方向",
        payload={
            "directions": [
                {
                    "id": "dir_1",
                    "logline": "调香师追查姐姐失踪",
                    "core_conflict": "记忆与真相",
                    "protagonist": {"name": "林夏", "identity": "调香师"},
                }
            ]
        },
    )
    db.commit()
    result = incubation_service.adopt_direction(db, series, "dir_1")
    assert result["bible_draft"]["logline"]["origin"] == "user"
    assert result["bible_draft"]["logline"]["locked"] is True
    assert result["ready"] is True


# ---------------- 事实抽取 ----------------


class _FactLLM:
    def __init__(self, *args, **kwargs):
        pass

    def chat_json(self, system_prompt: str, user_prompt: str) -> dict:
        return {
            "events": [
                {
                    "event_key": "ev_found",
                    "event_type": "prop_acquired",
                    "title": "找到香水瓶",
                    "description": "林夏在仓库找到香水瓶",
                    "importance": 4,
                }
            ],
            "state_patch": {"props": {"香水瓶": {"holder": "林夏"}}},
            "plot_thread_updates": [{"title": "姐姐失踪", "action": "advance", "note": "线索"}],
            "unknown_characters": ["神秘人"],
        }


def test_fact_extraction_marks_extracted_and_proposed(db, monkeypatch):
    series = _new_series(db)
    episode = episode_service.create_episode(
        db, series.id, EpisodeCreate(episode_number=1)
    )
    version = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=1,
        content="林夏找到香水瓶。",
        status="awaiting_review",
        facts_status="pending",
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(version)
    db.commit()

    monkeypatch.setattr(fact_extraction_service, "LLMClient", _FactLLM)
    result = fact_extraction_service.extract_facts(
        db, series=series, episode=episode, script_version=version
    )
    assert result["events"][0]["fact_status"] == "proposed"
    assert version.facts_status == "extracted"
    assert result["unknown_characters"] == ["神秘人"]


# ---------------- 确认事务 ----------------


def test_confirm_creates_project_and_script_text(db):
    series = _new_series(db)
    episode, _version = _confirmed_episode(db, series, 1)
    assert episode.project_id
    project = db.get(Project, episode.project_id)
    assert project.creation_type == "script"
    assert project.aspect_ratio == "9:16"
    script = (
        db.query(ScriptVersion)
        .filter(ScriptVersion.project_id == project.id)
        .order_by(ScriptVersion.version.desc())
        .first()
    )
    assert script is not None
    assert script.content_snapshot == "第 1 集正文"


def test_confirm_rejects_empty_facts_unless_allowed(db):
    series = _new_series(db)
    episode = episode_service.create_episode(
        db, series.id, EpisodeCreate(episode_number=1)
    )
    version = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=1,
        content="空事实剧本",
        status="awaiting_review",
        facts_status="extracted",
        validation_result={"events": []},
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(version)
    db.flush()
    episode.script_status = "awaiting_review"
    episode.script_current_version_id = version.id
    db.commit()

    with pytest.raises(Exception) as exc:
        state_commit_service.confirm_script(
            db,
            series=series,
            episode=episode,
            script_version=version,
            expected_state_version=series.state_version,
            proposal={"events": []},
            review_note=None,
        )
    assert "EMPTY_FACTS_CONFIRM_REQUIRED" in str(getattr(exc.value, "detail", exc.value))

    result = state_commit_service.confirm_script(
        db,
        series=series,
        episode=episode,
        script_version=version,
        expected_state_version=series.state_version,
        proposal={"events": []},
        review_note=None,
        allow_empty_facts=True,
    )
    assert result["committed_event_count"] == 0


def test_confirm_risk_override_is_recorded(db, monkeypatch):
    series = _new_series(db)
    episode = episode_service.create_episode(
        db, series.id, EpisodeCreate(episode_number=1)
    )
    events = [{"event_key": "ev_1", "event_type": "other", "title": "事件"}]
    version = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=1,
        content="正文",
        status="awaiting_review",
        facts_status="extracted",
        validation_result={"events": events},
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(version)
    db.flush()
    episode.script_status = "awaiting_review"
    episode.script_current_version_id = version.id
    db.commit()

    def _fake_check(db_, *, series, episode, proposal):
        return {
            "status": "conflict",
            "issues": [
                {
                    "severity": "error",
                    "type": "prop_state_conflict",
                    "message": "道具持有人冲突",
                    "asset_id": None,
                    "source_event_ids": [],
                    "suggestion": None,
                }
            ],
        }

    monkeypatch.setattr(state_commit_service, "check_script_version", _fake_check)
    with pytest.raises(Exception) as exc:
        state_commit_service.confirm_script(
            db,
            series=series,
            episode=episode,
            script_version=version,
            expected_state_version=series.state_version,
            proposal={"events": events},
            review_note=None,
        )
    assert "RISK_OVERRIDE_REQUIRED" in str(getattr(exc.value, "detail", exc.value))

    state_commit_service.confirm_script(
        db,
        series=series,
        episode=episode,
        script_version=version,
        expected_state_version=series.state_version,
        proposal={"events": events},
        review_note=None,
        risk_override={"reason": "剧情需要"},
    )
    rows = db.query(SeriesRiskOverride).filter_by(series_id=series.id).all()
    assert len(rows) == 1
    assert rows[0].reason == "剧情需要"


def test_confirm_snapshot_replay_marks_downstream_needs_review(db):
    series = _new_series(db)
    _confirmed_episode(db, series, 1, event_key="ev_1")
    ep2, sv2 = _confirmed_episode(db, series, 2, event_key="ev_2")
    ep3, _ = _confirmed_episode(db, series, 3, event_key="ev_3")

    # 修订第 2 集：生成新版本并确认
    new_version = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=ep2.id,
        version=2,
        content="第 2 集修订正文",
        status="awaiting_review",
        facts_status="extracted",
        validation_result={
            "events": [{"event_key": "ev_2b", "event_type": "other", "title": "修订事件"}]
        },
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(new_version)
    db.flush()
    ep2.script_status = "awaiting_review"
    ep2.script_current_version_id = new_version.id
    db.commit()

    state_commit_service.confirm_script(
        db,
        series=series,
        episode=ep2,
        script_version=new_version,
        expected_state_version=series.state_version,
        proposal={"events": [{"event_key": "ev_2b", "event_type": "other", "title": "修订事件"}]},
        review_note=None,
        acknowledge_impact=True,
    )
    db.refresh(ep3)
    db.refresh(sv2)
    assert ep3.script_status == "needs_review"
    assert ep3.review_reason["trigger_episode_number"] == 2
    assert sv2.status == "superseded"

    # 快照顺序：第 3 集的新快照基于第 3 集重放，版本号严格递增
    from app.models import ContinuitySnapshot

    snapshots = (
        db.query(ContinuitySnapshot)
        .filter_by(series_id=series.id)
        .order_by(ContinuitySnapshot.version.asc())
        .all()
    )
    assert [s.based_on_episode_id for s in snapshots][-2:] == [ep2.id, ep3.id]
    assert [s.version for s in snapshots] == sorted(s.version for s in snapshots)


def test_revision_flow_and_accept_impact_review(db):
    series = _new_series(db)
    ep1, _ = _confirmed_episode(db, series, 1)
    first = revision_service.start_revision(db, series=series, episode=ep1)
    assert first["requires_ack"] is True
    second = revision_service.start_revision(
        db, series=series, episode=ep1, acknowledge_impact=True
    )
    assert second["requires_ack"] is False
    db.refresh(ep1)
    assert ep1.script_status == "draft"
    assert ep1.confirmed_script_version_id is not None

    ep1.script_status = "needs_review"
    db.commit()
    revision_service.accept_impact_review(db, series=series, episode=ep1, note="确认保留")
    db.refresh(ep1)
    assert ep1.script_status == "confirmed"
    assert ep1.review_reason is None


def test_revision_confirm_does_not_ask_impact_again(db):
    series = _new_series(db)
    ep1, _ = _confirmed_episode(db, series, 1, event_key="ev_1")
    ep2, _ = _confirmed_episode(db, series, 2, event_key="ev_2")

    result = revision_service.start_revision(
        db, series=series, episode=ep1, acknowledge_impact=True
    )
    draft = db.get(SeriesScriptVersion, result["script_version_id"])
    events = [{"event_key": "ev_1b", "event_type": "other", "title": "修订事件"}]
    draft.facts_status = "extracted"
    draft.validation_result = {**(draft.validation_result or {}), "events": events}
    ep1.script_status = "awaiting_review"
    ep1.script_current_version_id = draft.id
    db.commit()

    # 修订入口已确认过影响，这里不再传 acknowledge_impact 也应允许确认
    state_commit_service.confirm_script(
        db,
        series=series,
        episode=ep1,
        script_version=draft,
        expected_state_version=series.state_version,
        proposal={"events": events},
        review_note=None,
    )
    db.refresh(ep2)
    assert ep2.script_status == "needs_review"


def test_confirm_does_not_overwrite_started_project(db):
    series = _new_series(db)
    project = Project(
        id=ids.project_id(),
        name="已开始解析的项目",
        creation_type="script",
        aspect_ratio="9:16",
        status="active",
        current_parse_version_id="pv_existing",
    )
    db.add(project)
    db.flush()
    old = ScriptVersion(
        id=ids.script_version_id(),
        project_id=project.id,
        version=1,
        content_snapshot="旧正文",
        content_hash="x",
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(old)
    db.flush()
    project.current_script_version_id = old.id

    episode = episode_service.create_episode(
        db, series.id, EpisodeCreate(episode_number=1, project_id=project.id)
    )
    events = [{"event_key": "ev_1", "event_type": "other", "title": "事件"}]
    version = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=1,
        content="新正文",
        status="awaiting_review",
        facts_status="extracted",
        validation_result={"events": events},
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
    )
    db.add(version)
    db.flush()
    episode.script_status = "awaiting_review"
    episode.script_current_version_id = version.id
    db.commit()

    state_commit_service.confirm_script(
        db,
        series=series,
        episode=episode,
        script_version=version,
        expected_state_version=series.state_version,
        proposal={"events": events},
        review_note=None,
    )
    db.refresh(project)
    assert db.get(ScriptVersion, old.id).content_snapshot == "旧正文"
    assert project.settings.get("series_script_update_available")
