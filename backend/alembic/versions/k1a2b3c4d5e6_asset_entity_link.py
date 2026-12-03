"""资产归属实体（entity_type / entity_id）

Revision ID: k1a2b3c4d5e6
Revises: j1a2b3c4d5e6
Create Date: 2026-12-02

背景：前端按「asset_type::name」关联资产与角色/场景/道具，实体改名或同名时
会错配；改为记录稳定实体 ID。迁移时按现有指针字段回填历史数据。
"""
import sqlalchemy as sa

from alembic import op

revision = "k1a2b3c4d5e6"
down_revision = "j1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("asset") as batch:
        batch.add_column(sa.Column("entity_type", sa.String(length=16), nullable=True))
        batch.add_column(sa.Column("entity_id", sa.String(length=32), nullable=True))
    op.create_index(
        "ix_asset_entity", "asset", ["project_id", "entity_type", "entity_id"]
    )

    # 回填公共资产：指针字段（portrait/baseline/anchor_asset_id）指向的行
    op.execute(
        """
        UPDATE asset SET entity_type = 'character', entity_id = (
            SELECT id FROM "character" WHERE portrait_asset_id = asset.id LIMIT 1
        ) WHERE asset_type = 'character' AND entity_id IS NULL AND EXISTS (
            SELECT 1 FROM "character" WHERE portrait_asset_id = asset.id
        )
        """
    )
    op.execute(
        """
        UPDATE asset SET entity_type = 'scene', entity_id = (
            SELECT id FROM scene WHERE baseline_asset_id = asset.id LIMIT 1
        ) WHERE asset_type = 'scene' AND entity_id IS NULL AND EXISTS (
            SELECT 1 FROM scene WHERE baseline_asset_id = asset.id
        )
        """
    )
    op.execute(
        """
        UPDATE asset SET entity_type = 'prop', entity_id = (
            SELECT id FROM prop WHERE anchor_asset_id = asset.id LIMIT 1
        ) WHERE asset_type = 'prop' AND entity_id IS NULL AND EXISTS (
            SELECT 1 FROM prop WHERE anchor_asset_id = asset.id
        )
        """
    )
    # 回填分镜产物：按来源任务反查镜头
    op.execute(
        """
        UPDATE asset SET entity_type = 'shot', entity_id = (
            SELECT shot_id FROM job WHERE job.id = asset.source_job_id
        ) WHERE asset_type IN ('keyframe', 'clip') AND entity_id IS NULL AND EXISTS (
            SELECT 1 FROM job WHERE job.id = asset.source_job_id AND shot_id IS NOT NULL
        )
        """
    )


def downgrade() -> None:
    op.drop_index("ix_asset_entity", table_name="asset")
    with op.batch_alter_table("asset") as batch:
        batch.drop_column("entity_id")
        batch.drop_column("entity_type")
