"""全局音色库三来源

Revision ID: i3a1b4c5d6e8
Revises: h2a1b3c4d5e7
"""
import sqlalchemy as sa
from alembic import op

revision = "i3a1b4c5d6e8"
down_revision = "h2a1b3c4d5e7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("voice_library", sa.Column("source_type", sa.String(32), nullable=False, server_default="preset"))
    op.add_column("voice_library", sa.Column("design_prompt", sa.Text(), nullable=True))
    op.add_column("voice_library", sa.Column("reference_audio_path", sa.String(500), nullable=True))
    op.add_column("voice_library", sa.Column("reference_text", sa.Text(), nullable=True))
    op.add_column("voice_library", sa.Column("reference_duration_ms", sa.Integer(), nullable=True))
    op.add_column("voice_library", sa.Column("seed", sa.Integer(), nullable=True))
    with op.batch_alter_table("job") as batch:
        batch.alter_column("project_id", existing_type=sa.String(32), nullable=True)


def downgrade() -> None:
    with op.batch_alter_table("job") as batch:
        batch.alter_column("project_id", existing_type=sa.String(32), nullable=False)
    op.drop_column("voice_library", "seed")
    op.drop_column("voice_library", "reference_duration_ms")
    op.drop_column("voice_library", "reference_text")
    op.drop_column("voice_library", "reference_audio_path")
    op.drop_column("voice_library", "design_prompt")
    op.drop_column("voice_library", "source_type")
