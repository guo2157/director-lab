"""超预算单集自动拆分的溯源结构

背景：单集正文超出模型输入预算时，用户可以确认「自动拆成多集」。拆分只能在
段落/场次边界断开，边界处的空白会被规整，逐集拼回不再逐字节一致。若只留下
各集正文，「用户最初提交的那一整段原文」就丢失了，违背「用户原文是唯一事实
来源」。

本迁移补两件事：
1. `series_script_splits`：一次拆分的批次记录，原样保存整段原文与摘要；
2. `series_episodes.split_id / split_index`：每集属于哪一批、是第几段，
   用于回溯「这几集是从哪次提交拆出来的」。

幂等：全新库与已手工建过列的库都能执行，缺什么补什么。

Revision ID: y1a2b3c4d5e9
Revises: x1a2b3c4d5e8
Create Date: 2026-12-15
"""
import sqlalchemy as sa
from alembic import op

revision = "y1a2b3c4d5e9"
down_revision = "x1a2b3c4d5e8"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    conn = op.get_bind()
    return {row[1] for row in conn.execute(sa.text(f"PRAGMA table_info({table})"))}


def _indexes(table: str) -> set[str]:
    conn = op.get_bind()
    return {row[1] for row in conn.execute(sa.text(f"PRAGMA index_list({table})"))}


def _has_table(table: str) -> bool:
    conn = op.get_bind()
    return sa.inspect(conn).has_table(table)


def upgrade() -> None:
    # --- 拆分批次表：整段原文留存 ---
    if not _has_table("series_script_splits"):
        op.create_table(
            "series_script_splits",
            sa.Column("id", sa.String(length=32), primary_key=True),
            sa.Column(
                "series_id",
                sa.String(length=32),
                sa.ForeignKey("series.id"),
                nullable=False,
            ),
            sa.Column("start_episode_number", sa.Integer(), nullable=False),
            sa.Column("end_episode_number", sa.Integer(), nullable=False),
            sa.Column("segment_count", sa.Integer(), nullable=False),
            sa.Column("source_text", sa.Text(), nullable=False),
            sa.Column("source_content_hash", sa.String(length=64), nullable=False),
            sa.Column("source_chars", sa.Integer(), nullable=False),
            sa.Column("estimated_tokens", sa.Integer(), nullable=True),
            sa.Column("budget_tokens", sa.Integer(), nullable=True),
            sa.Column("client_request_id", sa.String(length=64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("created_by", sa.String(length=64), nullable=True),
        )
    if "ix_series_script_splits_series" not in _indexes("series_script_splits"):
        op.create_index(
            "ix_series_script_splits_series",
            "series_script_splits",
            ["series_id", "created_at"],
            unique=False,
        )

    # --- 剧集到拆分批次的溯源列 ---
    episode_cols = _columns("series_episodes")
    if "split_id" not in episode_cols:
        op.add_column(
            "series_episodes", sa.Column("split_id", sa.String(length=32), nullable=True)
        )
    if "split_index" not in episode_cols:
        op.add_column(
            "series_episodes", sa.Column("split_index", sa.Integer(), nullable=True)
        )
    if "ix_series_episodes_split" not in _indexes("series_episodes"):
        op.create_index(
            "ix_series_episodes_split",
            "series_episodes",
            ["split_id"],
            unique=False,
        )


def downgrade() -> None:
    """回滚只删索引与批次表，保留 `split_id / split_index` 两列。

    删列在 SQLite 下必须重建 `series_episodes`，而该表被 `series_script_versions`
    外键引用；alembic 的 env.py 在事务内执行迁移，事务中的 `PRAGMA foreign_keys`
    不生效，重建必然 `FOREIGN KEY constraint failed`。两列均可空、不参与任何约束，
    保留不影响旧代码，故按仓库既有「补修不回滚」惯例处理。
    """
    if "ix_series_episodes_split" in _indexes("series_episodes"):
        op.drop_index("ix_series_episodes_split", table_name="series_episodes")

    if _has_table("series_script_splits"):
        if "ix_series_script_splits_series" in _indexes("series_script_splits"):
            op.drop_index("ix_series_script_splits_series", table_name="series_script_splits")
        op.drop_table("series_script_splits")
