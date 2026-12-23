"""RS3b+RS4：v2 对话流水线验收（150 条路由语料 × 四开关组合 + R2）。

四开关组合 = 媒体对话开/关 × Agent Runtime 开/关，均开启 `agent_chat_pipeline_v2`。
- 每条语料在四种组合下 `turn_trace` 的 intent_key / domain / action 必须符合 `target`；
- `known_wrong=true` 的条目在 v2 下必须全部改对；
- Runtime 开关只影响执行器内部，两态下 intent_key 必须一致；
- R2（RS6 第二步起 v1 基线已删除）：语料层面断言 v2 的「规则直达零调用」不变量——
  `v2_rules` 显示规则直达（source=rules）的轮次 llm_calls 必须为 0；
  llm_calls 由理解步骤与主回答的真实调用累加，规则直达不调用、不计数。
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from tests.helpers.routing_harness import (
    CONTEXT_PROJECT,
    CONTEXT_WORKFLOW_ASK_STYLE,
    apply_context_env,
    install_llm_stubs,
    load_corpus,
    make_project_factory,
    stub_media_background_jobs,
    stub_web_search,
    trace_of,
)

_TRACKED_ENV = (
    "DLAB_AGENT_MEDIA_CHAT_ENABLED",
    "DLAB_AGENT_RUNTIME_CHAT_ENABLED",
    "DLAB_AGENT_CHAT_PIPELINE_V2",
)


def _run_raw(client, db_mod, make_project, case, *, v2, runtime_on, media_on):
    from app.core.config import clear_settings_cache
    from app.models.agent import AgentSession
    from app.services import video_workflow as vw

    assert v2, "RS6 第二步：v1 入口已删除，只允许 v2"
    os.environ["DLAB_AGENT_CHAT_PIPELINE_V2"] = "true"
    os.environ["DLAB_AGENT_RUNTIME_CHAT_ENABLED"] = "true" if runtime_on else "false"
    apply_context_env(case.context)
    os.environ["DLAB_AGENT_MEDIA_CHAT_ENABLED"] = "true" if media_on else "false"
    project_id = None
    session_db = db_mod.SessionLocal()
    try:
        if case.context in (CONTEXT_PROJECT, CONTEXT_WORKFLOW_ASK_STYLE):
            project_id = make_project(session_db)
    finally:
        session_db.close()
    body = {"title": f"语料 {case.context}"}
    if project_id:
        body["project_id"] = project_id
    created = client.post("/api/agent/sessions", json=body)
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    if case.context == CONTEXT_WORKFLOW_ASK_STYLE:
        db = db_mod.SessionLocal()
        try:
            sess = db.get(AgentSession, session_id)
            vw.set_workflow_state(db, sess, {"stage": vw.STAGE_ASK_STYLE, "project_name": "小马过河"})
        finally:
            db.close()
    resp = client.post(f"/api/agent/sessions/{session_id}/chat", json={"content": case.text})
    assert resp.status_code == 200, f"{case.text}: {resp.status_code} {resp.text}"
    return trace_of(resp.json())


@pytest.fixture(scope="module")
def corpus_runs(tmp_path_factory):
    """一次性跑完 150 条 × (v1 基线 + v2 四组合)，供多条断言复用。"""
    mp = pytest.MonkeyPatch()
    from sqlalchemy.orm import sessionmaker

    import app.core.database as _db
    import app.services.chat.music_handler as music_mod
    import app.services.search_service as search_mod
    from app.core.config import clear_settings_cache
    from app.models import Base

    db_path = tmp_path_factory.mktemp("chat_v2") / "v2.db"
    engine = _db.make_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    mp.setattr(_db, "engine", engine)
    mp.setattr(
        _db,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    saved_env = {k: os.environ.get(k) for k in _TRACKED_ENV}
    saved_search = search_mod.run_web_search
    saved_lyrics = music_mod._run_lyrics_job
    canned = {c.text: c.llm for c in load_corpus() if c.llm}
    install_llm_stubs(canned, monkeypatch=mp)
    stub_web_search()
    stub_media_background_jobs()
    clear_settings_cache()

    from app.main import app

    client = TestClient(app)
    make_project = make_project_factory(_db)
    cases = load_corpus()
    runs = []
    try:
        for index, case in enumerate(cases):
            base_media = case.context == "media_on"
            v2_traces = {}
            for media_on in (False, True):
                for runtime_on in (False, True):
                    v2_traces[(media_on, runtime_on)] = _run_raw(
                        client, _db, make_project, case,
                        v2=True, runtime_on=runtime_on, media_on=media_on,
                    )
            runs.append(
                {
                    "index": index,
                    "case": case,
                    "base_media": base_media,
                    "v2": v2_traces,
                }
            )
    finally:
        search_mod.run_web_search = saved_search
        music_mod._run_lyrics_job = saved_lyrics
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        clear_settings_cache()
        mp.undo()

    assert len(runs) >= 150
    return runs


def test_v2_corpus_matches_target_in_all_switch_combos(corpus_runs):
    problems = []
    for run in corpus_runs:
        case = run["case"]
        target = case.target
        for (media_on, runtime_on), trace in run["v2"].items():
            for field in ("intent_key", "domain", "action"):
                if field in target and target.get(field) != trace.get(field):
                    problems.append(
                        f"#{run['index']} {case.context}|{case.text} "
                        f"m={media_on} r={runtime_on} {field}: "
                        f"期望 {target.get(field)!r} 实际 {trace.get(field)!r} "
                        f"(handled_by={trace.get('handled_by')!r})"
                    )
    assert not problems, "\n".join(problems)


def test_v2_known_wrong_cases_are_fixed(corpus_runs):
    known = [run for run in corpus_runs if run["case"].known_wrong]
    assert len(known) >= 13, "语料应保留至少 13 条 known_wrong 用例"
    problems = []
    for run in known:
        case = run["case"]
        target = case.target
        for (media_on, runtime_on), trace in run["v2"].items():
            got = {f: trace.get(f) for f in ("intent_key", "domain", "action")}
            expected = {f: target.get(f) for f in ("intent_key", "domain", "action") if f in target}
            diff = {f: (expected[f], got.get(f)) for f in expected if expected[f] != got.get(f)}
            if diff:
                problems.append(f"#{run['index']} {case.text} m={media_on} r={runtime_on} {diff}")
    assert not problems, "\n".join(problems)


def test_v2_runtime_switch_keeps_intent_key(corpus_runs):
    problems = []
    for run in corpus_runs:
        keyed = {
            (media, runtime): trace.get("intent_key")
            for (media, runtime), trace in run["v2"].items()
        }
        if len(set(keyed.values())) > 1:
            problems.append(f"#{run['index']} {run['case'].text}: {keyed}")
    assert not problems, "\n".join(problems)


def test_r2_llm_calls_v2_rule_direct_cases_never_call_llm(corpus_runs):
    """RS6 第二步：v1 基线已删除，R2 门禁迁移为 v2 自检。

    v2 规则层直达（v2_rules.llm == False）的轮次不得调用分类 LLM；
    规则层回落（source == "fallback"）时理解步骤必然走一次 LLM（v2_rules.llm == True）。
    整轮 llm_calls 还会计入主回答执行器的调用，因此这里校验的是「理解步骤是否调 LLM」。
    """
    problems = []
    for run in corpus_runs:
        case = run["case"]
        for (media_on, runtime_on), trace in run["v2"].items():
            rules = trace.get("v2_rules") or {}
            used_llm = rules.get("llm")
            source = rules.get("source")
            if source in ("fallback", "llm") and not used_llm:
                problems.append(
                    f"#{run['index']} {case.context}|{case.text} m={media_on} r={runtime_on}: "
                    f"source={source} 却未走 LLM"
                )
            if source == "rules" and used_llm:
                problems.append(
                    f"#{run['index']} {case.context}|{case.text} m={media_on} r={runtime_on}: "
                    "规则直达却调用了分类 LLM"
                )
    assert not problems, "\n".join(problems)


def test_v2_dispatch_honors_fallback_to(tmp_path, monkeypatch):
    """执行器返回 fallback_to 时，v2 仲裁层必须改派到指定 intent_key 并完成提交。"""
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    import app.api.v1.agent as agent_mod
    import app.core.database as _db
    import app.services.intent_router as ir_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base
    from app.services.chat.executors import registry as exec_registry
    from app.services.chat.executors.registry import ExecutorResult
    from app.services.intent_router import IntentResult

    engine = _db.make_engine(f"sqlite:///{tmp_path / 'v2_fallback.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(_db, "engine", engine)
    monkeypatch.setattr(
        _db,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "true")
    monkeypatch.setenv("DLAB_AGENT_RUNTIME_CHAT_ENABLED", "false")
    monkeypatch.setenv("DLAB_AGENT_MEDIA_CHAT_ENABLED", "false")
    monkeypatch.setattr(
        ir_mod,
        "classify_intent",
        lambda *a, **k: IntentResult(
            "query", "测试桩", risk_level="low", confidence=1.0, source="test_stub"
        ),
    )
    monkeypatch.setattr(agent_mod.LLMClient, "chat_messages", lambda self, messages, **k: "普通回复")
    clear_settings_cache()

    original_dispatch = exec_registry.dispatch
    seen: list[str] = []

    def _dispatch(key, ec):
        seen.append(key)
        if len(seen) == 1:
            ec.turn.trace["v2_executor"] = {
                "requested": key,
                "used": "__fallback_test__",
                "unknown": False,
            }
            return ExecutorResult(turn_result=None, fallback_to="chat.answer")
        return original_dispatch(key, ec)

    monkeypatch.setattr(exec_registry, "dispatch", _dispatch)
    try:
        client = TestClient(app)
        created = client.post("/api/agent/sessions", json={"title": "fallback 测试"})
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        resp = client.post(
            f"/api/agent/sessions/{session_id}/chat",
            json={"content": "你好"},
        )
        assert resp.status_code == 200, resp.text
        assert len(seen) >= 2, seen
        assert seen[0] == seen[1]
        assistant = (resp.json().get("assistant_message") or {}) or {}
        assert assistant.get("content")
    finally:
        clear_settings_cache()
