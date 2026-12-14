"""结构一致性回归：迁移到 head 的库必须包含 ORM 声明的全部表与列。

背景（2026-12-14 自测发现）：真实库 `alembic_version` 已是 head，
但 `agent_message.client_msg_id` 等三列实际不存在，接口运行时才 500。
本用例从空库跑完整迁移链，逐表比对列，防止「版本号到了、列没建」再次发生。

只校验「缺失」：历史遗留的多余列（旧业务字段）允许保留，不做删除断言。
"""
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from alembic import command
from app.models import Base

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


@pytest.fixture()
def migrated_db(tmp_path, monkeypatch):
    db_path = (tmp_path / "schema_drift.db").resolve()
    db_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DLAB_DATABASE_URL", db_url)
    from app.core.config import clear_settings_cache

    clear_settings_cache()
    try:
        command.upgrade(_config(db_url), "head")
        yield db_url
    finally:
        clear_settings_cache()


def test_migrated_schema_matches_orm(migrated_db):
    engine = create_engine(migrated_db)
    try:
        insp = inspect(engine)
        existing = set(insp.get_table_names())
        missing_tables: list[str] = []
        missing_columns: dict[str, list[str]] = {}
        for table in Base.metadata.sorted_tables:
            if table.name not in existing:
                missing_tables.append(table.name)
                continue
            db_cols = {c["name"] for c in insp.get_columns(table.name)}
            orm_cols = {c.name for c in table.columns}
            missing = sorted(orm_cols - db_cols)
            if missing:
                missing_columns[table.name] = missing
    finally:
        engine.dispose()

    assert not missing_tables, f"迁移链缺少表：{missing_tables}"
    assert not missing_columns, f"迁移链缺少列：{missing_columns}"
