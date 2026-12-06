"""MV 主任务与分段子任务表（独立于 Job / Workflow / Asset）

Revision ID: o1a2b3c4d5e9
Revises: n1a2b3c4d5e8
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "o1a2b3c4d5e9"
down_revision = "n1a2b3c4d5e8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mv_task",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("machine_id", sa.String(length=32), nullable=False),
        sa.Column("audio_source", sa.String(length=16), nullable=False),
        sa.Column("audio_path", sa.String(length=512), nullable=False),
        sa.Column("audio_hash", sa.String(length=64), nullable=False),
        sa.Column("audio_duration_ms", sa.Integer(), nullable=False),
        sa.Column("audio_size_bytes", sa.Integer(), nullable=False),
        sa.Column("theme", sa.Text(), nullable=False),
        sa.Column("reference_paths", sa.Text(), nullable=False),
        sa.Column("reference_hash", sa.String(length=64), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("progress", sa.Float(), nullable=False),
        sa.Column("segment_count", sa.Integer(), nullable=False),
        sa.Column("segment_seconds", sa.Float(), nullable=False),
        sa.Column("segment_frames", sa.Integer(), nullable=False),
        sa.Column("output_path", sa.String(length=512), nullable=True),
        sa.Column("output_duration_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_mv_task_machine_id", "mv_task", ["machine_id"])
    op.create_index("ix_mv_task_fingerprint", "mv_task", ["fingerprint"])
    op.create_index("ix_mv_task_status", "mv_task", ["status"])

    op.create_table(
        "mv_segment",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("task_id", sa.String(length=32), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column("target_frames", sa.Integer(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("keyframe_path", sa.String(length=512), nullable=True),
        sa.Column("video_path", sa.String(length=512), nullable=True),
        sa.Column("prompt_id", sa.String(length=64), nullable=True),
        sa.Column("instance_url", sa.String(length=256), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["mv_task.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_mv_segment_task_id", "mv_segment", ["task_id"])
    op.create_index("ix_mv_segment_status", "mv_segment", ["status"])


def downgrade() -> None:
    op.drop_index("ix_mv_segment_status", table_name="mv_segment")
    op.drop_index("ix_mv_segment_task_id", table_name="mv_segment")
    op.drop_table("mv_segment")
    op.drop_index("ix_mv_task_status", table_name="mv_task")
    op.drop_index("ix_mv_task_fingerprint", table_name="mv_task")
    op.drop_index("ix_mv_task_machine_id", table_name="mv_task")
    op.drop_table("mv_task")
