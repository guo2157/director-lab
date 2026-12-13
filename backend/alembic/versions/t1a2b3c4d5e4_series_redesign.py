"""系列化创作重设计：状态字段、Bible v2、孵化会话、风险绕过记录与回填

Revision ID: t1a2b3c4d5e4
Revises: s1a2b3c4d5e3
Create Date: 2026-12-13

说明：
- 迁移只在测试库/临时库验证；真实库执行前需用户确认。
- 回填全部在 Python 侧完成，downgrade 可回滚结构变更。
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "t1a2b3c4d5e4"
down_revision = "s1a2b3c4d5e3"
branch_labels = None
depends_on = None


def _loads(value):
    if value is None:
        return {}
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {}


def upgrade() -> None:
    # --- series ---
    with op.batch_alter_table("series") as batch:
        batch.add_column(
            sa.Column("setup_status", sa.String(length=16), nullable=False, server_default="incubating")
        )
        batch.add_column(
            sa.Column("aspect_ratio", sa.String(length=8), nullable=False, server_default="9:16")
        )
        batch.add_column(sa.Column("style_config", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("episode_spec", sa.JSON(), nullable=True))

    # --- series_bible_versions ---
    with op.batch_alter_table("series_bible_versions") as batch:
        batch.add_column(
            sa.Column("status", sa.String(length=16), nullable=False, server_default="draft")
        )
        batch.add_column(sa.Column("confirmed_at", sa.DateTime(), nullable=True))

    # --- series_episodes ---
    with op.batch_alter_table("series_episodes") as batch:
        batch.add_column(sa.Column("review_reason", sa.JSON(), nullable=True))

    # --- series_script_versions ---
    with op.batch_alter_table("series_script_versions") as batch:
        batch.add_column(
            sa.Column("source", sa.String(length=24), nullable=False, server_default="ai_continue")
        )
        batch.add_column(
            sa.Column("facts_status", sa.String(length=16), nullable=False, server_default="pending")
        )
        batch.add_column(
            sa.Column("is_outline", sa.Boolean(), nullable=False, server_default="0")
        )
        batch.add_column(sa.Column("director_summary", sa.JSON(), nullable=True))

    # --- job 允许没有生产项目（剧本确认前生成） ---
    with op.batch_alter_table("job") as batch:
        batch.alter_column("project_id", existing_type=sa.String(length=32), nullable=True)

    op.create_table(
        "series_risk_overrides",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("series_id", sa.String(length=32), nullable=False),
        sa.Column("episode_id", sa.String(length=32), nullable=False),
        sa.Column("script_version_id", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("issues_json", sa.JSON(), nullable=True),
        sa.Column("series_state_version", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["series_id"], ["series.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_series_risk_overrides_series",
        "series_risk_overrides",
        ["series_id", "created_at"],
    )

    op.create_table(
        "series_incubation_messages",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("series_id", sa.String(length=32), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["series_id"], ["series.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_series_incubation_messages_series",
        "series_incubation_messages",
        ["series_id", "created_at"],
    )

    _backfill()


def _backfill() -> None:
    from app.models.series import DEFAULT_EPISODE_SPEC
    from app.services.series import bible_v2, style_service

    bind = op.get_bind()
    series_rows = bind.execute(
        sa.text("SELECT id, genre, style, target_audience FROM series")
    ).mappings().all()

    for row in series_rows:
        legacy_config = {
            "genre_tags": [row["genre"]] if row["genre"] else [],
            "visual_style": row["style"],
            "target_audience": row["target_audience"],
        }
        cfg = style_service.normalize_series_style(legacy_config)
        derived = style_service.derive_legacy_fields(cfg)

        bible = bind.execute(
            sa.text(
                "SELECT id, content, created_at FROM series_bible_versions "
                "WHERE series_id = :sid AND is_active = 1 ORDER BY version DESC LIMIT 1"
            ),
            {"sid": row["id"]},
        ).mappings().first()
        ready = False
        if bible is not None:
            content = bible_v2.normalize_bible(_loads(bible["content"]))
            ready, _missing = bible_v2.bible_ready(content)
            bind.execute(
                sa.text(
                    "UPDATE series_bible_versions SET content = :content, status = 'confirmed', "
                    "confirmed_at = :confirmed_at WHERE id = :bid"
                ),
                {
                    "content": json.dumps(content, ensure_ascii=False),
                    "confirmed_at": bible["created_at"],
                    "bid": bible["id"],
                },
            )

        confirmed_episode = bind.execute(
            sa.text(
                "SELECT id FROM series_episodes WHERE series_id = :sid "
                "AND script_status = 'confirmed' LIMIT 1"
            ),
            {"sid": row["id"]},
        ).first()
        if confirmed_episode is not None:
            # 已有确认剧集的系列不回退到孵化，避免卡住进行中的创作
            setup_status = "ready"
        elif ready:
            setup_status = "ready"
        else:
            setup_status = "incubating"

        bind.execute(
            sa.text(
                "UPDATE series SET aspect_ratio = '16:9', style_config = :cfg, "
                "episode_spec = :spec, genre = :genre, style = :style, "
                "target_audience = :audience, setup_status = :setup WHERE id = :sid"
            ),
            {
                "cfg": json.dumps(cfg, ensure_ascii=False),
                "spec": json.dumps(DEFAULT_EPISODE_SPEC, ensure_ascii=False),
                "genre": derived["genre"],
                "style": derived["style"],
                "audience": derived["target_audience"],
                "setup": setup_status,
                "sid": row["id"],
            },
        )

    # 已确认版本默认视为已抽取，避免历史数据在再次确认时被误拦
    bind.execute(
        sa.text(
            "UPDATE series_script_versions SET facts_status = 'extracted' "
            "WHERE status = 'confirmed'"
        )
    )


def downgrade() -> None:
    op.drop_index("ix_series_incubation_messages_series", table_name="series_incubation_messages")
    op.drop_table("series_incubation_messages")
    op.drop_index("ix_series_risk_overrides_series", table_name="series_risk_overrides")
    op.drop_table("series_risk_overrides")

    with op.batch_alter_table("job") as batch:
        batch.alter_column("project_id", existing_type=sa.String(length=32), nullable=False)

    with op.batch_alter_table("series_script_versions") as batch:
        batch.drop_column("director_summary")
        batch.drop_column("is_outline")
        batch.drop_column("facts_status")
        batch.drop_column("source")

    with op.batch_alter_table("series_episodes") as batch:
        batch.drop_column("review_reason")

    with op.batch_alter_table("series_bible_versions") as batch:
        batch.drop_column("confirmed_at")
        batch.drop_column("status")

    with op.batch_alter_table("series") as batch:
        batch.drop_column("episode_spec")
        batch.drop_column("style_config")
        batch.drop_column("aspect_ratio")
        batch.drop_column("setup_status")
