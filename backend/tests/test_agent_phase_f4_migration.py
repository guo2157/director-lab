"""F4 迁移验收：agent_memory 生命周期列（expires_at / last_used_at / use_count / scope_entity）可升降级。"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[1]
PREV_HEAD = "c9f2a4b8e6d1"
HEAD = "f4a1b2c3d4e5"
NEW_COLUMNS = {"expires_at", "last_used_at", "use_count", "scope_entity"}


def _config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _columns(db_url: str) -> dict[str, dict]:
    engine = create_engine(db_url)
    try:
        return {c["name"]: c for c in inspect(engine).get_columns("agent_memory")}
    finally:
        engine.dispose()


def _version(db_url: str) -> str:
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            return conn.execute(text("select version_num from alembic_version")).scalar_one()
    finally:
        engine.dispose()


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    db_path = (tmp_path / "f4_migration.db").resolve()
    db_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DLAB_DATABASE_URL", db_url)
    from app.core.config import clear_settings_cache, get_settings

    clear_settings_cache()
    try:
        resolved = Path(make_url(get_settings().database_url).database).resolve()
        assert resolved == db_path, f"迁移测试未指向 tmp 库：{resolved}"
        yield db_url
    finally:
        clear_settings_cache()


def test_memory_lifecycle_columns_roundtrip(tmp_db):
    cfg = _config(tmp_db)

    command.upgrade(cfg, HEAD)
    cols = _columns(tmp_db)
    assert NEW_COLUMNS <= set(cols), cols
    for name in NEW_COLUMNS:
        assert cols[name]["nullable"] is True, name
    assert _version(tmp_db) == HEAD

    command.downgrade(cfg, PREV_HEAD)
    assert not (NEW_COLUMNS & set(_columns(tmp_db)))
    assert _version(tmp_db) == PREV_HEAD

    command.upgrade(cfg, HEAD)
    assert NEW_COLUMNS <= set(_columns(tmp_db))
    assert _version(tmp_db) == HEAD
