"""MV 内部形象参考图表（角色定妆图/场景基准图/道具锚定图）

独立于主资产库（Asset/Character/Scene/Prop），仅服务于 MV 关键帧角色一致性。

Revision ID: u1a2b3c4d5e5
Revises: t1a2b3c4d5e4
Create Date: 2026-12-12

注：origin 侧原为 s1a2b3c4d5e3（Revises r1a2b3c4d5e2），与本地 FX4 迁移撞号；
合并时改为接在 t1a2b3c4d5e4 之后。
"""
import sqlalchemy as sa
from alembic import op

revision = "u1a2b3c4d5e5"
down_revision = "t1a2b3c4d5e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mv_asset",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("task_id", sa.String(length=32), nullable=False),
        sa.Column("asset_type", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("image_path", sa.String(length=512), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("prompt_id", sa.String(length=64), nullable=True),
        sa.Column("instance_url", sa.String(length=256), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["mv_task.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_mv_asset_task_id", "mv_asset", ["task_id"])
    op.create_index("ix_mv_asset_status", "mv_asset", ["status"])


def downgrade() -> None:
    op.drop_index("ix_mv_asset_status", table_name="mv_asset")
    op.drop_index("ix_mv_asset_task_id", table_name="mv_asset")
    op.drop_table("mv_asset")
