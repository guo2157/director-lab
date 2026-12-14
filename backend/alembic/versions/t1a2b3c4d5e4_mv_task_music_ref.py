"""mv_task 增加引用音乐来源字段

Revision ID: t1a2b3c4d5e4
Revises: s1a2b3c4d5e3
Create Date: 2026-12-12

注：origin 侧原为 r1a2b3c4d5e2（Revises q1a2b3c4d5e1），与本地 FX3 迁移撞号；
合并时改为接在本地链尾 s1a2b3c4d5e3 之后。
"""
from alembic import op
import sqlalchemy as sa

revision = "t1a2b3c4d5e4"
down_revision = "s1a2b3c4d5e3"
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
