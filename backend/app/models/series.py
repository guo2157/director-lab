"""系列化创作：系列、剧集、系列设定（Series Bible）与叙事剧本版本。

模块边界（重要）：
- `models/continuity.py` + `services/continuity.py` 解决的是「跨集视频首尾帧连续性」，与本文件无关。
- 本文件的 `episode` 指系列维度剧集，与 `shot.episode`、`episode_continuity.episode`
  （项目内部集号）语义不同，禁止互相替代。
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
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import ids
from app.models.base import Base, TimestampMixin

# 剧本状态（与生产状态独立管理）
SCRIPT_STATUS: tuple[str, ...] = (
    "draft",
    "analyzing",
    "awaiting_review",
    "confirmed",
    "superseded",
    "rejected",
)

# 生产状态
PRODUCTION_STATUS: tuple[str, ...] = (
    "not_started",
    "queued",
    "running",
    "reviewing",
    "completed",
    "failed",
    "cancelled",
)

# 剧情连续性状态
EPISODE_CONTINUITY_STATUS: tuple[str, ...] = (
    "not_checked",
    "checking",
    "consistent",
    "warning",
    "conflict",
    "needs_review",
    # 前序集剧情尚未确认：本集结果只能作为临时分析，不得冒充最终结论
    "provisional",
    # 前序事实已更新：本集结果需要重新检查
    "needs_recheck",
)

# 系列状态
SERIES_STATUS: tuple[str, ...] = ("active", "archived")

# 剧本来源：用户提供 / 历史 AI 续写 / 历史导入 / 未知（不得无证据猜成 user_provided）
SCRIPT_SOURCE_KIND: tuple[str, ...] = (
    "user_provided",
    "legacy_ai_generated",
    "legacy_import",
    "unknown",
)

# 系列剧本版本的结构化分析状态（与 script_status 正交）
SCRIPT_ANALYSIS_STATUS: tuple[str, ...] = (
    "not_analyzed",
    "analyzing",
    "review",
    "confirmed",
    "failed",
    "stale",
)

# 单集剧情分析状态（剧本接收 → 分析 → 确认），不复用 script_status
EPISODE_NARRATIVE_STATUS: tuple[str, ...] = (
    "not_submitted",
    "received",
    "analyzing",
    "analysis_review",
    "confirmed",
    "failed",
    "stale",
)

# 系列知识提取与确认状态（世界观 / 人物档案）
EPISODE_KNOWLEDGE_STATUS: tuple[str, ...] = (
    "knowledge_not_started",
    "knowledge_extracting",
    "knowledge_review",
    "knowledge_provisional",
    "knowledge_confirmed",
    "knowledge_failed",
    "knowledge_stale",
)

# 知识提案状态（单条提案，不用系列级状态掩盖多集待审）
KNOWLEDGE_PROPOSAL_STATUS: tuple[str, ...] = (
    "proposed",
    "confirmed",
    "rejected",
    "conflict",
    "superseded",
)

# 小说前置层：章节来源（历史集统一视为 legacy_script）
CHAPTER_SOURCE_KINDS: tuple[str, ...] = ("import", "manual", "legacy_script")

# 章节内容类型：小说正文 / 大纲 / 已是剧本
CHAPTER_CONTENT_KINDS: tuple[str, ...] = ("novel", "outline", "script")

# 逐章剧本生成状态
GENERATION_STATUS: tuple[str, ...] = (
    "not_started",
    "generating",
    "checking",
    "passed",
    "failed",
    "confirmed",
    "skipped",
)

# 导入批次状态
IMPORT_BATCH_STATUS: tuple[str, ...] = ("imported", "failed")

# 过程稿类型：改写稿 / 规范化稿 / 手改 / 上传
SCRIPT_DRAFT_KINDS: tuple[str, ...] = ("adapt", "normalize", "manual", "upload")


class Series(TimestampMixin, Base):
    """系列：长期故事管理实体。V1 只维护一条正式主线（mainline_id 固定 main）。"""

    __tablename__ = "series"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.series_id)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_image: Mapped[str | None] = mapped_column(String(500), nullable=True)
    genre: Mapped[str | None] = mapped_column(String(64), nullable=True)
    style: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 系列画幅比：新建剧集工作空间 Project 时继承该值
    aspect_ratio: Mapped[str] = mapped_column(
        String(8), nullable=False, default="16:9", server_default="16:9"
    )
    language: Mapped[str] = mapped_column(
        String(16), nullable=False, default="zh-CN", server_default="zh-CN"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    mainline_id: Mapped[str] = mapped_column(
        String(32), nullable=False, default="main", server_default="main"
    )
    # 最新确认剧本的剧集 与 最新完成视频生产的剧集，必须分开记录
    latest_confirmed_episode_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    latest_completed_episode_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 剧情连续性状态版本（乐观锁 + 快照版本号）
    state_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    # 系列公共资产库版本（乐观锁）：身份/变体/绑定的确认性变更在同一事务内 +1。
    # 与 state_version（剧情）、Bible 版本（知识）互相独立，不得混用。
    asset_library_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    # --- 小说前置层：系列级目标值与文本任务并发 ---
    target_episode_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=120, server_default="120"
    )
    target_shots_min: Mapped[int] = mapped_column(
        Integer, nullable=False, default=20, server_default="20"
    )
    target_shots_max: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default="30"
    )
    # None/0 时回落到全局 llm_job_concurrency
    gen_concurrency: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 实体表确认后生成的全书梗概（map-reduce 摘要，P3）
    book_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 基线资产门通过时间：首次满足后永久通过，后续增量实体不再回锁
    assets_gate_passed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


Index("ix_series_status", Series.status)
# 系列列表：order_by(updated_at DESC, created_at DESC) 原为全表扫描 + 临时排序。
Index("ix_series_updated_created", Series.updated_at, Series.created_at)


class SeriesEpisode(TimestampMixin, Base):
    """剧集：系列下的单集，绑定一个独立生产工作空间 Project。

    兼容说明：历史项目可能一个 Project 覆盖多集，因此 `project_id` 可空，
    且用 `project_episode_no` 记录其在 Project 内的真实集号；新剧集固定为 1。
    """

    __tablename__ = "series_episodes"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_episode_id
    )
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    project_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("project.id"), nullable=True
    )
    project_episode_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    episode_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    synopsis: Mapped[str | None] = mapped_column(Text, nullable=True)
    script_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="draft", server_default="draft"
    )
    production_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="not_started", server_default="not_started"
    )
    script_current_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    confirmed_script_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    context_manifest_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    continuity_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="not_checked", server_default="not_checked"
    )
    # 最近一次用户提交的系列剧本版本（与 script_current_version_id 区分：
    # 后者可能被历史 AI 续写版本占用，这里只记用户原文入口）
    latest_received_script_version_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    # 剧情分析状态（剧本接收→分析→确认）；与 script_status / production_status 正交
    narrative_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="not_submitted", server_default="not_submitted"
    )
    # 系列知识（世界观/人物档案）提取与确认状态；不得复用为剧情确认状态
    knowledge_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="knowledge_not_started",
        server_default="knowledge_not_started",
    )
    knowledge_proposal_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    mainline_id: Mapped[str] = mapped_column(
        String(32), nullable=False, default="main", server_default="main"
    )
    # --- 自动拆分溯源（超预算单集拆成多集时才有值）---
    # 所属拆分批次；同一批拆分出来的剧集共享同一个 batch
    split_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 在本批次中的段序号（从 1 开始），按它可与原文顺序对齐
    split_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # --- 小说前置层：章节直接挂在集上，不建章节表 ---
    chapter_title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    chapter_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    chapter_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    chapter_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="legacy_script", server_default="legacy_script"
    )
    content_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    generation_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="not_started", server_default="not_started"
    )
    generation_round: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    generation_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    is_stale: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    stale_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    import_batch_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 本章实体提取原始结果（供合并、撤销与重跑复用，P3）
    entity_extraction: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    __table_args__ = (
        UniqueConstraint("series_id", "episode_number", name="uq_series_episode_number"),
    )


Index(
    "ix_series_episodes_series",
    SeriesEpisode.series_id,
    SeriesEpisode.episode_number,
)
Index(
    "ix_series_episodes_status",
    SeriesEpisode.series_id,
    SeriesEpisode.script_status,
    SeriesEpisode.production_status,
)


class SeriesBibleVersion(Base):
    """系列设定版本：只新增，不覆盖历史版本。"""

    __tablename__ = "series_bible_versions"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_bible_version_id
    )
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    change_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # 结构化知识的 schema 版本：content 内 worldbuilding / character_profiles 的契约版本
    schema_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 本版本基于哪个历史版本生成（增量合并可追溯）；首版为空
    based_on_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 由哪条知识提案确认产生（用户手工编辑的版本为空）
    source_proposal_id: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        UniqueConstraint("series_id", "version", name="uq_series_bible_series_version"),
    )


Index("ix_series_bible_series_active", SeriesBibleVersion.series_id, SeriesBibleVersion.is_active)


class SeriesScriptVersion(Base):
    """叙事剧本版本：不可变快照，确认后才允许入账正式剧情。

    本表是**用户原文的唯一事实来源**（`content` 只由用户提交写入，分析结果
    一律写入 `validation_result`，绝不回写正文）。同时通过
    `project_script_version_id` 与 Project 层 `script_version` 建立显式映射，
    两边 `content_hash` 必须一致才允许排解析任务。
    """

    __tablename__ = "series_script_versions"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_script_version_id
    )
    episode_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("series_episodes.id"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    synopsis: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_context_manifest_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    prompt_template_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    validation_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    continuity_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="draft", server_default="draft"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # --- 用户逐集提交（V3 新增）---
    # 来源：用户提供 / 历史 AI 续写 / 历史导入 / 未知。历史数据不得猜成 user_provided。
    source_kind: Mapped[str] = mapped_column(
        String(24), nullable=False, default="unknown", server_default="unknown"
    )
    # 与本版本同文同 hash 的 Project 层 script_version.id；只有校验通过才填
    project_script_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 用户原始正文 sha256；历史数据为空（当时未记录）
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 分析 JSON 结构版本（结构变更时递增，旧结果据此判 stale）
    analysis_schema_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 结构化分析状态：not_analyzed / analyzing / review / confirmed / failed / stale
    analysis_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="not_analyzed", server_default="not_analyzed"
    )
    # 仅当复用文件导入时记录原始文件名
    source_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 客户端幂等键：同剧集内唯一，重复提交返回同一结果，不重复建 Project/版本/任务
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("episode_id", "version", name="uq_series_script_episode_version"),
        UniqueConstraint(
            "episode_id", "client_request_id", name="uq_series_script_episode_client_request"
        ),
    )


Index(
    "ix_series_script_episode_status",
    SeriesScriptVersion.episode_id,
    SeriesScriptVersion.status,
)


class SeriesScriptSplit(Base):
    """一次「超预算单集自动拆分」的批次记录（只新增，不改写）。

    为什么单独留原文：切分只在段落/场次边界断开，边界处的空白会被规整，
    逐集拼回不再是逐字节一致。因此把用户提交的**整段原文**原样存在这里，
    保证「用户原文是唯一事实来源」在拆分路径上同样成立；各集正文由
    `series_episodes.split_id + split_index` 与本文对齐。
    """

    __tablename__ = "series_script_splits"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_script_split_id
    )
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    start_episode_number: Mapped[int] = mapped_column(Integer, nullable=False)
    end_episode_number: Mapped[int] = mapped_column(Integer, nullable=False)
    segment_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # 用户提交的整段原文（未切分），仅作溯源与重新拆分依据
    source_text: Mapped[str] = mapped_column(Text, nullable=False)
    source_content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_chars: Mapped[int] = mapped_column(Integer, nullable=False)
    estimated_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    budget_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


Index("ix_series_script_splits_series", SeriesScriptSplit.series_id, SeriesScriptSplit.created_at)
Index("ix_series_episodes_split", SeriesEpisode.split_id)


class SeriesImportBatch(Base):
    """小说导入批次：原文落文件，库里只留元数据与切章结果摘要。"""

    __tablename__ = "series_import_batches"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_import_batch_id
    )
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    raw_text_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    encoding: Mapped[str | None] = mapped_column(String(32), nullable=True)
    split_rule: Mapped[str | None] = mapped_column(String(32), nullable=True)
    chapter_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="imported", server_default="imported"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


Index("ix_series_import_batches_series", SeriesImportBatch.series_id, SeriesImportBatch.created_at)


class SeriesScriptDraft(Base):
    """逐章剧本生成过程稿：每轮版本与检查报告都留存（Q13）。"""

    __tablename__ = "series_script_drafts"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_script_draft_id
    )
    episode_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("series_episodes.id"), nullable=False
    )
    # 0 = 改写稿；1–3 = 第 k 次检查对应的稿
    round: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="normalize")
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    check_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


Index("ix_series_script_drafts_episode", SeriesScriptDraft.episode_id, SeriesScriptDraft.round)
