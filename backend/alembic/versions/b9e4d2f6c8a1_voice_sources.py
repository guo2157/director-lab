"""角色音色三种来源：系统预设 / 参考音频克隆 / 提示词生成

- series_library_assets 保存公共库角色音色快照（模式、语言、生成提示词、种子、参考音频路径）
- voice_profile 补充参考音频文本与固定种子字段，供克隆/提示词生成模式生成与试听使用

Revision ID: b9e4d2f6c8a1
Revises: a8d3c1e5b7f2
Create Date: 2026-12-19
"""
import sqlalchemy as sa
from alembic import op

revision = "b9e4d2f6c8a1"
down_revision = "a8d3c1e5b7f2"
branch_labels = None
depends_on = None

LIBRARY_COLUMNS = (
    ("voice_mode", sa.String(length=16)),
    ("voice_language", sa.String(length=32)),
    ("voice_design_prompt", sa.Text()),
    ("voice_seed", sa.Integer()),
    ("voice_reference_path", sa.String(length=500)),
    ("voice_reference_text", sa.Text()),
    ("voice_reference_duration_ms", sa.Integer()),
)
PROFILE_COLUMNS = (
    ("voice_reference_text", sa.Text()),
    ("voice_seed", sa.Integer()),
)


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(table):
        return False
    return column in {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _add_columns(table: str, columns: tuple[tuple[str, sa.types.TypeEngine], ...]) -> None:
    for name, col_type in columns:
        if _has_column(table, name):
            continue
        op.add_column(table, sa.Column(name, col_type, nullable=True))


def _drop_columns(table: str, columns: tuple[tuple[str, sa.types.TypeEngine], ...]) -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(table):
        return
    with op.batch_alter_table(table) as batch:
        for name, _ in columns:
            if _has_column(table, name):
                batch.drop_column(name)


def upgrade() -> None:
    _add_columns("series_library_assets", LIBRARY_COLUMNS)
    _add_columns("voice_profile", PROFILE_COLUMNS)


def downgrade() -> None:
    _drop_columns("voice_profile", PROFILE_COLUMNS)
    _drop_columns("series_library_assets", LIBRARY_COLUMNS)
