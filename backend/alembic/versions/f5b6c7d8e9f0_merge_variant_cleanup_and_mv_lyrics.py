"""合并迁移分支：造型图片数据清理 + MV 任务歌词字段

Revision ID: f5b6c7d8e9f0
Revises: f4a5b6c7d8e9, 9c8b7a6f5e4d
Create Date: 2026-12-18
"""
from alembic import op

revision = "f5b6c7d8e9f0"
down_revision = ("f4a5b6c7d8e9", "9c8b7a6f5e4d")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
