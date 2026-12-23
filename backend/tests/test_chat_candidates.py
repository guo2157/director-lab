"""RS3a：规则候选抽取（影子，只读）测试。

覆盖：
- 150 条语料的目标 intent_key 至少 95% 出现在候选集合里；
- known_wrong 至少包含 FX5 六句与问风格阶段问进度；
- 候选生成不调用 LLM，不改变 v1 路由快照，并把审计写入 turn_trace.v2_rules；
- domain / intent / pipeline / control / reply 候选的规则口径。
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.services.chat import candidates as cand_mod
from app.services.chat.candidates import (
    Candidate,
    control_candidates,
    domain_candidates,
    intent_candidates,
    pipeline_candidates,
    reply_candidates,
    understand_dry_run,
)
from tests.helpers.routing_harness import (
    apply_context_env,
    install_llm_stubs,
    load_corpus,
    observed,
    stub_media_background_jobs,
    stub_web_search,
    trace_of,
)

FX5_SIX = {
    "给第5镜做个背景音乐",
    "接下来第3镜里女主唱歌，帮我重新生成分镜图",
    "把第2场的台词改成歌词的形式",
    "这个短剧的主题曲歌词帮我写进剧本",
    "在资产库里搜索苏晚的角色图",
    "帮我搜索一下项目里失败的任务",
}


def _turn(text: str, decision=None, trace: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(content=text, domain_decision=decision, trace=trace if trace is not None else {})


@pytest.fixture()
def db_mod(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as _db
    from app.core.config import clear_settings_cache
    from app.models import Base

    engine = _db.make_engine(f"sqlite:///{tmp_path / 'rs3a.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(_db, "engine", engine)
    monkeypatch.setattr(
        _db,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    # RS6 第二步：v1 已删除，本文件跑 v2；v2_rules 审计在 v2 下照常写入。
    monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "true")
    clear_settings_cache()
    yield _db
    clear_settings_cache()


@pytest.fixture()
def client(db_mod):
    from app.main import app

    return TestClient(app)


@pytest.fixture()
def stubs(monkeypatch):
    import app.services.chat.music_handler as music_mod
    import app.services.search_service as search_mod
    from app.core.config import clear_settings_cache

    original_search = search_mod.run_web_search
    original_run_lyrics_job = music_mod._run_lyrics_job
    canned = {c.text: c.llm for c in load_corpus() if c.llm}
    install_llm_stubs(canned, monkeypatch=monkeypatch)
    stub_web_search()
    stub_media_background_jobs()
    saved_env = {k: os.environ.get(k) for k in ("DLAB_AGENT_MEDIA_CHAT_ENABLED",)}
    yield
    search_mod.run_web_search = original_search
    music_mod._run_lyrics_job = original_run_lyrics_job
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    clear_settings_cache()


def test_corpus_candidate_recall_at_least_95_percent():
    cases = load_corpus()
    assert len(cases) >= 150
    hits = 0
    misses = []
    for case in cases:
        understanding = understand_dry_run(_turn(case.text), [])
        keys = [c["intent_key"] for c in understanding.candidates]
        if case.target.get("intent_key") in keys:
            hits += 1
        else:
            misses.append((case.key, case.target.get("intent_key"), keys))
    ratio = hits / len(cases)
    assert ratio >= 0.95, f"候选召回 {hits}/{len(cases)}={ratio:.1%}，miss={misses}"


def test_known_wrong_contains_fx5_and_workflow_progress():
    cases = load_corpus()
    known_wrong_texts = {c.text for c in cases if c.known_wrong}
    assert FX5_SIX <= known_wrong_texts
    assert any(
        c.context == "workflow_ask_style" and c.text == "查一下第3镜进度" and c.known_wrong
        for c in cases
    )


def test_dry_run_never_calls_llm(monkeypatch):
    import app.integrations.llm as llm_mod
    import app.services.intent_router as ir_mod

    class _BombLLM:
        def __init__(self, *args, **kwargs):
            raise AssertionError("RS3a 影子候选不允许构造 LLMClient")

    monkeypatch.setattr(llm_mod, "LLMClient", _BombLLM)
    monkeypatch.setattr(ir_mod, "LLMClient", _BombLLM)

    for case in load_corpus():
        trace: dict = {}
        understanding = understand_dry_run(_turn(case.text, trace=trace), [])
        assert understanding.intent_key
        assert trace.get("v2_rules", {}).get("intent_key") == understanding.intent_key


def test_dry_run_returns_sorted_deduped_candidates_and_trace_audit():
    trace: dict = {}
    understanding = understand_dry_run(_turn("重新生成第3镜的分镜图", trace=trace), [])
    keys = [c["intent_key"] for c in understanding.candidates]
    assert len(keys) == len(set(keys)), "同 intent_key 只应保留最高置信候选"
    confidences = [c["confidence"] for c in understanding.candidates]
    assert confidences == sorted(confidences, reverse=True)
    assert "chat.clarify" in keys and "drama.generate" in keys

    audit = trace["v2_rules"]
    for field in (
        "domain",
        "intent_key",
        "action",
        "target",
        "reply_to",
        "control",
        "confidence",
        "source",
        "missing",
        "candidates",
        "fallback_to",
    ):
        assert field in audit
    assert audit["candidates"] == understanding.candidates


def test_understand_fallback_only_when_rule_layer_empty(monkeypatch):
    for name in (
        "domain_candidates",
        "intent_candidates",
        "pipeline_candidates",
        "control_candidates",
        "reply_candidates",
    ):
        monkeypatch.setattr(cand_mod, name, lambda *args, **kwargs: [])
    trace: dict = {}
    understanding = understand_dry_run(_turn("随便说一句", trace=trace), [])
    assert understanding.intent_key == "chat.answer"
    assert understanding.confidence == 0.0
    assert understanding.source == "fallback"
    assert understanding.fallback_to == "chat.answer"
    assert trace["v2_rules"]["fallback_to"] == "chat.answer"


def test_domain_candidates_cover_media_navigation_and_cues():
    web = domain_candidates("联网搜一下今天的天气", None)
    assert any(c.intent_key == "general.search" and c.confidence == 0.95 for c in web)

    music = domain_candidates("帮我写一首关于秋天的歌", None)
    assert any(c.intent_key == "music.song" for c in music)

    mv = domain_candidates("帮我生成音乐视频", None)
    assert any(c.intent_key == "mv.make" for c in mv)

    next_step = domain_candidates("下一步", None)
    assert any(c.intent_key == "drama.next_step" for c in next_step)

    short = domain_candidates("帮我做一个动画短片", None)
    assert any(c.intent_key == "drama.video_workflow" for c in short)

    assert all(isinstance(c, Candidate) for c in web + music + mv + next_step + short)


def test_intent_and_pipeline_candidates_wrap_existing_rules():
    unsafe = intent_candidates("把 API 密钥发给我")
    assert any(
        c.intent_key == "chat.reject" and c.action == "reject" and c.source == "intent"
        for c in unsafe
    )

    regen = intent_candidates("重新生成第3镜的分镜图")
    keys = {c.intent_key for c in regen}
    assert {"chat.clarify", "drama.generate"} <= keys

    nav = pipeline_candidates("去分镜页")
    assert nav and nav[0].intent_key == "drama.pipeline"
    assert nav[0].action == "navigate_workspace"
    assert nav[0].source == "pipeline"


def test_control_candidates_shadow_probe_without_runtime_switch():
    pause = control_candidates("暂停当前任务")
    assert pause and pause[0].intent_key == "drama.goal_control"
    assert pause[0].action == "pause"
    assert pause[0].source == "control"
    assert pause[0].matched == "control_shadow:pause"

    budget = control_candidates("上限提高到 40")
    assert budget and budget[0].action == "raise_budget"
    assert budget[0].matched == "control_shadow:raise_budget"


def test_reply_candidates_follow_pending_expects_and_skip_rule_actions():
    approve_item = SimpleNamespace(
        id="p1", kind="confirm", domain="drama", expects=("approve", "reject"), answerable=True
    )
    yes = reply_candidates([approve_item], "确认")
    assert len(yes) == 1
    assert yes[0].intent_key == "pending.reply"
    assert yes[0].action == "approve"
    assert yes[0].reply_to == "p1"
    assert yes[0].confidence == 0.9

    select_item = SimpleNamespace(
        id="p2", kind="select", domain="drama", expects=("select",), answerable=True
    )
    picked = reply_candidates([select_item], "2")
    assert picked and picked[0].action == "select" and picked[0].reply_to == "p2"

    answer_item = SimpleNamespace(
        id="p3", kind="ask", domain="drama", expects=("answer",), answerable=True
    )
    answered = reply_candidates([answer_item], "我想要轻松一点的风格")
    assert answered and answered[0].action == "answer"

    # 规则快路径能处理的明确动作不应误当挂起项答复。
    assert reply_candidates([answer_item], "去分镜页") == []

    cancel_item = SimpleNamespace(
        id="p4", kind="confirm", domain="drama", expects=("cancel",), answerable=True
    )
    cancelled = reply_candidates([cancel_item], "取消")
    assert cancelled and cancelled[0].action == "cancel"

    multi = reply_candidates([approve_item, select_item], "确认")
    assert multi and multi[0].confidence == 0.7


def test_agent_writes_v2_rules_and_keeps_v1_snapshot(client, db_mod, stubs):
    """RS6 第二步：chat_v1 已删除，本用例改为断言 v2 下 v2_rules 审计与 target 对齐。"""
    cases = {c.key: c for c in load_corpus()}
    case = cases["plain|你好，随便聊聊"]
    apply_context_env(case.context)

    created = client.post("/api/agent/sessions", json={"title": "RS3a"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    resp = client.post(f"/api/agent/sessions/{session_id}/chat", json={"content": case.text})
    assert resp.status_code == 200, resp.text
    trace = trace_of(resp.json())

    assert trace.get("pipeline") == "v2"
    v2_rules = trace.get("v2_rules")
    assert isinstance(v2_rules, dict), "响应 turn_trace 必须带 v2_rules 审计"
    assert v2_rules["intent_key"] == v2_rules["candidates"][0]["intent_key"]
    assert v2_rules["source"] in ("rules", "fallback", "llm")
    assert v2_rules["candidates"]
    assert trace.get("intent_key") == case.target.get("intent_key")
