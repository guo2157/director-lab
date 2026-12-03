"""资产版本号数据库级唯一约束

Revision ID: i2b3c4d5e6f7
Revises: h1a2b2c3d4e8
Create Date: 2026-12-02

背景：版本号由应用层「查询最大值 + 1」分配，并发替换/回滚时可能算出相同版本号，
而数据库层没有唯一约束兜底，一旦重复会导致版本时间线错乱。

升级策略：
1. 先清理存量重复数据——同一 (project_id, asset_type, name) 下重复的 version
   按现有时间线顺序保留第一次出现，后续重复行顺延到该组最大版本号之后；
   AssetRef/实体指针均按 asset.id 关联，重排 version 不影响引用关系。
2. 再创建唯一索引 uq_asset_project_type_name_version。
"""
from collections import defaultdict

import sqlalchemy as sa

from alembic import op

revision = "i2b3c4d5e6f7"
down_revision = "h1a2b2c3d4e8"
branch_labels = None
depends_on = None


def _dedupe_versions() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text(
        "SELECT id, project_id, asset_type, name, version FROM asset "
        "ORDER BY project_id, asset_type, name, version, id"
    )).fetchall()
    used: dict[tuple, set[int]] = defaultdict(set)
    max_version: dict[tuple, int] = defaultdict(int)
    for row in rows:
        key = (row.project_id, row.asset_type, row.name)
        max_version[key] = max(max_version[key], int(row.version or 0))
    updates: list[tuple[int, str]] = []
    for row in rows:
        key = (row.project_id, row.asset_type, row.name)
        version = int(row.version or 0)
        if version in used[key]:
            max_version[key] += 1
            version = max_version[key]
            updates.append((version, row.id))
        used[key].add(version)
    for version, asset_id in updates:
        conn.execute(
            sa.text("UPDATE asset SET version = :version WHERE id = :id"),
            {"version": version, "id": asset_id},
        )


def upgrade() -> None:
    _dedupe_versions()
    op.create_index(
        "uq_asset_project_type_name_version",
        "asset",
        ["project_id", "asset_type", "name", "version"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_asset_project_type_name_version", table_name="asset")
