"""数字人口播分镜/字幕表（digital_shot / digital_caption）

Revision ID: m8a1b2c3d4f2
Revises: l7a1b2c3d4f1
"""
import sqlalchemy as sa
from alembic import op

revision = "m8a1b2c3d4f2"
down_revision = "l7a1b2c3d4f1"
branch_labels = None
depends_on = None

TABLES = ("digital_shot", "digital_caption")


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if not _has_table("digital_shot"):
        op.create_table(
            "digital_shot",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("task_id", sa.String(32), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("shot_type", sa.String(16), nullable=False, server_default="presenter"),
            sa.Column("start_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("end_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("script_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("visual_brief", sa.Text(), nullable=False, server_default=""),
            sa.Column("caption_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("asset_requests_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("status", sa.String(16), nullable=False, server_default="planned"),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("prompt_snapshot", sa.Text(), nullable=False, server_default=""),
            sa.Column("provider", sa.String(32), nullable=False, server_default=""),
            sa.Column("workflow_id", sa.String(64), nullable=False, server_default=""),
            sa.Column("image_path", sa.String(512), nullable=True),
            sa.Column("video_path", sa.String(512), nullable=True),
            sa.Column("error_code", sa.String(64), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_digital_shot_task_id", "digital_shot", ["task_id"])
        op.create_index("ix_digital_shot_status", "digital_shot", ["status"])
    if not _has_table("digital_caption"):
        op.create_table(
            "digital_caption",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("task_id", sa.String(32), nullable=False),
            sa.Column("shot_id", sa.String(32), nullable=True),
            sa.Column("start_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("end_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("text", sa.Text(), nullable=False, server_default=""),
            sa.Column("style_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("enabled", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("source", sa.String(16), nullable=False, server_default="estimated"),
            sa.Column("confidence", sa.String(16), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_digital_caption_task_id", "digital_caption", ["task_id"])


def downgrade() -> None:
    if _has_table("digital_caption"):
        op.drop_index("ix_digital_caption_task_id", table_name="digital_caption")
        op.drop_table("digital_caption")
    if _has_table("digital_shot"):
        op.drop_index("ix_digital_shot_status", table_name="digital_shot")
        op.drop_index("ix_digital_shot_task_id", table_name="digital_shot")
        op.drop_table("digital_shot")
