"""系列公共资产库角色试听音频

- series_library_assets 增加自动生成试听音频路径与试听台词字段

Revision ID: c9f2a4b8e6d1
Revises: b9e4d2f6c8a1
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

revision = "c9f2a4b8e6d1"
down_revision = "b9e4d2f6c8a1"
branch_labels = None
depends_on = None

TABLE = "series_library_assets"
COLUMNS = (
    ("voice_audition_path", sa.String(length=500)),
    ("voice_audition_text", sa.Text()),
)


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(table):
        return False
    return column in {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    for name, col_type in COLUMNS:
        if _has_column(TABLE, name):
            continue
        op.add_column(TABLE, sa.Column(name, col_type, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(TABLE):
        return
    with op.batch_alter_table(TABLE) as batch:
        for name, _ in COLUMNS:
            if _has_column(TABLE, name):
                batch.drop_column(name)
