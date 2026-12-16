"""P5：本集项目实体 ↔ 系列实体表绑定表

解析确认后 `bind_series_entities` 写入：记录标准名/别名匹配结果与 `skip_generation`
（已有审核通过图片的实体本集不再出图）。实现细节补充，见 DECISIONS AG-128。

Revision ID: c0d1e2f3a4b5
Revises: b0c1d2e3f4a5
Create Date: 2026-12-16
"""
import sqlalchemy as sa
from alembic import op

revision = "c0d1e2f3a4b5"
down_revision = "b0c1d2e3f4a5"
branch_labels = None
depends_on = None


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def upgrade() -> None:
    if not _has_table("series_entity_bindings"):
        op.create_table(
            "series_entity_bindings",
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column(
                "series_id", sa.String(length=32), sa.ForeignKey("series.id"), nullable=False
            ),
            sa.Column(
                "episode_id",
                sa.String(length=32),
                sa.ForeignKey("series_episodes.id"),
                nullable=False,
            ),
            sa.Column("project_id", sa.String(length=32), nullable=False),
            sa.Column("entity_type", sa.String(length=16), nullable=False),
            sa.Column("entity_id", sa.String(length=32), nullable=False),
            sa.Column("entity_name", sa.String(length=200), nullable=False),
            sa.Column("series_asset_id", sa.String(length=32), nullable=False),
            sa.Column(
                "skip_generation",
                sa.Boolean(),
                nullable=False,
                server_default="0",
            ),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "episode_id", "entity_type", "entity_id", name="uq_series_entity_binding"
            ),
        )
        op.create_index(
            "ix_series_entity_bindings_project",
            "series_entity_bindings",
            ["project_id"],
        )


def downgrade() -> None:
    if _has_table("series_entity_bindings"):
        op.drop_index(
            "ix_series_entity_bindings_project", table_name="series_entity_bindings"
        )
        op.drop_table("series_entity_bindings")
