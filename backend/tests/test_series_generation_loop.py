"""P4 生成循环测试：第 2 轮通过、3 次失败、哈希未变直接失败、LLMError 计入轮次、
手改只检查、上传先检查、确认保存、分析关口、造型行解析映射。"""
from datetime import datetime

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.integrations.llm import LLMError
from app.main import app
from app.models import (
    Base,
    Project,
    Series,
    SeriesAsset,
    SeriesEpisode,
    SeriesScriptDraft,
    SeriesScriptVersion,
)
from app.services.series import analysis_orchestrator, script_generation_service as gen

ADAPT = """第1集
场次1 夜·山门
造型：李明=常服，苏婉=常服
李明站在山门前，手里提着一盏灯。
李明：你来了。
苏婉：我来了。
"""

ALIAS_SCRIPT = """第1集
场次1 夜·山门
造型：李明=常服，苏婉=常服
李明站在山门前，手里提着一盏灯。
阿明：你来了。
苏婉：我来了。
"""

FIXED = ADAPT

UNKNOWN_BASE = """第1集
场次1 夜·山门
造型：李明=常服，苏婉=常服
阿明：你来了。
苏婉：我来了。
王五：我也来了。
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'generation.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    try:
        import app.worker.series_novel_executor as exec_mod

        monkeypatch.setattr(exec_mod, "SessionLocal", factory)
    except Exception:  # noqa: BLE001
        pass

    client = TestClient(app)
    yield client, factory
    engine.dispose()


def _setup(factory, *, with_entities=True, extra_speaker=False):
    db = factory()
    now = datetime(2026, 12, 1)
    s = Series(
        id=f"ser_{now.timestamp()}", name="生成测试", language="zh-CN", status="active",
        mainline_id="main", state_version=1, asset_library_version=1,
        target_episode_seconds=120, target_shots_min=1, target_shots_max=30,
        created_at=now, updated_at=now,
    )
    db.add(s)
    db.flush()
    ep = SeriesEpisode(
        id="ep_1", series_id=s.id, episode_number=1, title="第一章",
        chapter_title="第一章", chapter_text="李明站在山门前，遇见了苏婉。",
        chapter_hash="h1", source_kind="import", content_kind="novel",
        generation_status="not_started", generation_round=0, is_stale=False,
        script_status="draft", production_status="not_started",
        continuity_status="not_checked", narrative_status="not_submitted",
        knowledge_status="knowledge_not_started", mainline_id="main",
        created_at=now, updated_at=now,
    )
    db.add(ep)
    if with_entities:
        for idx, (name, aliases) in enumerate(
            [("李明", ["阿明"]), ("苏婉", [])], start=1
        ):
            db.add(SeriesAsset(
                id=f"sa_{idx}", series_id=s.id, asset_id=None, created_at=now,
                asset_type="character", canonical_name=name, aliases=aliases,
                appearance="外形描述", lifecycle_status="active",
                entity_status="confirmed", source_chapters=[1],
            ))
    db.commit()
    db.close()
    return s.id, ep.id


# ---------------------------------------------------------------- 生成循环


def test_generation_allowed_without_confirmed_entities(env, monkeypatch):
    """流程改为「先剧本、后实体表」：实体表未提取/未确认时也能生成剧本。"""
    _, factory = env
    _series_id, ep_id = _setup(factory, with_entities=False)
    monkeypatch.setattr(gen.script_writing, "write_script", lambda *a, **k: ADAPT)
    monkeypatch.setattr(
        gen.script_writing, "normalize_script",
        lambda source_text, config: {"normalized_text": FIXED},
    )
    db = factory()
    try:
        payload = gen.generate_episode_script(db, ep_id, mode="generate")
    finally:
        db.close()
    assert payload["generation_status"] == "passed"


def test_generation_second_round_passes_with_feedback(env, monkeypatch):
    _, factory = env
    _series_id, ep_id = _setup(factory)
    calls = {"adapt": 0, "normalize": []}

    def fake_write(mode, source_text, config):
        assert mode == "adapt"
        calls["adapt"] += 1
        assert "本章原文" in source_text and "李明" in source_text
        return ADAPT

    outputs = [ALIAS_SCRIPT, FIXED]

    def fake_normalize(source_text, config):
        calls["normalize"].append(dict(config or {}))
        return {"normalized_text": outputs[len(calls["normalize"]) - 1]}

    monkeypatch.setattr(gen.script_writing, "write_script", fake_write)
    monkeypatch.setattr(gen.script_writing, "normalize_script", fake_normalize)

    db = factory()
    try:
        payload = gen.generate_episode_script(db, ep_id, mode="generate")
    finally:
        db.close()
    assert payload["generation_status"] == "passed"
    assert payload["generation_round"] == 2
    assert [d["round"] for d in payload["drafts"]] == [0, 1, 2]
    assert [d["kind"] for d in payload["drafts"]] == ["adapt", "normalize", "normalize"]
    first_report = payload["drafts"][1]["check_report"]
    assert first_report["passed"] is False
    alias_issue = next(i for i in first_report["issues"] if i.get("used_alias") == "阿明")
    assert alias_issue["expected"] == "使用标准名「李明」"
    assert first_report["budget_report"] is not None
    # 第 2 轮 normalize 收到回灌 feedback（只含 error 问题 + 标准名表）
    second_config = calls["normalize"][1]
    assert "feedback" in second_config
    assert "阿明" in second_config["feedback"] and "李明" in second_config["feedback"]
    assert payload["drafts"][2]["check_report"]["passed"] is True


def test_generation_three_failures_mark_failed(env, monkeypatch):
    _, factory = env
    _series_id, ep_id = _setup(factory)
    monkeypatch.setattr(gen.script_writing, "write_script", lambda *a, **k: ADAPT)
    counter = {"n": 0}

    def fake_normalize(source_text, config):
        counter["n"] += 1
        return {"normalized_text": UNKNOWN_BASE + ("林动皱眉。\n" * counter["n"])}

    monkeypatch.setattr(gen.script_writing, "normalize_script", fake_normalize)
    db = factory()
    try:
        payload = gen.generate_episode_script(db, ep_id, mode="generate")
    finally:
        db.close()
    assert payload["generation_status"] == "failed"
    assert payload["generation_round"] == 3
    assert counter["n"] == 3
    assert [d["round"] for d in payload["drafts"]] == [0, 1, 2, 3]
    last = payload["drafts"][-1]["check_report"]
    assert last["passed"] is False
    assert any(i.get("used_alias") == "阿明" for i in last["issues"])
    assert any(w.get("unknown_name") == "王五" for w in last["warnings"])
    assert any(c["name"] == "王五" for c in last["new_entity_candidates"])


def test_generation_hash_unchanged_fails_without_spinning(env, monkeypatch):
    _, factory = env
    _series_id, ep_id = _setup(factory)
    monkeypatch.setattr(gen.script_writing, "write_script", lambda *a, **k: ALIAS_SCRIPT)
    calls = {"n": 0}

    def fake_normalize(source_text, config):
        calls["n"] += 1
        return {"normalized_text": source_text}  # 与输入完全一致

    monkeypatch.setattr(gen.script_writing, "normalize_script", fake_normalize)
    db = factory()
    try:
        payload = gen.generate_episode_script(db, ep_id, mode="generate")
    finally:
        db.close()
    assert payload["generation_status"] == "failed"
    assert payload["generation_round"] == 1
    assert calls["n"] == 1
    report = payload["report"]
    assert report["stop_reason"] == "content_hash_unchanged"
    assert any(i["rule"] == "no_progress" for i in report["issues"])


def test_generation_llm_error_counts_round(env, monkeypatch):
    _, factory = env
    _series_id, ep_id = _setup(factory)
    monkeypatch.setattr(gen.script_writing, "write_script", lambda *a, **k: ADAPT)
    calls = {"n": 0}

    def fake_normalize(source_text, config):
        calls["n"] += 1
        if calls["n"] == 1:
            raise LLMError("llm_invalid_output", "乱码")
        return {"normalized_text": FIXED}

    monkeypatch.setattr(gen.script_writing, "normalize_script", fake_normalize)
    db = factory()
    try:
        payload = gen.generate_episode_script(db, ep_id, mode="generate")
    finally:
        db.close()
    assert payload["generation_status"] == "passed"
    assert payload["generation_round"] == 2
    round1 = next(d for d in payload["drafts"] if d["round"] == 1)
    assert round1["content"] is None
    assert round1["check_report"]["issues"][0]["rule"] == "llm_error"


# ---------------------------------------------------------------- 手改 / 上传


def test_manual_check_does_not_call_llm(env, monkeypatch):
    _, factory = env
    _series_id, ep_id = _setup(factory)

    def boom(*a, **k):
        raise AssertionError("手改写只检查，不应调用 LLM")

    monkeypatch.setattr(gen.script_writing, "write_script", boom)
    monkeypatch.setattr(gen.script_writing, "normalize_script", boom)
    db = factory()
    try:
        payload = gen.generate_episode_script(db, ep_id, mode="check", content=FIXED)
    finally:
        db.close()
    assert payload["generation_status"] == "passed"
    manual = [d for d in payload["drafts"] if d["kind"] == "manual"]
    assert len(manual) == 1
    assert manual[0]["content"] == FIXED.strip()
    assert manual[0]["check_report"]["passed"] is True


def test_upload_checks_first_then_optimizes(env, monkeypatch):
    _, factory = env
    _series_id, ep_id = _setup(factory)
    upload_text = ALIAS_SCRIPT
    seen_feedback = []

    def fake_normalize(source_text, config):
        seen_feedback.append((config or {}).get("feedback"))
        return {"normalized_text": FIXED}

    monkeypatch.setattr(gen.script_writing, "normalize_script", fake_normalize)
    db = factory()
    try:
        payload = gen.generate_episode_script(db, ep_id, mode="upload", content=upload_text)
    finally:
        db.close()
    assert payload["generation_status"] == "passed"
    assert payload["generation_round"] == 2
    upload_draft = next(d for d in payload["drafts"] if d["kind"] == "upload")
    assert upload_draft["round"] == 1
    assert upload_draft["check_report"]["passed"] is False
    assert seen_feedback and "阿明" in (seen_feedback[0] or "")
    normalize_drafts = [d for d in payload["drafts"] if d["kind"] == "normalize"]
    assert normalize_drafts[0]["round"] == 2
    assert normalize_drafts[0]["check_report"]["passed"] is True


# ---------------------------------------------------------------- 确认与分析关口


def test_confirm_script_and_analysis_gate(env, monkeypatch):
    _, factory = env
    series_id, ep_id = _setup(factory)
    monkeypatch.setattr(gen.script_writing, "write_script", lambda *a, **k: ADAPT)
    monkeypatch.setattr(
        gen.script_writing, "normalize_script",
        lambda source_text, config: {"normalized_text": FIXED},
    )
    db = factory()
    try:
        payload = gen.generate_episode_script(db, ep_id, mode="generate")
        assert payload["generation_status"] == "passed"

        # 未确认的章节集分析被拒绝
        ep = db.get(SeriesEpisode, ep_id)
        series = db.get(Series, series_id)
        with pytest.raises(HTTPException) as exc_info:
            analysis_orchestrator.start_analysis(
                db, series=series, episode=ep, script_version=None
            )
        assert exc_info.value.detail["code"] == "series_script_not_checked"

        # 确认保存：写 SeriesScriptVersion + 项目 ScriptVersion
        res = gen.confirm_episode_script(db, ep_id)
        assert res["status"] == "updated"
        ep = db.get(SeriesEpisode, ep_id)
        assert ep.generation_status == "confirmed"
        assert ep.script_current_version_id
        sv = db.get(SeriesScriptVersion, ep.script_current_version_id)
        assert sv is not None and sv.content == FIXED.strip()
        project = db.get(Project, ep.project_id)
        assert project is not None
        assert project.settings["episode_duration_target"] == 120
        # 再次确认幂等跳过
        res2 = gen.confirm_episode_script(db, ep_id)
        assert res2["status"] == "skipped"

        # legacy_script 集豁免分析关口
        now = datetime(2026, 12, 1)
        legacy = SeriesEpisode(
            id="ep_legacy", series_id=series_id, episode_number=9, title="旧集",
            # 故意保留默认 legacy_script / not_started
            generation_status="not_started", generation_round=0, is_stale=False,
            script_status="draft", production_status="not_started",
            continuity_status="not_checked", narrative_status="not_submitted",
            knowledge_status="knowledge_not_started", mainline_id="main",
            created_at=now, updated_at=now,
        )
        db.add(legacy)
        db.commit()
        assert legacy.source_kind == "legacy_script"
        from app.services.series import script_submission_service

        submission = script_submission_service.submit_user_script(
            db, series=series, episode=legacy, content=ADAPT, title="旧集"
        )
        sv_legacy = db.get(SeriesScriptVersion, submission["series_script_version_id"])
        try:
            analysis_orchestrator.start_analysis(
                db, series=series, episode=legacy, script_version=sv_legacy
            )
        except HTTPException as exc:
            # 可以因其他原因失败，但绝不能是未检查关口
            assert exc.detail.get("code") != "series_script_not_checked"
    finally:
        db.close()


# ---------------------------------------------------------------- 接口流程


def test_scripts_api_generate_confirm(env, monkeypatch):
    client, factory = env
    r = client.post("/api/series", json={"name": "剧本接口"})
    series_id = r.json()["id"]
    r = client.post(
        f"/api/series/{series_id}/chapters/import",
        json={"chapters": [{"title": "第一章", "text": "第一章\n李明遇见苏婉。"}]},
    )
    episode_id = r.json()["episodes"][0]["id"]

    from app.models import ids

    db = factory()
    try:
        now = datetime(2026, 12, 1)
        for name, aliases in [("李明", ["阿明"]), ("苏婉", [])]:
            db.add(SeriesAsset(
                id=ids.series_asset_id(), series_id=series_id, asset_id=None,
                created_at=now, asset_type="character", canonical_name=name,
                aliases=aliases, appearance="外形", lifecycle_status="active",
                entity_status="confirmed", source_chapters=[1],
            ))
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(gen.script_writing, "write_script", lambda *a, **k: ADAPT)
    monkeypatch.setattr(
        gen.script_writing, "normalize_script",
        lambda source_text, config: {"normalized_text": FIXED},
    )
    r = client.post(f"/api/series/{series_id}/scripts/generate", json={})
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    from app.worker.series_novel_executor import execute_series_generate_scripts_job

    res = execute_series_generate_scripts_job(job_id)
    assert res["ok"] is True

    r = client.get(f"/api/episodes/{episode_id}/generation")
    assert r.status_code == 200
    data = r.json()
    assert data["generation_status"] == "passed"
    assert [d["kind"] for d in data["drafts"]] == ["adapt", "normalize"]

    # 手改稿 PUT：自动只检查
    r = client.put(f"/api/episodes/{episode_id}/script-draft", json={"content": FIXED})
    assert r.status_code == 200, r.text
    assert r.json()["generation_status"] == "passed"
    assert r.json()["draft"]["kind"] == "manual"

    r = client.post(f"/api/series/{series_id}/scripts/confirm", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["updated"]) == 1
    assert body["updated"][0]["episode_id"] == episode_id
    # 再次确认进入 skipped
    r = client.post(f"/api/series/{series_id}/scripts/confirm", json={})
    assert len(r.json()["updated"]) == 0
    assert len(r.json()["skipped"]) == 1


# ---------------------------------------------------------------- 造型行 → 镜头状态


def test_parse_costume_line_maps_to_shot_state_not_dialogue():
    from app.services.script_parse import normalize_parse_output

    script = (
        "第1集\n场次1 夜·房间\n"
        "造型：林动=受伤，苏婉=常服\n"
        "林动：你来了。\n苏婉：我来了。\n"
    )
    state = {
        "pose": "站", "position": "屋中", "expression": "平静",
        "holding": "无", "costume": "常服", "injury": "无",
    }
    raw = {
        "characters": [{"name": "造型"}, {"name": "林动"}, {"name": "苏婉"}],
        "props": [],
        "episodes": [{"episode": 1}],
        "scenes": [
            {
                "episode": 1, "title": "房间", "time_note": "夜",
                "shots": [
                    {
                        "episode": 1, "seq": 1, "character_id": "林动", "speaker": "林动",
                        "dialogue": "你来了。",
                        "dialogue_segments": [
                            {"speaker": "林动", "text": "你来了。"},
                            {"speaker": "造型", "text": "林动=受伤"},
                        ],
                        "duration": 4, "emotion": "neutral",
                        "start_state": dict(state), "end_state": dict(state),
                        "beats": [{"action": "林动抬头", "duration": 2}],
                    },
                    {
                        "episode": 1, "seq": 2, "character_id": "苏婉", "speaker": "苏婉",
                        "dialogue": "我来了。",
                        "dialogue_segments": [{"speaker": "苏婉", "text": "我来了。"}],
                        "duration": 4, "emotion": "neutral",
                        "start_state": dict(state), "end_state": dict(state),
                        "beats": [{"action": "苏婉走近", "duration": 2}],
                    },
                ],
            }
        ],
    }
    result = normalize_parse_output(
        raw, episode_start=1, episode_count=1, script_text=script
    )
    names = [c.get("name") for c in result.data["characters"]]
    assert "造型" not in names
    assert set(names) == {"林动", "苏婉"}
    shots = result.data["scenes"][0]["shots"]
    lin = shots[0]
    assert all(seg.get("speaker") != "造型" for seg in lin["dialogue_segments"])
    assert lin["start_state"]["costume"] == "受伤"
    assert lin["end_state"]["costume"] == "受伤"
    assert lin["start_state"]["injury"] == "受伤"
    su = shots[1]
    assert su["start_state"]["costume"] == "常服"
    assert su["start_state"]["injury"] == "无"
