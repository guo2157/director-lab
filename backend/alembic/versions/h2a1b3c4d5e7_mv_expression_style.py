"""口播表情控制

Revision ID: h2a1b3c4d5e7
Revises: g2a1b3c4d5e6
"""
import sqlalchemy as sa
from alembic import op

revision = "h2a1b3c4d5e7"
down_revision = "g2a1b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mv_task", sa.Column("expression_style", sa.String(32), nullable=False, server_default="natural"))


def downgrade() -> None:
    op.drop_column("mv_task", "expression_style")
