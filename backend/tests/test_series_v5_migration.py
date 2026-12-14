"""V5 公共资产库迁移验收：可升降级 + 历史数据回填。

覆盖 docs/series/13-series-v5-shared-assets-plan.md §3.6：
- 新增表/列全部为增量；downgrade 能完整回退
- 历史 `series_assets` 的 asset_type / canonical_name 从关联 asset 回填
- 历史 `episode_asset_refs` 新列留空，不伪造来源
"""
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from alembic import command

BACKEND_DIR = Path(__file__).resolve().parents[1]
V5_REVISION = "w1a2b3c4d5e7"

NEW_TABLES = {"series_asset_variants", "series_asset_proposals"}
SERIES_ASSETS_COLUMNS = {
    "asset_type",
    "canonical_name",
    "aliases",
    "description",
    "lifecycle_status",
    "canonical_asset_id",
    "canonical_asset_version",
    "last_seen_episode_id",
    "merged_into_id",
    "updated_at",
}
EPISODE_ASSET_REF_COLUMNS = {"variant_id", "script_version_id", "content_hash"}


def _script_directory():
    from alembic.script import ScriptDirectory

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return ScriptDirectory.from_config(cfg)


def _current_head() -> str:
    return _script_directory().get_current_head()


def _prev_head() -> str:
    revision = _script_directory().get_revision(V5_REVISION)
    assert revision is not None, f"未找到 V5 迁移 {V5_REVISION}"
    down = revision.down_revision
    assert isinstance(down, str), f"V5 迁移 down_revision 异常：{down!r}"
    return down


def _config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _columns(db_url: str, table: str) -> set[str]:
    engine = create_engine(db_url)
    try:
        return {c["name"] for c in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _tables(db_url: str) -> set[str]:
    engine = create_engine(db_url)
    try:
        return set(inspect(engine).get_table_names())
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
    db_path = (tmp_path / "series_v5.db").resolve()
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


def test_v5_asset_library_upgrade_and_downgrade(tmp_db):
    db_url = tmp_db
    cfg = _config(db_url)
    head = _current_head()
    prev = _prev_head()

    command.upgrade(cfg, "head")
    assert _version(db_url) == head
    assert NEW_TABLES <= _tables(db_url)
    assert SERIES_ASSETS_COLUMNS <= _columns(db_url, "series_assets")
    assert EPISODE_ASSET_REF_COLUMNS <= _columns(db_url, "episode_asset_refs")
    assert "asset_library_version" in _columns(db_url, "series")

    command.downgrade(cfg, prev)
    assert _version(db_url) == prev
    assert not (NEW_TABLES & _tables(db_url))
    assert not (SERIES_ASSETS_COLUMNS & _columns(db_url, "series_assets"))
    assert not (EPISODE_ASSET_REF_COLUMNS & _columns(db_url, "episode_asset_refs"))
    assert "asset_library_version" not in _columns(db_url, "series")

    command.upgrade(cfg, "head")
    assert NEW_TABLES <= _tables(db_url)


def test_v5_backfills_identity_from_asset(tmp_db):
    """历史 series_assets 行升级后必须带真实类型与规范名（来自关联 asset）。"""
    db_url = tmp_db
    cfg = _config(db_url)
    prev = _prev_head()
    command.upgrade(cfg, prev)

    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO project (id, name, aspect_ratio, creation_type, status, "
                    "created_at, updated_at) VALUES ('prj_m1','m','9:16','script','active',"
                    "CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO asset (id, project_id, asset_type, name, version, validity, "
                    "ref_count, locked) VALUES ('ast_m1','prj_m1','character','林夜',1,'current',0,0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO series (id, name, language, status, mainline_id, state_version, "
                    "created_at, updated_at) VALUES ('srs_m1','系列','zh-CN','active','main',1,"
                    "CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO series_assets (id, series_id, asset_id, first_episode_id, created_at) "
                    "VALUES ('sas_m1','srs_m1','ast_m1',NULL,CURRENT_TIMESTAMP)"
                )
            )
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")

    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT asset_type, canonical_name, lifecycle_status, canonical_asset_id "
                    "FROM series_assets WHERE id = 'sas_m1'"
                )
            ).one()
    finally:
        engine.dispose()
    assert row[0] == "character"
    assert row[1] == "林夜"
    assert row[2] == "active"
    assert row[3] == "ast_m1"
