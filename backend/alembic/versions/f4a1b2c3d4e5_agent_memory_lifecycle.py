"""Agent 记忆生命周期与检索排序（Phase F F4）

- agent_memory 新增 expires_at / last_used_at / use_count / scope_entity
- status 增加 deleted（软删除）与 candidate（候选经验，F5 写入、确认后生效）

Revision ID: f4a1b2c3d4e5
Revises: c9f2a4b8e6d1
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "f4a1b2c3d4e5"
down_revision = "c9f2a4b8e6d1"
branch_labels = None
depends_on = None

TABLE = "agent_memory"
COLUMNS = (
    ("expires_at", sa.DateTime()),
    ("last_used_at", sa.DateTime()),
    ("use_count", sa.Integer()),
    ("scope_entity", sa.String(length=64)),
)


def _has_table() -> bool:
    bind = op.get_bind()
    return sa.inspect(bind).has_table(TABLE)


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(table):
        return False
    return column in {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    if not _has_table():
        return
    for name, col_type in COLUMNS:
        if _has_column(TABLE, name):
            continue
        op.add_column(TABLE, sa.Column(name, col_type, nullable=True))
    # use_count：新列默认 0（存量记录视为从未使用）；保留 NULL 表示历史未统计，
    # 读取时按 0 处理，故 server_default 只对新行生效。
    if _has_column(TABLE, "use_count"):
        op.execute(
            sa.text("UPDATE agent_memory SET use_count = 0 WHERE use_count IS NULL")
        )


def downgrade() -> None:
    if not _has_table():
        return
    with op.batch_alter_table(TABLE) as batch:
        for name, _ in COLUMNS:
            if _has_column(TABLE, name):
                batch.drop_column(name)
