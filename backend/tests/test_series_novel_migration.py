"""小说前置层迁移验收：双向可跑 + 历史数据回填 + 文字实体（asset_id=NULL）可读写。"""
from datetime import datetime
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from alembic import command

BACKEND_DIR = Path(__file__).resolve().parents[1]
PREV_REVISION = "z1a2b3c4d5f0"
# P1 迁移（a0b1c2d3e4f5）之后还有 P3 / P5 迁移；head 随阶段推进
# 2026-12-21：上一提交新增角色音色迁移 a8d3c1e5b7f2 → … → c9f2a4b8e6d1 后未同步此常量，
# 导致本用例在本任务开始前即已红（head 漂移，与本任务改动无关）；对齐当前 head。
NEW_REVISION = "c9f2a4b8e6d1"

EPISODE_COLUMNS = {
    "chapter_title",
    "chapter_text",
    "chapter_hash",
    "chapter_summary",
    "source_kind",
    "content_kind",
    "generation_status",
    "generation_round",
    "generation_report",
    "is_stale",
    "stale_reason",
    "import_batch_id",
}
ASSET_COLUMNS = {
    "appearance",
    "entity_status",
    "source_chapters",
    "approved_asset_version",
    "is_incremental",
}
SERIES_COLUMNS = {
    "target_episode_seconds",
    "target_shots_min",
    "target_shots_max",
    "gen_concurrency",
    "assets_gate_passed_at",
}


def _script_directory():
    from alembic.script import ScriptDirectory

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return ScriptDirectory.from_config(cfg)


def _config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _columns(db_url: str, table: str) -> dict:
    engine = create_engine(db_url)
    try:
        return {c["name"]: c for c in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _tables(db_url: str) -> set:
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
    db_path = (tmp_path / "series_novel.db").resolve()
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


def test_upgrade_downgrade_and_backfill(tmp_db):
    db_url = tmp_db
    cfg = _config(db_url)
    head = _script_directory().get_current_head()
    assert head == NEW_REVISION

    command.upgrade(cfg, PREV_REVISION)
    assert _version(db_url) == PREV_REVISION
    # 在旧结构里写一条剧集（旧结构不需要新列）
    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO series (id, name, language, status, mainline_id, state_version, "
                    "asset_library_version, created_at, updated_at) "
                    "VALUES ('ser_legacy', '旧系列', 'zh-CN', 'active', 'main', 1, 1, :now, :now)"
                ),
                {"now": "2026-12-01 00:00:00"},
            )
            conn.execute(
                text(
                    "INSERT INTO series_episodes (id, series_id, episode_number, script_status, "
                    "production_status, continuity_status, narrative_status, knowledge_status, "
                    "mainline_id, created_at, updated_at) "
                    "VALUES ('ep_legacy', 'ser_legacy', 1, 'draft', 'not_started', 'not_checked', "
                    "'not_submitted', 'knowledge_not_started', 'main', :now, :now)"
                ),
                {"now": "2026-12-01 00:00:00"},
            )
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    assert _version(db_url) == NEW_REVISION
    assert (
        {
            "series_import_batches",
            "series_script_drafts",
            "series_entity_merge_candidates",
            "series_entity_bindings",
        }
        <= _tables(db_url)
    )
    assert EPISODE_COLUMNS <= set(_columns(db_url, "series_episodes"))
    assert ASSET_COLUMNS <= set(_columns(db_url, "series_assets"))
    assert SERIES_COLUMNS <= set(_columns(db_url, "series"))
    assert _columns(db_url, "series_assets")["asset_id"]["nullable"] is True

    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT source_kind, generation_status, generation_round, is_stale "
                    "FROM series_episodes WHERE id = 'ep_legacy'"
                )
            ).one()
            assert row[0] == "legacy_script"
            assert row[1] == "confirmed"
            assert row[2] == 0
            assert row[3] in (0, False)
    finally:
        engine.dispose()

    # 文字实体（asset_id 为 NULL）可写入并受部分唯一索引保护
    from sqlalchemy.exc import IntegrityError

    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO series_assets (id, series_id, asset_id, created_at, asset_type, "
                    "canonical_name, aliases, lifecycle_status, entity_status, appearance, "
                    "source_chapters) VALUES ('sa_text', 'ser_legacy', NULL, :now, 'character', "
                    "'林动', '[\"小动\"]', 'active', 'draft', '少年，黑衣', '[1]')"
                ),
                {"now": "2026-12-01 00:00:00"},
            )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO series_assets (id, series_id, asset_id, created_at, asset_type, "
                        "canonical_name, aliases, lifecycle_status, entity_status) "
                        "VALUES ('sa_dup', 'ser_legacy', NULL, :now, 'character', '林动', '[]', "
                        "'active', 'draft')"
                    ),
                    {"now": "2026-12-01 00:00:00"},
                )
    finally:
        engine.dispose()

    command.downgrade(cfg, PREV_REVISION)
    assert _version(db_url) == PREV_REVISION
    assert not (
        {
            "series_import_batches",
            "series_script_drafts",
            "series_entity_merge_candidates",
            "series_entity_bindings",
        }
        & _tables(db_url)
    )
    assert not (EPISODE_COLUMNS & set(_columns(db_url, "series_episodes")))
    assert not (ASSET_COLUMNS & set(_columns(db_url, "series_assets")))
    assert not (SERIES_COLUMNS & set(_columns(db_url, "series")))
    assert _columns(db_url, "series_assets")["asset_id"]["nullable"] is False


def test_baseline_gate_backfills_bound_series(tmp_db):
    """存量迁移：有绑定的系列直接标记基线完成，未入库 active 实体转增量 confirmed。"""
    db_url = tmp_db
    cfg = _config(db_url)
    command.upgrade(cfg, "d2e3f4a5b6c7")

    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            for sid in ("ser_bound", "ser_free"):
                conn.execute(
                    text(
                        "INSERT INTO series (id, name, language, status, mainline_id, "
                        "state_version, asset_library_version, created_at, updated_at) "
                        "VALUES (:sid, :name, 'zh-CN', 'active', 'main', 1, 1, :now, :now)"
                    ),
                    {"sid": sid, "name": sid, "now": "2026-12-01 00:00:00"},
                )
            conn.execute(
                text(
                    "INSERT INTO series_episodes (id, series_id, episode_number, script_status, "
                    "production_status, continuity_status, narrative_status, knowledge_status, "
                    "mainline_id, created_at, updated_at) "
                    "VALUES ('ep_bound', 'ser_bound', 1, 'draft', 'not_started', 'not_checked', "
                    "'not_submitted', 'knowledge_not_started', 'main', :now, :now)"
                ),
                {"now": "2026-12-01 00:00:00"},
            )
            conn.execute(
                text(
                    "INSERT INTO series_entity_bindings (id, series_id, episode_id, project_id, "
                    "entity_type, entity_id, entity_name, series_asset_id, skip_generation, "
                    "created_at) VALUES ('seb_1', 'ser_bound', 'ep_bound', 'proj_1', "
                    "'character', 'char_1', '林动', 'sa_base', 1, :now)"
                ),
                {"now": "2026-12-01 00:00:00"},
            )
            rows = [
                # 已审核实体：保持基线
                ("sa_base", "ser_bound", 1, "confirmed"),
                # 未入库 active 实体：转增量 + confirmed
                ("sa_draft", "ser_bound", None, "draft"),
                ("sa_pending", "ser_bound", None, "confirmed"),
                # 无绑定系列：照常走基线门
                ("sa_free", "ser_free", None, "draft"),
            ]
            for row_id, sid, approved, status in rows:
                conn.execute(
                    text(
                        "INSERT INTO series_assets (id, series_id, asset_id, created_at, "
                        "asset_type, canonical_name, aliases, lifecycle_status, entity_status, "
                        "approved_asset_version, source_chapters) "
                        "VALUES (:id, :sid, NULL, :now, 'character', :name, '[]', 'active', "
                        ":status, :approved, '[1]')"
                    ),
                    {
                        "id": row_id,
                        "sid": sid,
                        "now": "2026-12-01 00:00:00",
                        "name": row_id,
                        "status": status,
                        "approved": approved,
                    },
                )
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            boundary = conn.execute(
                text("SELECT assets_gate_passed_at FROM series WHERE id = 'ser_bound'")
            ).scalar()
            free_gate = conn.execute(
                text("SELECT assets_gate_passed_at FROM series WHERE id = 'ser_free'")
            ).scalar()
            assert boundary is not None
            assert free_gate is None

            def asset_row(row_id):
                return conn.execute(
                    text(
                        "SELECT entity_status, is_incremental FROM series_assets WHERE id = :id"
                    ),
                    {"id": row_id},
                ).one()

            base_status, base_inc = asset_row("sa_base")
            assert base_status == "confirmed" and base_inc in (0, False)
            for row_id in ("sa_draft", "sa_pending"):
                status, inc = asset_row(row_id)
                assert status == "confirmed" and inc in (1, True)
            free_status, free_inc = asset_row("sa_free")
            assert free_status == "draft" and free_inc in (0, False)
    finally:
        engine.dispose()


def test_null_asset_id_entity_serializes(tmp_db, monkeypatch):
    """asset_id 为 NULL 的实体能正常序列化并被列出（P1 验收）。"""
    db_url = tmp_db
    command.upgrade(_config(db_url), "head")

    from sqlalchemy.orm import sessionmaker

    from app.core.database import make_engine
    from app.models import Series, SeriesAsset, SeriesEpisode
    from app.services.series import asset_library_service

    engine = make_engine(db_url)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    db = factory()
    try:
        now = datetime(2026, 12, 1)
        series = Series(id="ser_1", name="测试", language="zh-CN", status="active",
                        mainline_id="main", state_version=1, asset_library_version=1,
                        created_at=now, updated_at=now)
        db.add(series)
        db.add(SeriesEpisode(id="ep_1", series_id="ser_1", episode_number=1,
                             script_status="draft", production_status="not_started",
                             continuity_status="not_checked", narrative_status="not_submitted",
                             knowledge_status="knowledge_not_started", mainline_id="main",
                             chapter_title="第一章", chapter_text="林动走进房间。",
                             chapter_hash="h1", source_kind="import", content_kind="novel",
                             generation_status="not_started", generation_round=0, is_stale=False,
                             created_at=now, updated_at=now))
        row = SeriesAsset(id="sa_text", series_id="ser_1", asset_id=None, created_at=now,
                          asset_type="character", canonical_name="林动", aliases=["小动"],
                          lifecycle_status="active", entity_status="draft",
                          appearance="黑衣少年", source_chapters=[1])
        db.add(row)
        db.commit()

        payload = asset_library_service.identity_payload(db, series, row)
        assert payload["series_asset_id"] == "sa_text"
        assert payload["canonical_name"] == "林动"
        assert payload["canonical_asset_id"] is None
        assert payload["entity_status"] == "draft"
        assert payload["appearance"] == "黑衣少年"
        assert payload["source_chapters"] == [1]

        rows = db.query(SeriesAsset).filter(SeriesAsset.asset_id.is_(None)).all()
        assert [r.id for r in rows] == ["sa_text"]
    finally:
        db.close()
        engine.dispose()
