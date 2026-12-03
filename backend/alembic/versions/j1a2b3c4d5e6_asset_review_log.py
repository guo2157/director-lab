"""资产审核历史表

Revision ID: j1a2b3c4d5e6
Revises: i2b3c4d5e6f7
Create Date: 2026-12-02

背景：审核结论直接覆盖在 asset 行上，旧轮次的 reviewer/comment/时间不可回溯。
新增 asset_review_log 只追加记录每次审核动作，asset.review_status 继续作为当前状态缓存。
"""
import sqlalchemy as sa

from alembic import op

revision = "j1a2b3c4d5e6"
down_revision = "i2b3c4d5e6f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "asset_review_log",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column("project_id", sa.String(length=32), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("asset_id", sa.String(length=32), sa.ForeignKey("asset.id"), nullable=False),
        sa.Column("asset_type", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("review_status", sa.String(length=20), nullable=False),
        sa.Column("reviewer", sa.String(length=64), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("review_round", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_arl_asset_created", "asset_review_log", ["asset_id", "created_at"]
    )
    op.create_index(
        "ix_arl_project_created", "asset_review_log", ["project_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_arl_project_created", table_name="asset_review_log")
    op.drop_index("ix_arl_asset_created", table_name="asset_review_log")
    op.drop_table("asset_review_log")
