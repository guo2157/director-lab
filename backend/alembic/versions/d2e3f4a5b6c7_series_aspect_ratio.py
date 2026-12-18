"""系列字段调整：移除目标受众，新增画幅比

- series.target_audience 下线（表单与上下文构建均不再使用）。
- series 新增 aspect_ratio（9:16/16:9/1:1，默认 16:9），新建剧集工作空间时继承。

SQLite ≥ 3.35 支持原生 ADD/DROP COLUMN，无需 batch 重建表，规避子表外键引用问题。
本迁移按幂等编写：字段已存在/已删除时跳过。

Revision ID: d2e3f4a5b6c7
Revises: c0d1e2f3a4b5
Create Date: 2026-12-17
"""
import sqlalchemy as sa
from alembic import op

revision = "d2e3f4a5b6c7"
down_revision = "c0d1e2f3a4b5"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    cols = _columns("series")
    if "aspect_ratio" not in cols:
        op.execute(
            "ALTER TABLE series ADD COLUMN aspect_ratio VARCHAR(8) NOT NULL DEFAULT '16:9'"
        )
    if "target_audience" in cols:
        op.execute("ALTER TABLE series DROP COLUMN target_audience")


def downgrade() -> None:
    cols = _columns("series")
    if "target_audience" not in cols:
        op.execute("ALTER TABLE series ADD COLUMN target_audience VARCHAR(64)")
    if "aspect_ratio" in cols:
        op.execute("ALTER TABLE series DROP COLUMN aspect_ratio")
