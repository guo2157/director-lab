"""口播表情控制

Revision ID: h2a1b3c4d5e7
Revises: g2a1b3c4d5e6

注意：上游 g2a1b3c4d5e6 已经把同名列 `mv_task.expression_style` 加上，
本迁移必须幂等（列已存在则跳过），否则 upgrade 以 duplicate column name 失败、
整个 head 卡在 g2（2026-12-23 实测）。upgrade 跳过时 downgrade 也不该删列 ——
那是 g2 的列，g2 的 downgrade 自己会删。
"""
import sqlalchemy as sa
from alembic import op

revision = "h2a1b3c4d5e7"
down_revision = "g2a1b3c4d5e6"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    return column in {col["name"] for col in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    if not _has_column("mv_task", "expression_style"):
        op.add_column("mv_task", sa.Column("expression_style", sa.String(32), nullable=False, server_default="natural"))


def downgrade() -> None:
    # 本迁移在 g2 之后通常不新增任何列（幂等跳过），不做删除，交给 g2 的 downgrade
    pass
