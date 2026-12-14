"""FX3 迁移验收：agent_message.client_msg_id 可升降级，且列可空。

真库由 alembic 管理；测试库由 conftest 钉在临时目录，这里在临时库上完成
「升级 → 回退 → 再升级」。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from alembic import command

BACKEND_DIR = Path(__file__).resolve().parents[1]
PREV_HEAD = "q1a2b3c4d5e1"
HEAD = "r1a2b3c4d5e2"
INDEX = "ix_agent_message_client_msg"


def _config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _columns(db_url: str) -> dict[str, dict]:
    engine = create_engine(db_url)
    try:
        return {c["name"]: c for c in inspect(engine).get_columns("agent_message")}
    finally:
        engine.dispose()


def _indexes(db_url: str) -> set[str]:
    engine = create_engine(db_url)
    try:
        return {i["name"] for i in inspect(engine).get_indexes("agent_message")}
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
    db_path = (tmp_path / "fx3_migration.db").resolve()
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


def test_client_msg_id_upgrade_downgrade_upgrade(tmp_db):
    cfg = _config(tmp_db)

    command.upgrade(cfg, HEAD)
    cols = _columns(tmp_db)
    assert "client_msg_id" in cols
    assert cols["client_msg_id"]["nullable"] is True
    assert INDEX in _indexes(tmp_db)
    assert _version(tmp_db) == HEAD

    command.downgrade(cfg, PREV_HEAD)
    assert "client_msg_id" not in _columns(tmp_db)
    assert INDEX not in _indexes(tmp_db)
    assert _version(tmp_db) == PREV_HEAD

    command.upgrade(cfg, HEAD)
    assert "client_msg_id" in _columns(tmp_db)
    assert INDEX in _indexes(tmp_db)
    assert _version(tmp_db) == HEAD
