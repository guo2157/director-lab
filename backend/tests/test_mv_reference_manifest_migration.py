"""j5a1b2c3d4e9（mv_task 参考图角色清单 / 审核方式）迁移往返验收。

覆盖：升级 → 回退 → 再升级；列可空性、server_default、历史行取值（旧任务落在 legacy/auto）。
"""
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from alembic import command

BACKEND_DIR = Path(__file__).resolve().parents[1]
PREV_REVISION = "i3a1b4c5d6e8"
NEW_REVISION = "m8a1b2c3d4f2"
NEW_COLUMNS = {"reference_manifest", "input_schema_version", "review_mode"}


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    """alembic/env.py 无条件用 get_settings().database_url 覆盖 Config 地址，必须走环境变量。"""
    db_path = (tmp_path / "mv_manifest.db").resolve()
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


def _config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _columns(db_url: str) -> dict:
    engine = create_engine(db_url)
    try:
        return {c["name"]: c for c in inspect(engine).get_columns("mv_task")}
    finally:
        engine.dispose()


def _version(db_url: str) -> str:
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            return conn.execute(text("select version_num from alembic_version")).scalar_one()
    finally:
        engine.dispose()


def test_mv_task_manifest_columns_roundtrip(tmp_db):
    db_url = tmp_db
    cfg = _config(db_url)
    command.upgrade(cfg, PREV_REVISION)
    assert not (NEW_COLUMNS & set(_columns(db_url)))

    command.upgrade(cfg, NEW_REVISION)
    assert _version(db_url) == NEW_REVISION
    columns = _columns(db_url)
    for name in NEW_COLUMNS:
        assert name in columns, name
        assert columns[name]["nullable"] is False
    assert "legacy" in str(columns["input_schema_version"]["default"])
    assert "auto" in str(columns["review_mode"]["default"])

    # 历史行：新列取默认值（旧任务不会被改成 manual）
    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "insert into mv_task (id, machine_id, audio_source, audio_path, audio_hash,"
                " audio_duration_ms, audio_size_bytes, theme, lyrics, reference_paths,"
                " reference_hash, fingerprint, status, progress, segment_count,"
                " segment_seconds, segment_frames, keyframe_regenerate_count, task_type,"
                " aspect_ratio, audio_ref_enabled, keep_bgm, expression_style,"
                " created_at, updated_at) values ('t1','m1','upload','a.wav','h',1000,10,"
                " 'theme','lyrics','[]','','fp','succeeded',1.0,1,10.0,243,0,'digital',"
                " '9:16',0,0,'natural','2026-12-24 00:00:00','2026-12-24 00:00:00')"
            ))
            row = conn.execute(text(
                "select reference_manifest, input_schema_version, review_mode from mv_task where id='t1'"
            )).one()
        assert row == ("[]", "legacy", "auto")
    finally:
        engine.dispose()

    command.downgrade(cfg, PREV_REVISION)
    assert not (NEW_COLUMNS & set(_columns(db_url)))

    command.upgrade(cfg, NEW_REVISION)
    assert NEW_COLUMNS <= set(_columns(db_url))


def test_digital_audio_job_table_created_and_dropped(tmp_db):
    from sqlalchemy import inspect

    cfg = _config(tmp_db)
    command.upgrade(cfg, PREV_REVISION)
    command.upgrade(cfg, NEW_REVISION)
    engine = create_engine(tmp_db)
    try:
        assert "digital_audio_job" in inspect(engine).get_table_names()
        columns = {c["name"] for c in inspect(engine).get_columns("digital_audio_job")}
        assert {"id", "status", "audio_path", "expires_at", "consumed_at"} <= columns
    finally:
        engine.dispose()

    command.downgrade(cfg, "j5a1b2c3d4e9")
    engine = create_engine(tmp_db)
    try:
        assert "digital_audio_job" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    command.upgrade(cfg, NEW_REVISION)


def test_digital_avatar_profile_table_roundtrip(tmp_db):
    from sqlalchemy import inspect

    cfg = _config(tmp_db)
    command.upgrade(cfg, PREV_REVISION)
    command.upgrade(cfg, NEW_REVISION)
    engine = create_engine(tmp_db)
    try:
        assert "digital_avatar_profile" in inspect(engine).get_table_names()
        columns = {c["name"] for c in inspect(engine).get_columns("digital_avatar_profile")}
        assert {"id", "name", "composite_path", "portrait_path", "voice_library_id", "archived"} <= columns
    finally:
        engine.dispose()
    command.downgrade(cfg, "k6a1b2c3d4f0")
    engine = create_engine(tmp_db)
    try:
        assert "digital_avatar_profile" not in inspect(engine).get_table_names()
        assert "digital_audio_job" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    command.upgrade(cfg, NEW_REVISION)


def test_mv_task_appearance_prompt_column_roundtrip(tmp_db):
    """数字人外观描述快照列：head 存在且非空，回退到 m8 后移除。"""
    from sqlalchemy import inspect

    cfg = _config(tmp_db)
    command.upgrade(cfg, "head")
    engine = create_engine(tmp_db)
    try:
        columns = {c["name"]: c for c in inspect(engine).get_columns("mv_task")}
        assert "appearance_prompt" in columns
        assert columns["appearance_prompt"]["nullable"] is False
    finally:
        engine.dispose()

    command.downgrade(cfg, NEW_REVISION)
    engine = create_engine(tmp_db)
    try:
        columns = {c["name"] for c in inspect(engine).get_columns("mv_task")}
        assert "appearance_prompt" not in columns
    finally:
        engine.dispose()
    command.upgrade(cfg, "head")
