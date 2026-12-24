"""数字人口播 TTS 音频任务 / 草稿表（digital_audio_job）

Revision ID: k6a1b2c3d4f0
Revises: j5a1b2c3d4e9

新建表而非改 mv_task：job 状态与草稿生命周期独立于任务，幂等（表已存在则跳过）。
"""
import sqlalchemy as sa

from alembic import op

revision = "k6a1b2c3d4f0"
down_revision = "j5a1b2c3d4e9"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if _has_table("digital_audio_job"):
        return
    op.create_table(
        "digital_audio_job",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("machine_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("stage", sa.String(64), nullable=False, server_default=""),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("request_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("result_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("audio_path", sa.String(512), nullable=True),
        sa.Column("audio_hash", sa.String(64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
        sa.Column("consumed_by_task_id", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_digital_audio_job_machine_id", "digital_audio_job", ["machine_id"])
    op.create_index("ix_digital_audio_job_status", "digital_audio_job", ["status"])


def downgrade() -> None:
    if not _has_table("digital_audio_job"):
        return
    op.drop_index("ix_digital_audio_job_status", table_name="digital_audio_job")
    op.drop_index("ix_digital_audio_job_machine_id", table_name="digital_audio_job")
    op.drop_table("digital_audio_job")
