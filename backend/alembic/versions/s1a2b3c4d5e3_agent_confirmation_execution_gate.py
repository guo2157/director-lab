"""agent_confirmation 增加执行闸口列（executed_at / execution_ref）

FX4：execute_approval 原先在流程工具（合成/导出）与返工工具（重新生成）分支
直接传 approved=True，既不校验审批状态也不记录「已执行」；compose_video / export
这类非幂等工具重复调用会重新合成。
- executed_at：原子认领标记（UPDATE ... WHERE status='approved' AND executed_at IS NULL），
  保证同一审批最多一次实际执行；失败时清空允许重试；
- execution_ref：上次执行结果快照（JSON），重复请求直接回放不再执行。

Revision ID: s1a2b3c4d5e3
Revises: r1a2b3c4d5e2
Create Date: 2026-12-11
"""
import sqlalchemy as sa
from alembic import op

revision = "s1a2b3c4d5e3"
down_revision = "r1a2b3c4d5e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_confirmation", sa.Column("executed_at", sa.DateTime(), nullable=True)
    )
    op.add_column(
        "agent_confirmation", sa.Column("execution_ref", sa.JSON(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("agent_confirmation", "execution_ref")
    op.drop_column("agent_confirmation", "executed_at")
