"""MV 任务新增歌词字段：支持按歌词生成分段画面与形象资产

- mv_task 新增 lyrics：音频上传可手填，音乐历史来源自动带入对应音乐歌词。

Revision ID: 9c8b7a6f5e4d
Revises: e3f4a5b6c7d8
Create Date: 2026-12-18
"""
import sqlalchemy as sa
from alembic import op

revision = "9c8b7a6f5e4d"
down_revision = "e3f4a5b6c7d8"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "lyrics" not in _columns("mv_task"):
        op.execute("ALTER TABLE mv_task ADD COLUMN lyrics TEXT NOT NULL DEFAULT ''")


def downgrade() -> None:
    if "lyrics" in _columns("mv_task"):
        op.execute("ALTER TABLE mv_task DROP COLUMN lyrics")
