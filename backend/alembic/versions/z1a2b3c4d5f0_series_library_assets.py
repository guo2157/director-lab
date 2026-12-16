"""系列公共素材库（人工收录的图片快照）

连续集简化：系列层不再做剧本分析/世界观/资产匹配，只保留「人工把某一集的
角色/场景/道具收录为可复用素材」。本迁移建立 `series_library_assets`，一条
记录自带一张系列私有图片副本，后续集解析完成后按同名复制引入。

旧表（series_assets / series_asset_variants / series_asset_proposals /
episode_asset_refs）保留不动，不做数据回填。

Revision ID: z1a2b3c4d5f0
Revises: y1a2b3c4d5e9
Create Date: 2026-12-15
"""
import sqlalchemy as sa
from alembic import op

revision = "z1a2b3c4d5f0"
down_revision = "y1a2b3c4d5e9"
branch_labels = None
depends_on = None


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def upgrade() -> None:
    if _has_table("series_library_assets"):
        return
    op.create_table(
        "series_library_assets",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column(
            "series_id",
            sa.String(length=32),
            sa.ForeignKey("series.id"),
            nullable=False,
        ),
        sa.Column("asset_type", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("normalized_name", sa.String(length=200), nullable=False),
        sa.Column("file_path", sa.String(length=500), nullable=False),
        sa.Column("thumb_path", sa.String(length=500), nullable=True),
        sa.Column("source_episode_id", sa.String(length=32), nullable=True),
        sa.Column("source_asset_id", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "series_id",
            "asset_type",
            "normalized_name",
            name="uq_series_library_series_type_name",
        ),
    )
    op.create_index(
        "ix_series_library_list",
        "series_library_assets",
        ["series_id", "asset_type"],
        unique=False,
    )


def downgrade() -> None:
    if not _has_table("series_library_assets"):
        return
    op.drop_index("ix_series_library_list", table_name="series_library_assets")
    op.drop_table("series_library_assets")
