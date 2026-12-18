"""系列资产基线门：一次性基线通过 + 增量实体标记

- series 新增 assets_gate_passed_at：首次满足基线条件后永久通过。
- series_assets 新增 is_incremental：基线门通过后新增的实体不参与门控。
- 存量迁移：有 SeriesEntityBinding 的系列直接视为基线已完成；其 active 且未审核
  入库（approved_asset_version IS NULL）的实体转增量并置 confirmed。

SQLite ≥ 3.35 支持原生 ADD/DROP COLUMN，无需 batch 重建表。

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
Create Date: 2026-12-18
"""
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "e3f4a5b6c7d8"
down_revision = "d2e3f4a5b6c7"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if "assets_gate_passed_at" not in _columns("series"):
        op.execute("ALTER TABLE series ADD COLUMN assets_gate_passed_at TIMESTAMP")
    if "is_incremental" not in _columns("series_assets"):
        default = "0" if bind.dialect.name == "sqlite" else "false"
        op.execute(
            "ALTER TABLE series_assets ADD COLUMN is_incremental BOOLEAN "
            f"NOT NULL DEFAULT {default}"
        )

    # 存量迁移：已有绑定关系的系列视为基线已完成
    bindings = sa.table("series_entity_bindings", sa.column("series_id", sa.String))
    series_tbl = sa.table(
        "series",
        sa.column("id", sa.String),
        sa.column("assets_gate_passed_at", sa.DateTime),
    )
    assets_tbl = sa.table(
        "series_assets",
        sa.column("series_id", sa.String),
        sa.column("lifecycle_status", sa.String),
        sa.column("entity_status", sa.String),
        sa.column("approved_asset_version", sa.Integer),
        sa.column("is_incremental", sa.Boolean),
    )
    bound_series_ids = [
        row[0] for row in bind.execute(sa.select(bindings.c.series_id).distinct()).all()
    ]
    if not bound_series_ids:
        return
    now = datetime.now().replace(microsecond=0)
    bind.execute(
        series_tbl.update()
        .where(series_tbl.c.id.in_(bound_series_ids))
        .values(assets_gate_passed_at=now)
    )
    # 未出图/待入库/draft 的 active 实体转增量，避免回锁已通过的系列
    bind.execute(
        assets_tbl.update()
        .where(
            assets_tbl.c.series_id.in_(bound_series_ids),
            assets_tbl.c.lifecycle_status == "active",
            assets_tbl.c.entity_status.in_(("draft", "confirmed")),
            assets_tbl.c.approved_asset_version.is_(None),
        )
        .values(is_incremental=True, entity_status="confirmed")
    )


def downgrade() -> None:
    if "is_incremental" in _columns("series_assets"):
        op.execute("ALTER TABLE series_assets DROP COLUMN is_incremental")
    if "assets_gate_passed_at" in _columns("series"):
        op.execute("ALTER TABLE series DROP COLUMN assets_gate_passed_at")
