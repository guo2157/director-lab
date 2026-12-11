"""agent_message 增加 client_msg_id（请求幂等键）

FX3：一次 /chat 会串起意图识别、摘要压缩、主回复三次 LLM 调用（最长数分钟），
前端 180 秒超时后重试会把同一个生成/审批申请执行两次。前端每条请求生成一个
UUID 作为 client_msg_id，后端据此识别重试：
- 已有同一 client_msg_id 的 user 消息且有对应回复 → 直接返回原消息对；
- 只有 user 消息、回复还没落库 → 409 chat_in_progress；
- 没有该 client_msg_id → 正常处理。

Revision ID: r1a2b3c4d5e2
Revises: q1a2b3c4d5e1
Create Date: 2026-12-11
"""
import sqlalchemy as sa
from alembic import op

revision = "r1a2b3c4d5e2"
down_revision = "q1a2b3c4d5e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_message", sa.Column("client_msg_id", sa.String(64), nullable=True)
    )
    op.create_index(
        "ix_agent_message_client_msg",
        "agent_message",
        ["session_id", "client_msg_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_agent_message_client_msg", table_name="agent_message")
    op.drop_column("agent_message", "client_msg_id")
