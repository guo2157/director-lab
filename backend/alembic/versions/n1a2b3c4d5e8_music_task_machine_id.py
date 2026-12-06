"""music_task 增加 machine_id（机器级历史隔离）

Revision ID: n1a2b3c4d5e8
Revises: m1a2b3c4d5e7
Create Date: 2026-12-06

旧行 machine_id 保留 NULL，由应用启动时回填为当前机器 ID（幂等、分批）。
"""
import sqlalchemy as sa
from alembic import op

revision = "n1a2b3c4d5e8"
down_revision = "m1a2b3c4d5e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("music_task", sa.Column("machine_id", sa.String(length=32), nullable=True))
    op.create_index("ix_music_task_machine_id", "music_task", ["machine_id"])


def downgrade() -> None:
    op.drop_index("ix_music_task_machine_id", table_name="music_task")
    op.drop_column("music_task", "machine_id")
