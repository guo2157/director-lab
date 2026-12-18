"""系列公共资产库角色音色快照

连续集公共资产库的「角色」条目增加音色绑定（系统音色库 ID、speaker id、显示名）。
新集解析确认后引入同名角色时，若本集角色尚无 VoiceProfile 则继承为已确认音色；
修改/清除公共库音色不追溯已引入的集。

Revision ID: a8d3c1e5b7f2
Revises: f5b6c7d8e9f0
Create Date: 2026-12-18
"""
import sqlalchemy as sa
from alembic import op

revision = "a8d3c1e5b7f2"
down_revision = "f5b6c7d8e9f0"
branch_labels = None
depends_on = None

TABLE = "series_library_assets"
COLUMNS = (
    ("voice_library_id", sa.String(length=32)),
    ("voice_id", sa.String(length=64)),
    ("voice_name", sa.String(length=100)),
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
