"""RS6 第二步：路由语料（v2-only）。

旧 v1 快照 `current` 已随 chat_v1 一起清理；语料本身的完整性校验保留在这里。
v2 对齐 `target` 的门禁在 test_chat_pipeline_v2.py（四开关组合 × known_wrong 改对）。
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from tests.helpers.routing_harness import (
    install_llm_stubs,
    load_corpus,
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
    # RS6 第二步：v1 已删除，语料只跑 v2 门禁。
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
    assert all(c.target.get("domain") for c in cases), "每条都要有 target.domain"
