"""系列化创作：共享资产身份、视觉变体、匹配提案与每集资产引用。

分层边界（V5 计划 §9.1 / §9.9，禁止混淆）：
- `series_assets`：系列级**稳定身份**（规范名/别名/生命周期/默认视觉版本），
  不存储媒体本体，也不代表叙事人物档案（后者在 SeriesBible）。
- `series_asset_variants`：同一身份下的视觉变体语义（服装/年龄/形态/昼夜/天气/损坏），
  指向真实 Project 资产版本，不复制图片。
- `series_asset_proposals`：本集角色/场景/道具候选与系列身份的匹配提案，
  Agent/规则服务只能写这里，用户确认后才落正式身份与使用关系。
- `episode_asset_refs`：某集实际使用的资产版本（钉版本），不作为剧情状态。

纪律：
1. 不新增资产类型，资产仍是现有 character / scene / prop。
2. 禁止复制资产记录；跨 Project 复用走「本地引用行 + 快照文件」（见 asset_library_service）。
3. 同名不代表同一身份：名称匹配只产生提案，禁止自动合并。
4. 只增不删：归档/合并保留历史引用与重定向，不物理删除。
"""
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import ids
from app.models.base import Base

# 可跨集共享的资产类型（keyframe / clip 等镜头级产物不跨集）
SERIES_ASSET_TYPES: tuple[str, ...] = ("character", "scene", "prop")

# 公共资产身份生命周期：active / archived / merged（V5 只三态，不引入 needs_review）
SERIES_ASSET_LIFECYCLE: tuple[str, ...] = ("active", "archived", "merged")

# 视觉变体类型（受控枚举）
VARIANT_TYPES: tuple[str, ...] = (
    "outfit",       # 服装 / 造型
    "age",          # 年龄阶段
    "form",         # 形态 / 身份伪装 / 战斗形态
    "environment",  # 场景环境状态（含损坏前后）
    "condition",    # 道具完好 / 损坏 / 升级 / 战损
    "lighting",     # 灯光
    "weather",      # 天气 / 季节
)

# 变体生命周期：两态
VARIANT_LIFECYCLE: tuple[str, ...] = ("active", "archived")

# 匹配提案的动作（动作不是状态，必须与 status 分开存）
ASSET_PROPOSAL_ACTIONS: tuple[str, ...] = (
    "reuse_existing",      # 复用已有系列身份
    "add_variant",         # 复用身份 + 新增视觉变体
    "create_shared",       # 新增系列公共资产
    "keep_episode_local",  # 只保留本集 Project 资产
    "unresolved",          # 身份/匹配不确定，待用户选择
    "ignore",              # 错误识别或无需保留
)

# 提案审核生命周期（与 KNOWLEDGE_PROPOSAL_STATUS 同构）
ASSET_PROPOSAL_STATUS: tuple[str, ...] = (
    "proposed",
    "confirmed",
    "rejected",
    "stale",
    "superseded",
)

CONFIDENCE_LEVELS: tuple[str, ...] = ("high", "medium", "low")

# 文字实体生命周期：draft（提取待确认）/ confirmed（整表已确认）/ merged（被合并）/ archived
ENTITY_STATUSES: tuple[str, ...] = ("draft", "confirmed", "merged", "archived")

# 每集资产使用用途（与现有资产类型保持一致）
EPISODE_ASSET_USAGE_TYPES: tuple[str, ...] = ("character", "scene", "prop")


class SeriesAsset(Base):
    """系列公共资产身份：跨集稳定身份 + 默认视觉版本指针。"""

    __tablename__ = "series_assets"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.series_asset_id)
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    # 文字实体阶段允许为空（还没有出图）；审核通过后才挂真实资产
    asset_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("asset.id"), nullable=True)
    first_episode_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # --- V5：身份信息（从关联 Asset 回填，历史行为 active）---
    asset_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="character", server_default="character"
    )
    canonical_name: Mapped[str] = mapped_column(
        String(200), nullable=False, default="", server_default=""
    )
    aliases: Mapped[list | None] = mapped_column(JSON, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # active / archived / merged；needs_review 明确不做（补充资料走新提案）
    lifecycle_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    # 当前默认视觉资产（Project Asset 引用，不复制媒体）
    canonical_asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    canonical_asset_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_seen_episode_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 合并重定向：被合并身份永久可解析，不物理删除
    merged_into_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # --- 小说前置层：文字层实体表 ---
    appearance: Mapped[str | None] = mapped_column(Text, nullable=True)
    entity_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="draft", server_default="draft"
    )
    source_chapters: Mapped[list | None] = mapped_column(JSON, nullable=True)
    approved_asset_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 基线门通过后新增的实体：不参与门控，首次出图候选自动审核入库
    is_incremental: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )

    __table_args__ = (
        # 同一底层 Asset 在一个系列内只登记一次（保留历史约束）
        UniqueConstraint("series_id", "asset_id", name="uq_series_asset_series_asset"),
    )


Index("ix_series_assets_series", SeriesAsset.series_id)
Index("ix_series_assets_asset", SeriesAsset.asset_id)
# 文字实体（尚未出图）按系列 + 类型 + 标准名唯一；SQLite 支持部分唯一索引
Index(
    "uq_series_assets_text_identity",
    SeriesAsset.series_id,
    SeriesAsset.asset_type,
    SeriesAsset.canonical_name,
    unique=True,
    sqlite_where=text("asset_id IS NULL"),
)


class SeriesEntityMergeCandidate(Base):
    """实体合并记录/候选：代码精确合并与待用户确认的候选对共用一张表。

    - kind=exact：代码按标准名/别名完全相等自动合并的记录（status=merged，可撤销）
    - kind=candidate：同名相近候选对经 LLM 判别 same/unsure 后待用户确认（status=pending）
    `snapshot` 保存合并前两侧实体快照，用于任何合并的撤销。
    """

    __tablename__ = "series_entity_merge_candidates"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=lambda: ids.new_id("sem")
    )
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    entity_a_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("series_assets.id"), nullable=False
    )
    entity_b_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("series_assets.id"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="candidate")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    verdict: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "series_id", "entity_a_id", "entity_b_id", "kind",
            name="uq_series_entity_merge_pair",
        ),
    )


Index(
    "ix_series_entity_merge_series_status",
    SeriesEntityMergeCandidate.series_id,
    SeriesEntityMergeCandidate.status,
)


class SeriesEntityBinding(Base):
    """本集项目实体 ↔ 系列实体表绑定（解析确认后由 bind_series_entities 写入）。

    `skip_generation=True` 表示该实体已有审核通过的系列图片，本集不再重新出图。
    """

    __tablename__ = "series_entity_bindings"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: ids.new_id("seb"))
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    episode_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("series_episodes.id"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(16), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_name: Mapped[str] = mapped_column(String(200), nullable=False)
    series_asset_id: Mapped[str] = mapped_column(String(32), nullable=False)
    skip_generation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "episode_id", "entity_type", "entity_id", name="uq_series_entity_binding"
        ),
    )


Index("ix_series_entity_bindings_project", SeriesEntityBinding.project_id)
# 资产库列表/匹配查询：按系列 + 类型 + 生命周期过滤
# 注意：**不建** (series_id, asset_type, canonical_name) 唯一索引 ——
# 历史数据存在同集内同名不同资产（不同 Project 各自生成「林夜」定妆图），
# 唯一约束会让迁移直接失败；同名去重由服务层在**新建身份**时校验。
Index(
    "ix_series_assets_lookup",
    SeriesAsset.series_id,
    SeriesAsset.asset_type,
    SeriesAsset.lifecycle_status,
)


class SeriesAssetVariant(Base):
    """造型文字记录：同一系列身份下的服装/形态差异，仅保留文本，不再生成图片。"""

    __tablename__ = "series_asset_variants"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_asset_variant_id
    )
    series_asset_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("series_assets.id"), nullable=False
    )
    variant_type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_episode_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_script_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 历史图片指针列（已停用）：造型不再绑定或生成图片，保留列兼容旧库
    project_asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    asset_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    lifecycle_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


Index("ix_series_asset_variants_asset", SeriesAssetVariant.series_asset_id)


class SeriesAssetProposal(Base):
    """本集资产匹配提案：Agent/规则服务只能写这里，确认后才建正式身份与使用关系。

    乐观锁：`base_asset_library_version` 必须与 `Series.asset_library_version` 一致。
    幂等：`idempotency_key` 唯一，同输入重跑复用同一行。
    """

    __tablename__ = "series_asset_proposals"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_asset_proposal_id
    )
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    episode_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("series_episodes.id"), nullable=False
    )
    series_script_version_id: Mapped[str] = mapped_column(String(32), nullable=False)
    project_script_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 生成提案时的资产库版本（确认时做乐观锁比对）
    base_asset_library_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    # 若匹配参考了已确认知识（Bible），记录基准版本
    base_bible_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    schema_version: Mapped[str] = mapped_column(
        String(32), nullable=False, default="series_asset_v1", server_default="series_asset_v1"
    )
    candidate_type: Mapped[str] = mapped_column(String(16), nullable=False)
    candidate_name: Mapped[str] = mapped_column(String(200), nullable=False)
    # 结构化候选信息（外观/服装/用途/场次定位等），不存自然语言长文
    candidate_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    target_series_asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    proposed_action: Mapped[str] = mapped_column(
        String(24), nullable=False, default="unresolved", server_default="unresolved"
    )
    confidence: Mapped[str] = mapped_column(
        String(8), nullable=False, default="low", server_default="low"
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_refs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="proposed", server_default="proposed"
    )
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decision_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_series_asset_proposal_idempotency"),
    )


Index(
    "ix_series_asset_proposals_episode",
    SeriesAssetProposal.episode_id,
    SeriesAssetProposal.status,
)
Index(
    "ix_series_asset_proposals_series",
    SeriesAssetProposal.series_id,
    SeriesAssetProposal.status,
)


class EpisodeAssetRef(Base):
    """每集资产引用：必须记录实际使用的资产版本，避免历史集数被后续版本覆盖。"""

    __tablename__ = "episode_asset_refs"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.episode_asset_ref_id
    )
    episode_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("series_episodes.id"), nullable=False
    )
    asset_id: Mapped[str] = mapped_column(String(32), ForeignKey("asset.id"), nullable=False)
    asset_version: Mapped[int] = mapped_column(Integer, nullable=False)
    usage_type: Mapped[str] = mapped_column(String(24), nullable=False)
    is_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # --- V5：变体与本集剧本版本来源（历史行留空，不伪造）---
    variant_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    script_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "episode_id",
            "asset_id",
            "asset_version",
            "usage_type",
            name="uq_episode_asset_ref_unique",
        ),
    )


Index("ix_episode_asset_refs_episode", EpisodeAssetRef.episode_id)
Index("ix_episode_asset_refs_asset", EpisodeAssetRef.asset_id)
