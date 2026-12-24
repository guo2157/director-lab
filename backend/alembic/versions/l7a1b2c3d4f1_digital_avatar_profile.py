"""数字人档案库表（digital_avatar_profile）

Revision ID: l7a1b2c3d4f1
Revises: k6a1b2c3d4f0
"""
import sqlalchemy as sa
from alembic import op

revision = "l7a1b2c3d4f1"
down_revision = "k6a1b2c3d4f0"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if _has_table("digital_avatar_profile"):
        return
    op.create_table(
        "digital_avatar_profile",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("machine_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("composite_path", sa.String(512), nullable=True),
        sa.Column("portrait_path", sa.String(512), nullable=True),
        sa.Column("default_scene_path", sa.String(512), nullable=True),
        sa.Column("voice_library_id", sa.String(32), nullable=True),
        sa.Column("visual_prompt", sa.Text(), nullable=False, server_default=""),
        sa.Column("engine", sa.String(32), nullable=False, server_default="qwen_image"),
        sa.Column("engine_metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("status", sa.String(16), nullable=False, server_default="ready"),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("archived", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_digital_avatar_profile_machine_id", "digital_avatar_profile", ["machine_id"]
    )
    op.create_index("ix_digital_avatar_profile_status", "digital_avatar_profile", ["status"])


def downgrade() -> None:
    if not _has_table("digital_avatar_profile"):
        return
    op.drop_index("ix_digital_avatar_profile_status", table_name="digital_avatar_profile")
    op.drop_index("ix_digital_avatar_profile_machine_id", table_name="digital_avatar_profile")
    op.drop_table("digital_avatar_profile")
