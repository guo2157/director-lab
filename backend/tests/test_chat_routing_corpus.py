"""RS0：路由语料回放（现路径 v1 快照）。

断言口径：每条用例的实际 `turn_trace` 必须与语料里录制的 `current` 逐字段一致。
漂移只有两种处理方式——修代码，或者由人重新录制语料；测试本身不改写期望。

`known_wrong=true` 的条目表示「现状与重构目标不一致且已知」，
它们的 current 照样要稳定（否则说明连现状都不可复现），
target 到 RS4 打开 v2 后才作为断言。
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from tests.helpers.routing_harness import (
    install_llm_stubs,
    load_corpus,
    make_project_factory,
    run_case,
    stub_media_background_jobs,
    stub_web_search,
)


@pytest.fixture()
def db_mod(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as _db
    from app.core.config import clear_settings_cache
    from app.models import Base

    engine = _db.make_engine(f"sqlite:///{tmp_path / 'corpus.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(_db, "engine", engine)
    monkeypatch.setattr(
        _db,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    # RS6：本文件比对 v1 录制快照（current 字段），显式钉 v1。
    monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "false")
    clear_settings_cache()
    yield _db
    clear_settings_cache()


@pytest.fixture()
def client(db_mod):
    from app.main import app

    return TestClient(app)


@pytest.fixture()
def stubs(monkeypatch):
    import app.services.search_service as search_mod

    original_search = search_mod.run_web_search
    canned = {c.text: c.llm for c in load_corpus() if c.llm}
    install_llm_stubs(canned, monkeypatch=monkeypatch)
    stub_web_search()
    stub_media_background_jobs()
    saved_env = {k: os.environ.get(k) for k in ("DLAB_AGENT_MEDIA_CHAT_ENABLED",)}
    yield
    search_mod.run_web_search = original_search
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def test_corpus_is_loaded_and_has_targets():
    cases = load_corpus()
    assert len(cases) >= 150, "语料至少 150 条（RS3a 已补齐）"
    assert all(c.target.get("intent_key") for c in cases), "每条都要有 target.intent_key"
    assert all(c.current for c in cases), "每条都要有录制好的 current"


def test_v1_routing_matches_recorded_snapshot(client, db_mod, stubs):
    cases = load_corpus()
    make_project = make_project_factory(db_mod)

    mismatches = []
    for case in cases:
        got = run_case(client, db_mod, make_project, case)
        if got != case.current:
            mismatches.append((case.context, case.text, case.current, got))

    assert not mismatches, "\n".join(
        f"{ctx}|{text}\n  期望 {exp}\n  实际 {act}" for ctx, text, exp, act in mismatches
    )
