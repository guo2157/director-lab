"""全局音色库三来源

Revision ID: i3a1b4c5d6e8
Revises: h2a1b3c4d5e7

幂等 + 外键安全：SQLite 下 batch_alter_table('job') 会走「建临时表 → 拷贝 → DROP 原表」
重建 job，job_event / job_input_ref 里有行引用 job 时，PRAGMA foreign_keys=ON 下 DROP 必报
FOREIGN KEY constraint failed（2026-12-24 真库实测）。而 SQLite 非事务 DDL 让 voice_library
的 6 个新列已经落库、alembic_version 却停在 h2，每次重启重跑都在同一步失败。

两层防护：
1. alembic/env.py 的迁移连接不再强制外键（应用运行时 app/core/database.py 仍然 ON）；
2. 本迁移自身幂等：voice_library 的列已存在则跳过、job.project_id 已可空则跳过；
   downgrade 同理，列不存在则跳过、job 里还有 project_id IS NULL 的行则不回缩 NOT NULL。
"""
import sqlalchemy as sa
from alembic import op

revision = "i3a1b4c5d6e8"
down_revision = "h2a1b3c4d5e7"
branch_labels = None
depends_on = None

VOICE_COLUMNS = (
    sa.Column("source_type", sa.String(32), nullable=False, server_default="preset"),
    sa.Column("design_prompt", sa.Text(), nullable=True),
    sa.Column("reference_audio_path", sa.String(500), nullable=True),
    sa.Column("reference_text", sa.Text(), nullable=True),
    sa.Column("reference_duration_ms", sa.Integer(), nullable=True),
    sa.Column("seed", sa.Integer(), nullable=True),
)


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    return column in {col["name"] for col in sa.inspect(bind).get_columns(table)}


def _job_project_id_nullable() -> bool:
    bind = op.get_bind()
    for col in sa.inspect(bind).get_columns("job"):
        if col["name"] == "project_id":
            return bool(col["nullable"])
    return True


def upgrade() -> None:
    for column in VOICE_COLUMNS:
        if not _has_column("voice_library", column.name):
            op.add_column("voice_library", column)
    if not _job_project_id_nullable():
        with op.batch_alter_table("job") as batch:
            batch.alter_column("project_id", existing_type=sa.String(32), nullable=True)


def downgrade() -> None:
    bind = op.get_bind()
    if _job_project_id_nullable():
        nulls = bind.execute(sa.text("SELECT COUNT(*) FROM job WHERE project_id IS NULL")).scalar() or 0
        if nulls == 0:
            with op.batch_alter_table("job") as batch:
                batch.alter_column("project_id", existing_type=sa.String(32), nullable=False)
    for column in reversed(VOICE_COLUMNS):
        if _has_column("voice_library", column.name):
            op.drop_column("voice_library", column.name)
