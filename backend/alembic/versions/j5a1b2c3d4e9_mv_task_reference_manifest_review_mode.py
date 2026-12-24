"""数字人口播参考图角色清单 / 审核方式

Revision ID: j5a1b2c3d4e9
Revises: i3a1b4c5d6e8

给 mv_task 增加三列（全部可空默认，不触碰历史数据）：
- reference_manifest：参考图角色清单 JSON（旧任务为空 → 读取时按张数推断 legacy 语义）
- input_schema_version：legacy / roles
- review_mode：数字人母版审核方式 manual / auto（历史任务默认 auto，行为不变）

幂等：SQLite 下重复执行不报错（列已存在则跳过），downgrade 列不存在也跳过。
"""
import sqlalchemy as sa

from alembic import op

revision = "j5a1b2c3d4e9"
down_revision = "i3a1b4c5d6e8"
branch_labels = None
depends_on = None

COLUMNS = (
    sa.Column("reference_manifest", sa.Text(), nullable=False, server_default="[]"),
    sa.Column("input_schema_version", sa.String(16), nullable=False, server_default="legacy"),
    sa.Column("review_mode", sa.String(16), nullable=False, server_default="auto"),
)


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    return column in {col["name"] for col in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("mv_task"):
        # 全新库由应用 create_all 建表（含新列），这里无事可做
        return
    missing = [col for col in COLUMNS if not _has_column("mv_task", col.name)]
    if not missing:
        return
    with op.batch_alter_table("mv_task") as batch:
        for col in missing:
            batch.add_column(sa.Column(col.name, col.type, nullable=col.nullable, server_default=col.server_default))


def downgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("mv_task"):
        return
    present = [col.name for col in COLUMNS if _has_column("mv_task", col.name)]
    if not present:
        return
    with op.batch_alter_table("mv_task") as batch:
        for name in present:
            batch.drop_column(name)
