"""Phase D D0 验收：资产审核字段可升降级 + 审核事件白名单可用。"""
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from alembic import command

BACKEND_DIR = Path(__file__).resolve().parents[1]
# Phase D D0（资产审核字段）迁移的 revision id
PHASE_D_REVISION = "d1a2b3c4e5f6"
NEW_COLUMNS = {"review_status", "reviewed_at", "reviewer", "review_comment", "review_round", "review_refs"}


def _script_directory():
    """按 alembic 脚本目录构建 ScriptDirectory，仅用于读取迁移链元信息。"""
    from alembic.script import ScriptDirectory

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return ScriptDirectory.from_config(cfg)


def _current_head() -> str:
    """动态读取迁移链 head：新增迁移后无需再改测试里的版本号。"""
    return _script_directory().get_current_head()


def _prev_head() -> str:
    """D0 审核字段迁移的前一版本：从迁移链反查，避免硬编码随链漂移失效。"""
    revision = _script_directory().get_revision(PHASE_D_REVISION)
    assert revision is not None, f"未找到 Phase D 迁移 {PHASE_D_REVISION}"
    down = revision.down_revision
    assert isinstance(down, str), f"D0 迁移的 down_revision 异常：{down!r}"
    return down


def _config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _columns(db_url: str) -> set[str]:
    engine = create_engine(db_url)
    try:
        return {c["name"] for c in inspect(engine).get_columns("asset")}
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
    db_path = (tmp_path / "phase_d.db").resolve()
    db_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DLAB_DATABASE_URL", db_url)
    from app.core.config import clear_settings_cache, get_settings

    clear_settings_cache()
    try:
        resolved = Path(make_url(get_settings().database_url).database).resolve()
        assert resolved == db_path, f"迁移测试未指向 tmp 库：{resolved}"
        yield db_url, db_path
    finally:
        clear_settings_cache()


def test_phase_d_columns_upgrade_and_downgrade(tmp_db):
    db_url, db_path = tmp_db
    cfg = _config(db_url)
    head = _current_head()
    prev_head = _prev_head()

    command.upgrade(cfg, "head")
    assert db_path.exists(), "upgrade 未连到 tmp 库"
    assert NEW_COLUMNS <= _columns(db_url)
    assert _version(db_url) == head

    command.downgrade(cfg, prev_head)
    assert not (NEW_COLUMNS & _columns(db_url))
    assert _version(db_url) == prev_head

    command.upgrade(cfg, "head")
    assert NEW_COLUMNS <= _columns(db_url)


def test_phase_d_columns_are_nullable(tmp_db):
    """旧代码在未升级库上仍可运行；新列不影响旧写入。"""
    db_url, _ = tmp_db
    command.upgrade(_config(db_url), "head")
    engine = create_engine(db_url)
    try:
        by_name = {c["name"]: c for c in inspect(engine).get_columns("asset")}
        for col in NEW_COLUMNS:
            assert by_name[col]["nullable"] is True, f"asset.{col} 必须可空"
    finally:
        engine.dispose()


def test_phase_d_review_status_index(tmp_db):
    db_url, _ = tmp_db
    command.upgrade(_config(db_url), "head")
    engine = create_engine(db_url)
    try:
        indexes = {i["name"] for i in inspect(engine).get_indexes("asset")}
    finally:
        engine.dispose()
    assert "ix_asset_review_status" in indexes


def test_new_asset_row_starts_unreviewed(db):
    from datetime import datetime

    from app.models import Asset, Project, ids

    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name="D0 审核字段项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.flush()
    asset = Asset(
        id=ids.asset_id(),
        project_id=project.id,
        asset_type="character",
        name="角色1",
        version=1,
        validity="current",
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    assert asset.review_status is None
    assert asset.reviewed_at is None
    assert asset.review_comment is None
    assert asset.review_round is None
    assert asset.review_refs is None


def test_review_event_types_registered(db):
    from app.services.workspace_event import EVENT_TYPES, write_workspace_event

    expected = {"review.asset_updated", "review.policy_updated"}
    assert expected <= EVENT_TYPES

    ev = write_workspace_event(
        db,
        "review.asset_updated",
        project_id="prj_d0",
        payload={
            "project_id": "prj_d0",
            "asset_id": "ast_d0",
            "asset_type": "character",
            "version": 1,
            "review_status": "approved",
            "reviewer": "user",
        },
    )
    ev2 = write_workspace_event(
        db,
        "review.policy_updated",
        project_id="prj_d0",
        payload={"project_id": "prj_d0", "asset_review": True, "keyframe_review": True},
    )
    db.commit()
    assert ev.event_type == "review.asset_updated"
    assert ev.payload["asset_id"] == "ast_d0"
    assert ev2.payload["asset_review"] is True


def test_review_event_names_fit_column(db):
    """event_type 列是 String(48)，名字不得超长。"""
    from app.services.workspace_event import EVENT_TYPES

    too_long = [t for t in EVENT_TYPES if len(t) > 48]
    assert not too_long, f"事件名超出列宽：{too_long}"
