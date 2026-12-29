"""i3a1b4c5d6e8（全局音色库三来源）迁移验收。

回归点：SQLite 下改 job.project_id 可空走 batch 重建表，job_event / job_input_ref
有行引用 job 时，若迁移连接开启 PRAGMA foreign_keys=ON，DROP TABLE job 必报
FOREIGN KEY constraint failed（2026-12-24 真库踩坑：voice_library 新列已落库、
alembic_version 仍停在 h2，每次应用启动重跑都失败）。同时覆盖半成品库幂等。
"""
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from alembic import command

BACKEND_DIR = Path(__file__).resolve().parents[1]
PREV_REVISION = "h2a1b3c4d5e7"
NEW_REVISION = "m8a1b2c3d4f2"
VOICE_COLUMNS = {"source_type", "design_prompt", "reference_audio_path", "reference_text", "reference_duration_ms", "seed"}
NOW = "2026-12-24 00:00:00"


def _config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _version(db_url: str) -> str:
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            return conn.execute(text("select version_num from alembic_version")).scalar_one()
    finally:
        engine.dispose()


def _job_project_id(db_url: str) -> dict:
    engine = create_engine(db_url)
    try:
        cols = {c["name"]: c for c in inspect(engine).get_columns("job")}
        return cols["project_id"]
    finally:
        engine.dispose()


def _voice_columns(db_url: str) -> set:
    engine = create_engine(db_url)
    try:
        return {c["name"] for c in inspect(engine).get_columns("voice_library")}
    finally:
        engine.dispose()


def _tables(db_url: str) -> set:
    engine = create_engine(db_url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    db_path = (tmp_path / "voice_sources.db").resolve()
    db_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DLAB_DATABASE_URL", db_url)
    from app.core.config import clear_settings_cache, get_settings

    clear_settings_cache()
    try:
        resolved = Path(make_url(get_settings().database_url).database).resolve()
        assert resolved == db_path, f"迁移测试未指向临时库：{resolved}"
        yield db_url
    finally:
        clear_settings_cache()


def _seed_job_graph(db_url: str) -> None:
    """在 h2 结构里造出被 job_event / job_input_ref 引用的 job 行。"""
    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO project (id, name, aspect_ratio, created_at, updated_at) "
                    "VALUES ('prj_legacy', '旧项目', '9:16', :now, :now)"
                ),
                {"now": NOW},
            )
            conn.execute(
                text(
                    "INSERT INTO job (id, project_id, job_type, status, attempts, submission_state, created_at, priority) "
                    "VALUES ('job_legacy', 'prj_legacy', 'render', 'succeeded', 1, 'not_submitted', :now, 0)"
                ),
                {"now": NOW},
            )
            conn.execute(
                text(
                    "INSERT INTO job_event (event_seq, job_id, event_type, created_at) "
                    "VALUES (1, 'job_legacy', 'status', :now)"
                ),
                {"now": NOW},
            )
            conn.execute(
                text(
                    "INSERT INTO job_input_ref (id, job_id, slot_param, required, created_at) "
                    "VALUES ('jir_legacy', 'job_legacy', 'image', 0, :now)"
                ),
                {"now": NOW},
            )
    finally:
        engine.dispose()


def test_upgrade_with_child_rows_then_roundtrip(tmp_db):
    db_url = tmp_db
    cfg = _config(db_url)

    command.upgrade(cfg, PREV_REVISION)
    assert _version(db_url) == PREV_REVISION
    assert _job_project_id(db_url)["nullable"] is False
    _seed_job_graph(db_url)

    command.upgrade(cfg, NEW_REVISION)
    assert _version(db_url) == NEW_REVISION
    assert _job_project_id(db_url)["nullable"] is True
    assert VOICE_COLUMNS <= _voice_columns(db_url)
    # 半成品临时表不残留，子表数据仍在，job 索引重建完成
    assert "_alembic_tmp_job" not in _tables(db_url)
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("select count(*) from job where id='job_legacy'")).scalar_one() == 1
            assert conn.execute(text("select count(*) from job_event where job_id='job_legacy'")).scalar_one() == 1
            assert conn.execute(text("select count(*) from job_input_ref where job_id='job_legacy'")).scalar_one() == 1
        idx = {i["name"] for i in inspect(engine).get_indexes("job")}
        assert {"ix_job_project_status", "ux_job_request_key", "ix_job_status_priority"} <= idx
    finally:
        engine.dispose()

    command.downgrade(cfg, PREV_REVISION)
    assert _version(db_url) == PREV_REVISION
    assert _job_project_id(db_url)["nullable"] is False
    assert not (VOICE_COLUMNS & _voice_columns(db_url))

    command.upgrade(cfg, NEW_REVISION)
    assert _version(db_url) == NEW_REVISION
    assert _job_project_id(db_url)["nullable"] is True


def test_half_applied_columns_are_idempotent(tmp_db):
    """真库踩坑现场：新列已落库、版本号停在 h2，重跑 upgrade 不能再撞 duplicate column。"""
    db_url = tmp_db
    cfg = _config(db_url)
    command.upgrade(cfg, PREV_REVISION)

    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE voice_library ADD COLUMN source_type VARCHAR(32) NOT NULL DEFAULT 'preset'"))
            conn.execute(text("ALTER TABLE voice_library ADD COLUMN seed INTEGER"))
    finally:
        engine.dispose()

    command.upgrade(cfg, NEW_REVISION)
    assert _version(db_url) == NEW_REVISION
    assert VOICE_COLUMNS <= _voice_columns(db_url)
    assert _job_project_id(db_url)["nullable"] is True

    command.downgrade(cfg, PREV_REVISION)
    assert _version(db_url) == PREV_REVISION
    assert not (VOICE_COLUMNS & _voice_columns(db_url))
