"""P3 实体表：章节提取结果快照、全书梗概、实体合并候选表

实现细节补充（计划 §5 未列出，见 DECISIONS AG-126）：
- `series_episodes.entity_extraction`：逐章提取原始结果，供合并与撤销复用；
- `series.book_summary`：实体表确认后 map-reduce 生成的全书梗概；
- `series_entity_merge_candidates`：精确合并记录 + 待确认候选对，含撤销快照。

Revision ID: b0c1d2e3f4a5
Revises: a0b1c2d3e4f5
Create Date: 2026-12-16
"""
import sqlalchemy as sa
from alembic import op

revision = "b0c1d2e3f4a5"
down_revision = "a0b1c2d3e4f5"
branch_labels = None
depends_on = None


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def upgrade() -> None:
    if "book_summary" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("series")}:
        with op.batch_alter_table("series") as batch:
            batch.add_column(sa.Column("book_summary", sa.Text(), nullable=True))

    if "entity_extraction" not in {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("series_episodes")
    }:
        with op.batch_alter_table("series_episodes") as batch:
            batch.add_column(sa.Column("entity_extraction", sa.JSON(), nullable=True))

    if not _has_table("series_entity_merge_candidates"):
        op.create_table(
            "series_entity_merge_candidates",
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column(
                "series_id", sa.String(length=32), sa.ForeignKey("series.id"), nullable=False
            ),
            sa.Column(
                "entity_a_id",
                sa.String(length=32),
                sa.ForeignKey("series_assets.id"),
                nullable=False,
            ),
            sa.Column(
                "entity_b_id",
                sa.String(length=32),
                sa.ForeignKey("series_assets.id"),
                nullable=False,
            ),
            sa.Column("kind", sa.String(length=16), nullable=False, server_default="candidate"),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
            sa.Column("verdict", sa.String(length=16), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("snapshot", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "series_id", "entity_a_id", "entity_b_id", "kind",
                name="uq_series_entity_merge_pair",
            ),
        )
        op.create_index(
            "ix_series_entity_merge_series_status",
            "series_entity_merge_candidates",
            ["series_id", "status"],
        )


def downgrade() -> None:
    if _has_table("series_entity_merge_candidates"):
        op.drop_index(
            "ix_series_entity_merge_series_status",
            table_name="series_entity_merge_candidates",
        )
        op.drop_table("series_entity_merge_candidates")

    is_sqlite = op.get_bind().dialect.name == "sqlite"
    for table, col in (
        ("series_episodes", "entity_extraction"),
        ("series", "book_summary"),
    ):
        if col in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}:
            if is_sqlite:
                op.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN {col}"))
            else:
                with op.batch_alter_table(table) as batch:
                    batch.drop_column(col)
