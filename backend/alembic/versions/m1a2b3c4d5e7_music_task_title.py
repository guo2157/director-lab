"""music task title（歌曲名称）

Revision ID: m1a2b3c4d5e7
Revises: l1a2b3c4d5e6
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "m1a2b3c4d5e7"
down_revision = "l1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "music_task",
        sa.Column("title", sa.String(length=128), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("music_task", "title")
