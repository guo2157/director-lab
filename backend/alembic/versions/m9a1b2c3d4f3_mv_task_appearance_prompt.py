"""mv_task 增加数字人外观描述快照（appearance_prompt）

数字人档案的 visual_prompt 在建任务时快照到任务，用于母版融合与分段视频提示词，
后续修改或归档档案不影响历史任务。历史任务默认空串，行为不变。

Revision ID: m9a1b2c3d4f3
Revises: m8a1b2c3d4f2
"""
import sqlalchemy as sa

from alembic import op

revision = "m9a1b2c3d4f3"
down_revision = "m8a1b2c3d4f2"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    return column in {col["name"] for col in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("mv_task"):
        # 全新库由应用 create_all 建表（含新列），这里无事可做
        return
    if _has_column("mv_task", "appearance_prompt"):
        return
    with op.batch_alter_table("mv_task") as batch:
        batch.add_column(
            sa.Column(
                "appearance_prompt", sa.Text(), nullable=False, server_default=""
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("mv_task"):
        return
    if not _has_column("mv_task", "appearance_prompt"):
        return
    with op.batch_alter_table("mv_task") as batch:
        batch.drop_column("appearance_prompt")
