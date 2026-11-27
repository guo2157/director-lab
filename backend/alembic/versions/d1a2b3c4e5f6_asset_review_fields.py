"""Agent Runtime Phase D D0：资产行上的审核字段

Revision ID: d1a2b3c4e5f6
Revises: a1b2c3d4e5fb
Create Date: 2026-11-27

设计要点：
- 审核结论绑定在资产行上（一行就是一个版本），新版本行的 review_status 为 NULL；
- 全部列可空，未审核就是 NULL，不需要修改分散的资产创建代码；
- 只新增、不修改现有列，全部带 downgrade。
"""
import sqlalchemy as sa

from alembic import op

revision = "d1a2b3c4e5f6"
down_revision = "a1b2c3d4e5fb"
branch_labels = None
depends_on = None

_NEW_COLUMNS = (
    sa.Column("review_status", sa.String(20), nullable=True),
    sa.Column("reviewed_at", sa.DateTime(), nullable=True),
    sa.Column("reviewer", sa.String(64), nullable=True),
    sa.Column("review_comment", sa.Text(), nullable=True),
    sa.Column("review_round", sa.Integer(), nullable=True),
    sa.Column("review_refs", sa.JSON(), nullable=True),
)


def upgrade() -> None:
    with op.batch_alter_table("asset") as batch:
        for column in _NEW_COLUMNS:
            batch.add_column(column)
    op.create_index("ix_asset_review_status", "asset", ["review_status"])


def downgrade() -> None:
    op.drop_index("ix_asset_review_status", table_name="asset")
    with op.batch_alter_table("asset") as batch:
        for column in reversed(_NEW_COLUMNS):
            batch.drop_column(column.name)
