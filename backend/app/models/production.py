"""生产实体：资产、资产引用、工作流、任务、解析版本、依赖关系、事件 outbox、上传记录、合成、导出。

权威定义：DATABASE.md §2 核心表 + §3 索引与约束。
"""
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin
from app.models import ids


class Asset(Base):
    """资产：版本化产物记录。"""

    __tablename__ = "asset"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.asset_id)
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("project.id"), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    thumb_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    source_job_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 资产归属的脚本实体：character/scene/prop 存实体 id，keyframe/clip 存 shot id。
    # 历史上前端靠「类型::名称」关联，改名/同名时会错配；改为按稳定 ID 关联。
    entity_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ref_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # 锁定功能已废弃（2026-11 流程简化）：字段保留仅为兼容历史数据，
    # 不再有任何写入路径（lock/unlock 端点已删除），恒为 False，
    # 且不参与任何操作限制或阶段门禁判定。
    locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    validity: Mapped[str] = mapped_column(String(16), nullable=False, default="current", server_default="current")
    input_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 图片质量检查（P3）：pending=待检查 / passed=通过 / failed=失败；issues 记录具体问题
    quality_status: Mapped[str | None] = mapped_column(String(16), nullable=True, default="pending", server_default="pending")
    quality_issues: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # ── 人工审核（Phase D）：审核结论绑定在资产行上，一行就是一个版本 ──
    # 新版本行的 review_status 天然为 NULL（未审核），旧审核不会被继承。
    # NULL=未审核 / approved / rejected / revision_required。
    # 仅 character / scene / prop / keyframe 参与审核，其他资产类型恒为 NULL。
    # 注意：项目级遗留字段 Project.assets_review_status 不参与任何判定。
    review_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 单用户系统先写 "user"；通过对话审核时写 "user:chat"。
    reviewer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 同一实体（同 project + name 序列）第几轮审核，用于限制反复驳回的次数。
    review_round: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 仅分镜图使用：审核通过时该镜头绑定的参考资产 id 列表（AssetRef.asset_id），
    # 用于判断"审核之后参考资产有没有被替换"（审核过期）。
    review_refs: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


Index("ix_asset_project_type_validity", Asset.__table__.c.project_id, Asset.__table__.c.asset_type, Asset.__table__.c.validity)
# 版本历史查询：filter(project_id, name).order_by(version) —— 现有索引只能消掉
# project_id，name 与 version 仍要回表过滤 + 临时排序。
Index("ix_asset_project_name_version", Asset.__table__.c.project_id, Asset.__table__.c.name, Asset.__table__.c.version)
# 实体关联查询：按 (project, entity_type, entity_id) 直接取当前资产
Index("ix_asset_entity", Asset.__table__.c.project_id, Asset.__table__.c.entity_type, Asset.__table__.c.entity_id)
# 版本号唯一性兜底：应用层「查最大值 + 1」在并发替换/回滚时可能算出同一版本号，
# 数据库层必须拒绝重复 (project_id, asset_type, name, version)，避免时间线出现重复行。
Index(
    "uq_asset_project_type_name_version",
    Asset.__table__.c.project_id,
    Asset.__table__.c.asset_type,
    Asset.__table__.c.name,
    Asset.__table__.c.version,
    unique=True,
)
# 审核队列：按项目筛 review_status（Phase D）
Index("ix_asset_review_status", Asset.__table__.c.review_status)


class AssetRef(Base):
    """镜头-资产绑定：只表达引用关系，不用于判断产物是否具备。"""

    __tablename__ = "asset_ref"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.asset_ref_id)
    shot_id: Mapped[str] = mapped_column(String(32), ForeignKey("shot.id"), nullable=False, index=True)
    asset_id: Mapped[str] = mapped_column(String(32), ForeignKey("asset.id"), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    source_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AssetReviewLog(Base):
    """资产审核历史（只追加）：每次审核动作一行，审计轨迹独立于资产当前状态。

    ``Asset.review_status`` 只保留「当前结论」，旧轮次被覆盖后不可查；
    本表记录每一轮的 action / reviewer / comment / 轮次 / 时间，支持回看完整审核历史。
    """

    __tablename__ = "asset_review_log"
    __table_args__ = (
        Index("ix_arl_asset_created", "asset_id", "created_at"),
        Index("ix_arl_project_created", "project_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: ids.new_id("arl"))
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("project.id"), nullable=False)
    asset_id: Mapped[str] = mapped_column(String(32), ForeignKey("asset.id"), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    review_status: Mapped[str] = mapped_column(String(20), nullable=False)
    reviewer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_round: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Workflow(TimestampMixin, Base):
    """工作流：可插拔能力单元。"""

    __tablename__ = "workflow"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.workflow_id)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # 展示名与搜索别名（P1）：name 为上传时的展示名，alias 供搜索/旧名兼容
    alias: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 上传原始文件名与定义指纹（P1）：溯源用，不参与唯一性判定
    original_filename: Mapped[str | None] = mapped_column(String(300), nullable=True)
    file_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    workflow_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # 模型类型（细分大类）：前端按它选择具体工作流，取值与
    # app/api/v1/workflows.py 的 _CLASSIFICATION_GROUPS 细分键保持一致，
    # 例如 image_text_to_image / image_image_to_image /
    # video_reference_to_video / video_first_last_frame / video_text_to_video / tts。
    # 写入时以 capabilities.normalize() 的推导结果为准，不允许与 JSON 实际能力冲突。
    model_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    trigger: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    capabilities: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    definition: Mapped[dict] = mapped_column(JSON, nullable=False)
    parsed_schema: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # P2：当前生效版本指针 + 生命周期状态（draft/published/disabled）
    current_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="published", server_default="published")
    validation_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unchecked", server_default="unchecked")
    runtime_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unchecked", server_default="unchecked")
    # 描述来源：seed（内置播种）/ user（用户修改），用于 Seed 不覆盖用户描述
    description_source: Mapped[str | None] = mapped_column(String(16), nullable=True)


# 工作流选择：filter(workflow_type, is_default) / order_by(is_default, is_builtin, created_at)
# 原为全表扫描（workflow 表此前只有主键索引）。
Index("ix_workflow_type_default", Workflow.__table__.c.workflow_type, Workflow.__table__.c.is_default)
Index("ix_workflow_type_created", Workflow.__table__.c.workflow_type, Workflow.__table__.c.created_at)
# 按「类型 + 模型类型」筛选工作流（前端选择器按 model_type 取候选）。
Index("ix_workflow_type_model", Workflow.__table__.c.workflow_type, Workflow.__table__.c.model_type)


class WorkflowVersion(Base):
    """工作流版本：定义一经发布不可修改（P2，补 docs/API.md:431 的承诺）。

    历史任务用 `job.workflow_version`（整数）+ 本表 `unique(workflow_id, version)`
    精确定位当时的定义，因此修改工作流不会再改变历史任务的语义。
    """

    __tablename__ = "workflow_version"
    __table_args__ = (UniqueConstraint("workflow_id", "version", name="uq_workflow_version_wf_version"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(String(32), ForeignKey("workflow.id"), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    definition: Mapped[dict] = mapped_column(JSON, nullable=False)
    file_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parsed_schema: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    schema_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    parser_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    validation_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unchecked", server_default="unchecked")
    runtime_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unchecked", server_default="unchecked")
    dependency_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    changelog: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Job(Base):
    """任务：生成/解析/合成/导出执行单元。"""

    __tablename__ = "job"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.job_id)
    # 系列剧本任务在确认前还没有生产项目，允许为空；其余生产任务仍然必须有项目
    project_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("project.id"), nullable=True
    )
    shot_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("shot.id"), nullable=True)
    job_type: Mapped[str] = mapped_column(String(32), nullable=False)
    workflow_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("workflow.id"), nullable=True)
    workflow_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued", server_default="queued")
    prompt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    request_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    submission_state: Mapped[str] = mapped_column(String(24), nullable=False, default="not_submitted", server_default="not_submitted")
    input_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    event_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


Index("ix_job_project_status", Job.__table__.c.project_id, Job.__table__.c.status)
Index("ix_job_prompt_id", Job.__table__.c.prompt_id)
Index("ix_job_status_type", Job.__table__.c.status, Job.__table__.c.job_type)
Index("ix_job_created_at", Job.__table__.c.created_at)
Index("ix_job_status_priority", Job.__table__.c.status, Job.__table__.c.priority)
# 列表页/项目页按 project_id 过滤后按 created_at 倒序分页：现有
# ix_job_project_status 只能消掉过滤，ORDER BY 仍走临时 B-Tree。
Index("ix_job_project_created", Job.__table__.c.project_id, Job.__table__.c.created_at)
# 任务中心按状态筛选 + 时间倒序（status + created_at 同序，避免临时排序）。
Index("ix_job_status_created", Job.__table__.c.status, Job.__table__.c.created_at)
# 按镜头反查任务（进度/重拍/状态推导）：全表扫描热点。
Index("ix_job_shot_id", Job.__table__.c.shot_id)
# 今日统计按 finished_at 过滤（stats 每 5s 轮询）。
Index("ix_job_status_finished", Job.__table__.c.status, Job.__table__.c.finished_at)
# 增量补齐 list_jobs(updated_since_seq) 走 event_seq 升序：原为全表扫描。
Index("ix_job_event_seq", Job.__table__.c.event_seq)
# 任务中心按类型筛选 + 时间倒序（job_type + created_at 同序，避免临时排序）。
Index("ix_job_type_created", Job.__table__.c.job_type, Job.__table__.c.created_at)


class ParseVersion(Base):
    """解析版本。"""

    __tablename__ = "parse_version"
    __table_args__ = (UniqueConstraint("project_id", "version", name="uq_parse_version_project_version"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.parse_version_id)
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("project.id"), nullable=False, index=True)
    script_version_id: Mapped[str] = mapped_column(String(32), ForeignKey("script_version.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="candidate", server_default="candidate")
    diff_summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # script-agent 口径锁定：首批解析成功后锁定总集数；script_hash 变化则口径失效
    total_episodes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    script_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 批次完整性独立列（从 diff_summary JSON 提升，便于查询与准入判断）
    completion_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    expected_episodes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    parsed_episodes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    successful_batches: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed_batches: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coverage_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DependencyRef(Base):
    """依赖关系（权威来源）：上游版本变化驱动下游失效传播。"""

    __tablename__ = "dependency_ref"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.dependency_ref_id)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(String(32), nullable=False)
    source_version: Mapped[int] = mapped_column(Integer, nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(String(32), nullable=False)
    dependency_role: Mapped[str] = mapped_column(String(24), nullable=False)
    validity: Mapped[str] = mapped_column(String(16), nullable=False, default="current", server_default="current")


Index("ix_dependency_ref_target", DependencyRef.__table__.c.target_type, DependencyRef.__table__.c.target_id)


class JobInputRef(Base):
    """任务输入参考图（多图参考重新生成工作台 V1）。

    把每次任务实际装配的参考图结构化落库，作为任务输入快照的可查询索引：
    - slot_param：工作流槽位参数名（如 ref_identity / ref_scene / ref_prev_frame）
    - input_key：工作流真实输入键（如 ref_images.ref_image_2），照抄能力声明
    - asset_id / asset_version：参考图资产与其版本，用于追溯与失效判断
    - role：实体角色（character / scene / prop / keyframe / prev_frame）
    - required：是否必需槽位，必需槽位不可被用户移除
    - semantic：reference 表示参考图语义，frame_constraint 表示帧约束语义
    - enabled：本次任务是否实际注入该槽位
    """

    __tablename__ = "job_input_ref"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.job_input_ref_id)
    job_id: Mapped[str] = mapped_column(String(32), ForeignKey("job.id"), nullable=False)
    slot_param: Mapped[str] = mapped_column(String(48), nullable=False)
    input_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    asset_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    asset_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    role: Mapped[str | None] = mapped_column(String(24), nullable=True)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    semantic: Mapped[str] = mapped_column(
        String(24), nullable=False, default="reference", server_default="reference"
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


Index("ix_job_input_ref_job", JobInputRef.__table__.c.job_id)
Index("ix_job_input_ref_asset", JobInputRef.__table__.c.asset_id)


class JobEvent(Base):
    """事件 outbox：任务状态与事件同事务写入，提交前禁止发布。"""

    __tablename__ = "job_event"

    event_seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(32), ForeignKey("job.id"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# 事件查询恒为 (job_id, event_type) 组合 + event_seq 倒序取最新一条
# （progress 换算、agent.llm_delta 回放）：只建 event_type 单列没有收益，
# 因为所有调用点都同时约束 job_id；复合索引才能同时消掉过滤与排序。
Index("ix_job_event_job_type_seq", JobEvent.__table__.c.job_id,
      JobEvent.__table__.c.event_type, JobEvent.__table__.c.event_seq)


class UploadRecord(Base):
    """上传记录：本地文件到 ComfyUI 文件名的映射。"""

    __tablename__ = "upload_record"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.upload_record_id)
    comfy_filename: Mapped[str] = mapped_column(String(300), nullable=False)
    local_path: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Composition(Base):
    """合成产物：每次 compose 调用创建一条记录。"""

    __tablename__ = "composition"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.composition_id)
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("project.id"), nullable=False)
    episode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="composing", server_default="composing")
    stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    duration: Mapped[float | None] = mapped_column(Float, nullable=True)
    srt_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    source_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    warnings: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


Index("ix_composition_project_episode_stale", Composition.__table__.c.project_id, Composition.__table__.c.episode, Composition.__table__.c.stale)


class Export(Base):
    """导出记录：每次 export 调用创建一条记录。"""

    __tablename__ = "export"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=ids.export_id)
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("project.id"), nullable=False)
    composition_id: Mapped[str] = mapped_column(String(32), ForeignKey("composition.id"), nullable=False)
    format: Mapped[str] = mapped_column(String(8), nullable=False, default="mp4", server_default="mp4")
    delivery_profile: Mapped[str] = mapped_column(String(16), nullable=False, default="standard", server_default="standard")
    file_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="exporting", server_default="exporting")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


# 进度查询：filter(composition_id, status.in_(...)) 原为全表扫描。
Index("ix_export_composition_status", Export.__table__.c.composition_id, Export.__table__.c.status)
