"""music task（音乐小工具 V1：独立任务表）

Revision ID: l1a2b3c4d5e6
Revises: k1a2b3c4d5e6
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "l1a2b3c4d5e6"
down_revision = "k1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "music_task",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("session_id", sa.String(length=32), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("lyrics", sa.Text(), nullable=False),
        sa.Column("caption", sa.Text(), nullable=False),
        sa.Column("style", sa.String(length=64), nullable=False),
        sa.Column("mood", sa.String(length=64), nullable=False),
        sa.Column("vocal_gender", sa.String(length=32), nullable=False),
        sa.Column("free_text", sa.Text(), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=False),
        sa.Column("seed", sa.Integer(), nullable=False),
        sa.Column("tiled_decode", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("progress", sa.Float(), nullable=False),
        sa.Column("prompt_id", sa.String(length=64), nullable=True),
        sa.Column("instance_url", sa.String(length=256), nullable=True),
        sa.Column("audio_path", sa.String(length=512), nullable=True),
        sa.Column("waveform_path", sa.String(length=512), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_music_task_session_id", "music_task", ["session_id"])
    op.create_index("ix_music_task_fingerprint", "music_task", ["fingerprint"])
    op.create_index("ix_music_task_status", "music_task", ["status"])


def downgrade() -> None:
    op.drop_index("ix_music_task_status", table_name="music_task")
    op.drop_index("ix_music_task_fingerprint", table_name="music_task")
    op.drop_index("ix_music_task_session_id", table_name="music_task")
    op.drop_table("music_task")
