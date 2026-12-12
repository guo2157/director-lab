"""mv_task 增加引用音乐来源字段

Revision ID: r1a2b3c4d5e2
Revises: q1a2b3c4d5e1
Create Date: 2026-12-12
"""
from alembic import op
import sqlalchemy as sa

revision = "r1a2b3c4d5e2"
down_revision = "q1a2b3c4d5e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mv_task", sa.Column("music_task_id", sa.String(32), nullable=True))
    op.add_column("mv_task", sa.Column("music_title", sa.String(128), nullable=True))
    op.create_index("ix_mv_task_music_task_id", "mv_task", ["music_task_id"])


def downgrade() -> None:
    op.drop_index("ix_mv_task_music_task_id", table_name="mv_task")
    op.drop_column("mv_task", "music_title")
    op.drop_column("mv_task", "music_task_id")
