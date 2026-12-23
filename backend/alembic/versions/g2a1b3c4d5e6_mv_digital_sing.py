"""MV 数字人口播与唱歌任务配置

Revision ID: g2a1b3c4d5e6
Revises: f4a1b2c3d4e5
"""
import sqlalchemy as sa
from alembic import op

revision = "g2a1b3c4d5e6"
down_revision = "f4a1b2c3d4e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mv_task", sa.Column("task_type", sa.String(16), nullable=False, server_default="mv"))
    op.add_column("mv_task", sa.Column("aspect_ratio", sa.String(8), nullable=False, server_default="16:9"))
    op.add_column("mv_task", sa.Column("audio_ref_enabled", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("mv_task", sa.Column("keep_bgm", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("mv_task", sa.Column("singer_image_path", sa.Text(), nullable=True))
    op.add_column("mv_task", sa.Column("expression_style", sa.String(32), nullable=False, server_default="natural"))
    op.add_column("mv_segment", sa.Column("lyric_text", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("mv_segment", "lyric_text")
    op.drop_column("mv_task", "singer_image_path")
    op.drop_column("mv_task", "expression_style")
    op.drop_column("mv_task", "keep_bgm")
    op.drop_column("mv_task", "audio_ref_enabled")
    op.drop_column("mv_task", "aspect_ratio")
    op.drop_column("mv_task", "task_type")
