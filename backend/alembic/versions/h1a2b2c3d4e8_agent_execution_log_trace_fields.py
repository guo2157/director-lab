"""F0 全链路追踪：agent_execution_log 增加 6 个追踪/计量字段
Revision ID: h1a2b2c3d4e8
Revises: a1b2c3d4e5fb
Create Date: 2026-12-01

新增列均 nullable，旧代码在未升级库上仍可运行；升级后旧代码也不会因新列报错。
- trigger: 触发来源（tool_loop / user_chat / review / resume / scheduler）
- job_id: 关联的统一生成任务 ID
- confirmation_id: 关联的确认/审批 ID
- message_id: 触发消息 ID（/chat 消息）
- llm_prompt_tokens / llm_completion_tokens: LLM 调用 token 计量
"""
from alembic import op
import sqlalchemy as sa

revision = "h1a2b2c3d4e8"
down_revision = "d1a2b3c4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("agent_execution_log") as batch:
        batch.add_column(sa.Column("trigger", sa.String(32), nullable=True, comment="触发来源"))
        batch.add_column(sa.Column("job_id", sa.String(64), nullable=True, comment="关联的统一生成任务 ID"))
        batch.add_column(sa.Column("confirmation_id", sa.String(32), nullable=True, comment="关联的确认/审批 ID"))
        batch.add_column(sa.Column("message_id", sa.String(32), nullable=True, comment="触发消息 ID"))
        batch.add_column(sa.Column("llm_prompt_tokens", sa.Integer(), nullable=True, comment="LLM prompt token 数"))
        batch.add_column(sa.Column("llm_completion_tokens", sa.Integer(), nullable=True, comment="LLM completion token 数"))
        batch.create_index("ix_agent_execution_log_job_id", ["job_id"])
        batch.create_index("ix_agent_execution_log_confirmation_id", ["confirmation_id"])
        batch.create_index("ix_agent_execution_log_message_id", ["message_id"])


def downgrade() -> None:
    with op.batch_alter_table("agent_execution_log") as batch:
        batch.drop_index("ix_agent_execution_log_message_id")
        batch.drop_index("ix_agent_execution_log_confirmation_id")
        batch.drop_index("ix_agent_execution_log_job_id")
        batch.drop_column("llm_completion_tokens")
        batch.drop_column("llm_prompt_tokens")
        batch.drop_column("message_id")
        batch.drop_column("confirmation_id")
        batch.drop_column("job_id")
        batch.drop_column("trigger")
