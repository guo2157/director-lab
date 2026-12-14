"""补修：agent_message.client_msg_id / agent_confirmation.executed_at、execution_ref

背景（2026-12-14 自测发现）：
真实库 `alembic_version` 已是 head，但 `agent_message.client_msg_id` 与
`agent_confirmation.executed_at / execution_ref` 三列实际不存在。表现为：
- `GET /api/agent/sessions/{id}/messages` → 500 `no such column: agent_message.client_msg_id`
- 审批执行链路 → 500 `no such column: agent_confirmation.executed_at`

成因是历史迁移被 stamp 或迁移链在旧库上没有真正执行到这两条 revision，
版本号已过但列没建。ORM 早已声明这三列，属「版本号 ≠ 结构」的漂移。

做法：在 head 之上追加一条**幂等**补修迁移，缺什么补什么；
全新库上（r1a2b3c4d5e2 / s1a2b3c4d5e3 已建好列）本迁移自动跳过，不重复报错。

Revision ID: x1a2b3c4d5e8
Revises: w1a2b3c4d5e7
Create Date: 2026-12-14
"""
import sqlalchemy as sa
from alembic import op

revision = "x1a2b3c4d5e8"
down_revision = "w1a2b3c4d5e7"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    conn = op.get_bind()
    return {row[1] for row in conn.execute(sa.text(f"PRAGMA table_info({table})"))}


def _indexes(table: str) -> set[str]:
    conn = op.get_bind()
    return {row[1] for row in conn.execute(sa.text(f"PRAGMA index_list({table})"))}


def upgrade() -> None:
    # --- agent_message.client_msg_id（请求幂等键）---
    if "client_msg_id" not in _columns("agent_message"):
        op.add_column(
            "agent_message", sa.Column("client_msg_id", sa.String(length=64), nullable=True)
        )
    if "ix_agent_message_client_msg" not in _indexes("agent_message"):
        op.create_index(
            "ix_agent_message_client_msg",
            "agent_message",
            ["session_id", "client_msg_id"],
            unique=False,
        )

    # --- agent_confirmation 执行闸口列 ---
    confirmation_cols = _columns("agent_confirmation")
    if "executed_at" not in confirmation_cols:
        op.add_column(
            "agent_confirmation", sa.Column("executed_at", sa.DateTime(), nullable=True)
        )
    if "execution_ref" not in confirmation_cols:
        op.add_column(
            "agent_confirmation", sa.Column("execution_ref", sa.JSON(), nullable=True)
        )


def downgrade() -> None:
    # 补修迁移不回滚：这些列属于正式结构，删除会破坏审批幂等与聊天重试
    pass
