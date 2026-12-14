"""系列模块 V3：逐集用户剧本 + 系列知识提案

背景（docs/series/10-user-script-refactor-audit.md）：
剧本改为用户逐集提供，AI 只做分析。需要落地三类新数据：

1. `series_script_versions` 补来源/映射/分析状态，让系列剧本与 Project 剧本
   建立显式、可校验的版本映射（两边 content_hash 必须一致才允许排解析任务）。
2. `series_episodes` 补剧情分析状态与知识提取状态（与 script_status、
   production_status 正交，禁止互相替代）。
3. 新增 `series_knowledge_proposals`：世界观与人物档案的增量提案，
   Agent 只能写这里，正式 `series_bible_versions` 仍由确认流程创建。

兼容性：全部为新增可空列 / 带 server_default 的列 + 一张新表；
`source_kind` 对历史行回填为 legacy_ai_generated / legacy_import / unknown，
绝不猜成 user_provided（无法证明正文来自用户）。

Revision ID: v1a2b3c4d5e6
Revises: u1a2b3c4d5e5
Create Date: 2026-12-14
"""
import sqlalchemy as sa
from alembic import op

revision = "v1a2b3c4d5e6"
down_revision = "u1a2b3c4d5e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ---- 1. series_script_versions：来源、Project 映射、分析状态 ----
    with op.batch_alter_table("series_script_versions") as batch:
        batch.add_column(
            sa.Column("source_kind", sa.String(length=24), nullable=False, server_default="unknown")
        )
        batch.add_column(sa.Column("project_script_version_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("content_hash", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("analysis_schema_version", sa.String(length=32), nullable=True))
        batch.add_column(
            sa.Column(
                "analysis_status", sa.String(length=24), nullable=False, server_default="not_analyzed"
            )
        )
        batch.add_column(sa.Column("source_filename", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("client_request_id", sa.String(length=64), nullable=True))
        batch.create_unique_constraint(
            "uq_series_script_episode_client_request",
            ["episode_id", "client_request_id"],
        )

    # 历史来源回填：created_by=episode_writing_agent 的版本由 AI 续写产生；
    # created_by=user 的记录正文来源不可证，标 legacy_import 而不是 user_provided。
    op.execute(
        "UPDATE series_script_versions SET source_kind = 'legacy_ai_generated' "
        "WHERE created_by = 'episode_writing_agent'"
    )
    op.execute(
        "UPDATE series_script_versions SET source_kind = 'legacy_import' "
        "WHERE created_by = 'user' AND (source_kind IS NULL OR source_kind = 'unknown')"
    )
    # 历史版本 content 已知时补 hash，便于与 Project 版本比对；历史行没有映射列仍留空
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT id, content FROM series_script_versions WHERE content IS NOT NULL")
    ).fetchall()
    import hashlib

    for row in rows:
        digest = hashlib.sha256((row[1] or "").encode("utf-8")).hexdigest()
        conn.execute(
            sa.text("UPDATE series_script_versions SET content_hash = :h WHERE id = :i"),
            {"h": digest, "i": row[0]},
        )

    # ---- 2. series_episodes：剧情 / 知识两条独立状态 ----
    with op.batch_alter_table("series_episodes") as batch:
        batch.add_column(sa.Column("latest_received_script_version_id", sa.String(length=32), nullable=True))
        batch.add_column(
            sa.Column(
                "narrative_status", sa.String(length=24), nullable=False, server_default="not_submitted"
            )
        )
        batch.add_column(
            sa.Column(
                "knowledge_status",
                sa.String(length=24),
                nullable=False,
                server_default="knowledge_not_started",
            )
        )
        batch.add_column(sa.Column("knowledge_proposal_id", sa.String(length=32), nullable=True))

    # 历史回填：已确认剧本的剧集，剧情状态即为 confirmed（事实来自 script_status 列，
    # 不是猜测）；其余保持 not_submitted，等待用户提交。
    op.execute(
        "UPDATE series_episodes SET narrative_status = 'confirmed' WHERE script_status = 'confirmed'"
    )

    # ---- 3. series_bible_versions：结构化知识版本元数据 ----
    with op.batch_alter_table("series_bible_versions") as batch:
        batch.add_column(sa.Column("schema_version", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("based_on_version_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("source_proposal_id", sa.String(length=32), nullable=True))

    # ---- 4. series_knowledge_proposals ----
    op.create_table(
        "series_knowledge_proposals",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("series_id", sa.String(length=32), nullable=False),
        sa.Column("episode_id", sa.String(length=32), nullable=False),
        sa.Column("series_script_version_id", sa.String(length=32), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column("base_bible_version_id", sa.String(length=32), nullable=True),
        sa.Column(
            "schema_version",
            sa.String(length=32),
            nullable=False,
            server_default="series_knowledge_v1",
        ),
        sa.Column("proposal_json", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="proposed"),
        sa.Column("is_provisional", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decided_by", sa.String(length=64), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("committed_bible_version_id", sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(["series_id"], ["series.id"]),
        sa.ForeignKeyConstraint(["episode_id"], ["series_episodes.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key", name="uq_series_knowledge_proposal_idempotency"),
    )
    op.create_index(
        "ix_series_knowledge_proposals_episode",
        "series_knowledge_proposals",
        ["episode_id", "status"],
    )
    op.create_index(
        "ix_series_knowledge_proposals_series",
        "series_knowledge_proposals",
        ["series_id", "status"],
    )

    # ---- 5. task：系列维度归属（用于任务恢复与查询）----
    with op.batch_alter_table("task") as batch:
        batch.add_column(sa.Column("series_id", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("episode_id", sa.String(length=32), nullable=True))
    op.create_index("ix_task_series_id", "task", ["series_id"])
    op.create_index("ix_task_episode_id", "task", ["episode_id"])


def downgrade() -> None:
    op.drop_index("ix_task_episode_id", table_name="task")
    op.drop_index("ix_task_series_id", table_name="task")
    with op.batch_alter_table("task") as batch:
        batch.drop_column("episode_id")
        batch.drop_column("series_id")

    op.drop_index("ix_series_knowledge_proposals_series", table_name="series_knowledge_proposals")
    op.drop_index("ix_series_knowledge_proposals_episode", table_name="series_knowledge_proposals")
    op.drop_table("series_knowledge_proposals")

    with op.batch_alter_table("series_bible_versions") as batch:
        batch.drop_column("source_proposal_id")
        batch.drop_column("based_on_version_id")
        batch.drop_column("schema_version")

    with op.batch_alter_table("series_episodes") as batch:
        batch.drop_column("knowledge_proposal_id")
        batch.drop_column("knowledge_status")
        batch.drop_column("narrative_status")
        batch.drop_column("latest_received_script_version_id")

    with op.batch_alter_table("series_script_versions") as batch:
        batch.drop_constraint("uq_series_script_episode_client_request", type_="unique")
        batch.drop_column("client_request_id")
        batch.drop_column("source_filename")
        batch.drop_column("analysis_status")
        batch.drop_column("analysis_schema_version")
        batch.drop_column("content_hash")
        batch.drop_column("project_script_version_id")
        batch.drop_column("source_kind")
