"""连续集小说前置层：章节字段、导入批次、过程稿、文字实体表字段

背景（docs/series-novel/implementation-plan.md §5）：
- `series_episodes` 直接挂章节字段（不建章节表）；
- 新增 `series_import_batches`（原文落文件）与 `series_script_drafts`（每轮过程稿）；
- `series_assets.asset_id` 改为可空，承载「只有文字、还没出图」的实体；
  新增 appearance / entity_status / source_chapters / approved_asset_version；
- `series` 增加系列级目标值与并发；
- 回填：已有剧集 `source_kind=legacy_script` / `generation_status=confirmed`（豁免分析关口），
  已有 `series_assets` 记录（有图）视为已审核 confirmed。

Revision ID: a0b1c2d3e4f5
Revises: z1a2b3c4d5f0
Create Date: 2026-12-16
"""
import sqlalchemy as sa
from alembic import op

revision = "a0b1c2d3e4f5"
down_revision = "z1a2b3c4d5f0"
branch_labels = None
depends_on = None


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def upgrade() -> None:
    # ---- 1. series：系列级目标值与文本并发 ----
    with op.batch_alter_table("series") as batch:
        batch.add_column(
            sa.Column("target_episode_seconds", sa.Integer(), nullable=False, server_default="120")
        )
        batch.add_column(
            sa.Column("target_shots_min", sa.Integer(), nullable=False, server_default="20")
        )
        batch.add_column(
            sa.Column("target_shots_max", sa.Integer(), nullable=False, server_default="30")
        )
        batch.add_column(sa.Column("gen_concurrency", sa.Integer(), nullable=True))

    # ---- 2. series_episodes：章节字段与生成状态 ----
    with op.batch_alter_table("series_episodes") as batch:
        batch.add_column(sa.Column("chapter_title", sa.String(length=200), nullable=True))
        batch.add_column(sa.Column("chapter_text", sa.Text(), nullable=True))
        batch.add_column(sa.Column("chapter_hash", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("chapter_summary", sa.Text(), nullable=True))
        batch.add_column(
            sa.Column(
                "source_kind", sa.String(length=16), nullable=False, server_default="legacy_script"
            )
        )
        batch.add_column(sa.Column("content_kind", sa.String(length=16), nullable=True))
        batch.add_column(
            sa.Column(
                "generation_status",
                sa.String(length=24),
                nullable=False,
                server_default="not_started",
            )
        )
        batch.add_column(
            sa.Column("generation_round", sa.Integer(), nullable=False, server_default="0")
        )
        batch.add_column(sa.Column("generation_report", sa.JSON(), nullable=True))
        batch.add_column(
            sa.Column("is_stale", sa.Boolean(), nullable=False, server_default="0")
        )
        batch.add_column(sa.Column("stale_reason", sa.String(length=200), nullable=True))
        batch.add_column(sa.Column("import_batch_id", sa.String(length=32), nullable=True))

    # 已有剧集（改造前的数据）豁免分析关口：视为已确认的 legacy_script
    op.execute(
        "UPDATE series_episodes SET source_kind = 'legacy_script', "
        "generation_status = 'confirmed'"
    )

    # ---- 3. series_import_batches ----
    if not _has_table("series_import_batches"):
        op.create_table(
            "series_import_batches",
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column(
                "series_id", sa.String(length=32), sa.ForeignKey("series.id"), nullable=False
            ),
            sa.Column("filename", sa.String(length=255), nullable=True),
            sa.Column("raw_text_path", sa.String(length=500), nullable=True),
            sa.Column("encoding", sa.String(length=32), nullable=True),
            sa.Column("split_rule", sa.String(length=32), nullable=True),
            sa.Column("chapter_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column(
                "status", sa.String(length=24), nullable=False, server_default="imported"
            ),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_series_import_batches_series",
            "series_import_batches",
            ["series_id", "created_at"],
        )

    # ---- 4. series_script_drafts ----
    if not _has_table("series_script_drafts"):
        op.create_table(
            "series_script_drafts",
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column(
                "episode_id",
                sa.String(length=32),
                sa.ForeignKey("series_episodes.id"),
                nullable=False,
            ),
            sa.Column("round", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("kind", sa.String(length=16), nullable=False, server_default="normalize"),
            sa.Column("content", sa.Text(), nullable=True),
            sa.Column("content_hash", sa.String(length=64), nullable=True),
            sa.Column("check_report", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_series_script_drafts_episode",
            "series_script_drafts",
            ["episode_id", "round"],
        )

    # ---- 5. series_assets：asset_id 可空 + 文字实体字段 ----
    # SQLite 下修改列可空会重建整表；该表被 series_asset_variants 等外键引用，
    # 有数据时在 foreign_keys=ON 下 DROP TABLE 会报 FOREIGN KEY constraint failed。
    # PRAGMA foreign_keys 必须在事务外切换（与 downgrade 同一处理）。
    with op.get_context().autocommit_block():
        op.execute("PRAGMA foreign_keys=OFF")
    try:
        with op.batch_alter_table("series_assets") as batch:
            batch.alter_column(
                "asset_id", existing_type=sa.String(length=32), nullable=True
            )
            batch.add_column(sa.Column("appearance", sa.Text(), nullable=True))
            batch.add_column(
                sa.Column(
                    "entity_status",
                    sa.String(length=16),
                    nullable=False,
                    server_default="draft",
                )
            )
            batch.add_column(sa.Column("source_chapters", sa.JSON(), nullable=True))
            batch.add_column(sa.Column("approved_asset_version", sa.Integer(), nullable=True))
    finally:
        with op.get_context().autocommit_block():
            op.execute("PRAGMA foreign_keys=ON")

    # 历史有图身份视为已审核确认
    op.execute(
        "UPDATE series_assets SET entity_status = 'confirmed', "
        "approved_asset_version = COALESCE(approved_asset_version, "
        "canonical_asset_version, 1) WHERE asset_id IS NOT NULL"
    )
    # 文字实体（无 asset_id）在系列内按类型 + 标准名唯一（SQLite 支持部分唯一索引）
    op.create_index(
        "uq_series_assets_text_identity",
        "series_assets",
        ["series_id", "asset_type", "canonical_name"],
        unique=True,
        sqlite_where=sa.text("asset_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_series_assets_text_identity", table_name="series_assets")
    # 文字实体（无 asset_id）无法满足降级后的 NOT NULL 约束：特性移除时一并清理
    op.execute("DELETE FROM series_assets WHERE asset_id IS NULL")

    if _has_table("series_script_drafts"):
        op.drop_index("ix_series_script_drafts_episode", table_name="series_script_drafts")
        op.drop_table("series_script_drafts")

    if _has_table("series_import_batches"):
        op.drop_index("ix_series_import_batches_series", table_name="series_import_batches")
        op.drop_table("series_import_batches")

    # SQLite 下 batch_alter_table 删列要重建整表；被外键引用的表在有数据时必然
    # FOREIGN KEY constraint failed。SQLite 3.35+ 原生支持 DROP COLUMN，直接删列
    # 不重建表；仅在需要恢复 NOT NULL 约束的 series_assets.asset_id 上关闭外键检查。
    is_sqlite = op.get_bind().dialect.name == "sqlite"
    if is_sqlite:
        for col in (
            "approved_asset_version",
            "source_chapters",
            "entity_status",
            "appearance",
        ):
            op.execute(sa.text(f"ALTER TABLE series_assets DROP COLUMN {col}"))
        for col in (
            "import_batch_id",
            "stale_reason",
            "is_stale",
            "generation_report",
            "generation_round",
            "generation_status",
            "content_kind",
            "source_kind",
            "chapter_summary",
            "chapter_hash",
            "chapter_text",
            "chapter_title",
        ):
            op.execute(sa.text(f"ALTER TABLE series_episodes DROP COLUMN {col}"))
        for col in (
            "gen_concurrency",
            "target_shots_max",
            "target_shots_min",
            "target_episode_seconds",
        ):
            op.execute(sa.text(f"ALTER TABLE series DROP COLUMN {col}"))

        # 外键检查只能在事务外切换：用 autocommit_block 提交后再关/开
        with op.get_context().autocommit_block():
            op.execute("PRAGMA foreign_keys=OFF")
        try:
            with op.batch_alter_table("series_assets") as batch:
                batch.alter_column(
                    "asset_id", existing_type=sa.String(length=32), nullable=False
                )
        finally:
            with op.get_context().autocommit_block():
                op.execute("PRAGMA foreign_keys=ON")
        return

    with op.batch_alter_table("series_assets") as batch:
        batch.drop_column("approved_asset_version")
        batch.drop_column("source_chapters")
        batch.drop_column("entity_status")
        batch.drop_column("appearance")
        batch.alter_column(
            "asset_id", existing_type=sa.String(length=32), nullable=False
        )

    with op.batch_alter_table("series_episodes") as batch:
        batch.drop_column("import_batch_id")
        batch.drop_column("stale_reason")
        batch.drop_column("is_stale")
        batch.drop_column("generation_report")
        batch.drop_column("generation_round")
        batch.drop_column("generation_status")
        batch.drop_column("content_kind")
        batch.drop_column("source_kind")
        batch.drop_column("chapter_summary")
        batch.drop_column("chapter_hash")
        batch.drop_column("chapter_text")
        batch.drop_column("chapter_title")

    with op.batch_alter_table("series") as batch:
        batch.drop_column("gen_concurrency")
        batch.drop_column("target_shots_max")
        batch.drop_column("target_shots_min")
        batch.drop_column("target_episode_seconds")
