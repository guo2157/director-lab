"""系列公共资产库（V5）：身份升级 + 视觉变体 + 匹配提案

背景（docs/series/13-series-v5-shared-assets-plan.md）：
V3 已交付逐集用户剧本、三路分析与四类确认；V5 增量是系列公共资产库：
1. `series_assets` 从「Asset 登记关联」升级为「系列稳定身份」：
   规范名 / 别名 / 类型 / 生命周期 / 默认视觉版本 / 合并重定向。
2. 新增 `series_asset_variants`：服装 / 年龄 / 形态 / 昼夜 / 天气 / 损坏变体，
   指向真实 Project 资产版本，不复制媒体本体。
3. 新增 `series_asset_proposals`：本集候选与系列身份的匹配提案（六动作分类），
   用户确认前不创建正式身份。
4. `episode_asset_refs` 补变体与剧本版本来源。
5. `series` 补 `asset_library_version` 乐观锁（与 state_version / Bible 版本独立）。

兼容性：全部为新增可空列或带 server_default 的列 + 两张新表。
历史 `series_assets` 的 asset_type / canonical_name 从关联 asset 回填，
lifecycle_status 置 active；**不建 (series_id, asset_type, canonical_name) 唯一索引**：
历史数据存在同系列同名不同资产（不同 Project 各自生成的同角色定妆图），
唯一约束会让本迁移直接失败；同名拦截由服务层在新建身份时执行。

Revision ID: w1a2b3c4d5e7
Revises: v1a2b3c4d5e6
Create Date: 2026-12-14
"""
import sqlalchemy as sa
from alembic import op

revision = "w1a2b3c4d5e7"
down_revision = "v1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ---- 1. series：公共资产库版本（乐观锁）----
    with op.batch_alter_table("series") as batch:
        batch.add_column(
            sa.Column(
                "asset_library_version", sa.Integer(), nullable=False, server_default="1"
            )
        )

    # ---- 2. series_assets：升级为系列稳定身份 ----
    with op.batch_alter_table("series_assets") as batch:
        batch.add_column(
            sa.Column("asset_type", sa.String(length=16), nullable=False, server_default="character")
        )
        batch.add_column(
            sa.Column("canonical_name", sa.String(length=200), nullable=False, server_default="")
        )
        batch.add_column(sa.Column("aliases", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("description", sa.Text(), nullable=True))
        batch.add_column(
            sa.Column(
                "lifecycle_status", sa.String(length=16), nullable=False, server_default="active"
            )
        )
        batch.add_column(sa.Column("canonical_asset_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("canonical_asset_version", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("last_seen_episode_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("merged_into_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("updated_at", sa.DateTime(), nullable=True))

    # 回填身份信息：类型与规范名来自实际关联的 asset（事实，不是猜测）
    op.execute(
        """
        UPDATE series_assets SET
            asset_type = COALESCE((
                SELECT a.asset_type FROM asset a WHERE a.id = series_assets.asset_id
            ), asset_type),
            canonical_name = COALESCE((
                SELECT a.name FROM asset a WHERE a.id = series_assets.asset_id
            ), canonical_name),
            canonical_asset_id = (
                SELECT a.id FROM asset a WHERE a.id = series_assets.asset_id
            ),
            canonical_asset_version = (
                SELECT a.version FROM asset a WHERE a.id = series_assets.asset_id
            )
        """
    )
    op.create_index(
        "ix_series_assets_lookup",
        "series_assets",
        ["series_id", "asset_type", "lifecycle_status"],
    )

    # ---- 3. episode_asset_refs：变体与剧本版本来源 ----
    with op.batch_alter_table("episode_asset_refs") as batch:
        batch.add_column(sa.Column("variant_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("script_version_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("content_hash", sa.String(length=64), nullable=True))

    # ---- 4. series_asset_variants ----
    op.create_table(
        "series_asset_variants",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column(
            "series_asset_id", sa.String(length=32), sa.ForeignKey("series_assets.id"), nullable=False
        ),
        sa.Column("variant_type", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("source_episode_id", sa.String(length=32), nullable=True),
        sa.Column("source_script_version_id", sa.String(length=32), nullable=True),
        sa.Column("project_asset_id", sa.String(length=32), nullable=True),
        sa.Column("asset_version", sa.Integer(), nullable=True),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("lifecycle_status", sa.String(length=16), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_series_asset_variants_asset", "series_asset_variants", ["series_asset_id"]
    )

    # ---- 5. series_asset_proposals ----
    op.create_table(
        "series_asset_proposals",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("series_id", sa.String(length=32), sa.ForeignKey("series.id"), nullable=False),
        sa.Column(
            "episode_id", sa.String(length=32), sa.ForeignKey("series_episodes.id"), nullable=False
        ),
        sa.Column("series_script_version_id", sa.String(length=32), nullable=False),
        sa.Column("project_script_version_id", sa.String(length=32), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "base_asset_library_version", sa.Integer(), nullable=False, server_default="1"
        ),
        sa.Column("base_bible_version_id", sa.String(length=32), nullable=True),
        sa.Column(
            "schema_version", sa.String(length=32), nullable=False, server_default="series_asset_v1"
        ),
        sa.Column("candidate_type", sa.String(length=16), nullable=False),
        sa.Column("candidate_name", sa.String(length=200), nullable=False),
        sa.Column("candidate_payload", sa.JSON(), nullable=True),
        sa.Column("target_series_asset_id", sa.String(length=32), nullable=True),
        sa.Column(
            "proposed_action", sa.String(length=24), nullable=False, server_default="unresolved"
        ),
        sa.Column("confidence", sa.String(length=8), nullable=False, server_default="low"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("evidence_refs", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="proposed"),
        sa.Column("reviewed_by", sa.String(length=64), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("decision_payload", sa.JSON(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key", name="uq_series_asset_proposal_idempotency"),
    )
    op.create_index(
        "ix_series_asset_proposals_episode",
        "series_asset_proposals",
        ["episode_id", "status"],
    )
    op.create_index(
        "ix_series_asset_proposals_series",
        "series_asset_proposals",
        ["series_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_series_asset_proposals_series", table_name="series_asset_proposals")
    op.drop_index("ix_series_asset_proposals_episode", table_name="series_asset_proposals")
    op.drop_table("series_asset_proposals")

    op.drop_index("ix_series_asset_variants_asset", table_name="series_asset_variants")
    op.drop_table("series_asset_variants")

    with op.batch_alter_table("episode_asset_refs") as batch:
        batch.drop_column("content_hash")
        batch.drop_column("script_version_id")
        batch.drop_column("variant_id")

    op.drop_index("ix_series_assets_lookup", table_name="series_assets")
    with op.batch_alter_table("series_assets") as batch:
        batch.drop_column("updated_at")
        batch.drop_column("merged_into_id")
        batch.drop_column("last_seen_episode_id")
        batch.drop_column("canonical_asset_version")
        batch.drop_column("canonical_asset_id")
        batch.drop_column("lifecycle_status")
        batch.drop_column("description")
        batch.drop_column("aliases")
        batch.drop_column("canonical_name")
        batch.drop_column("asset_type")

    with op.batch_alter_table("series") as batch:
        batch.drop_column("asset_library_version")
