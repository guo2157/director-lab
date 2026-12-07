"""mv task keyframe regenerate count（关键帧整体重生成次数）

Revision ID: p1a2b3c4d5e0
Revises: o1a2b3c4d5e9
Create Date: 2026-12-07
"""

import sqlalchemy as sa
from alembic import op

revision = "p1a2b3c4d5e0"
down_revision = "o1a2b3c4d5e9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "mv_task",
        sa.Column(
            "keyframe_regenerate_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("mv_task", "keyframe_regenerate_count")
