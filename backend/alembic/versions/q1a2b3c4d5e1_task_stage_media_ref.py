"""task_stage 增加媒体任务引用（ref_type / ref_id）

媒体对话 MC3（计划 §5.1 / P9）：音乐与 MV 任务不是 Job，TaskStage 只能通过
媒体任务 ID 关联。两个列均可空，短剧阶段仍走 job_id。

Revision ID: q1a2b3c4d5e1
Revises: p1a2b3c4d5e0
Create Date: 2026-12-08
"""
import sqlalchemy as sa
from alembic import op

revision = "q1a2b3c4d5e1"
down_revision = "p1a2b3c4d5e0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("task_stage", sa.Column("ref_type", sa.String(32), nullable=True))
    op.add_column("task_stage", sa.Column("ref_id", sa.String(32), nullable=True))
    op.create_index(
        "ix_task_stage_ref", "task_stage", ["ref_type", "ref_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_task_stage_ref", table_name="task_stage")
    op.drop_column("task_stage", "ref_id")
    op.drop_column("task_stage", "ref_type")
