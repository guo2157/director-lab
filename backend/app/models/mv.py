"""MV（音乐转视频）任务模型：主任务 + 分段子任务。

V1 约束（docs/music/MV模块开发确认文档.md）：
- 独立表，不写入 Job / Workflow / Asset / 审核表，不注册进资产库；
- 主任务与子任务分表，状态机显式落库（不能只用百分比）；
- 历史按 machine_id 隔离，上限 mv_history_limit（默认 10），覆盖需用户确认；
- 关键帧与视频段中间产物在任务生命周期内保留，支持只重试失败段。
"""
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class MvTask(Base, TimestampMixin):
    __tablename__ = "mv_task"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # 机器级持久标识（与音乐模块共用 app/core/machine.py）
    machine_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)

    # upload（用户上传） / music（音乐小工具历史）
    audio_source: Mapped[str] = mapped_column(String(16), nullable=False, default="upload")
    # 引用音乐来源（audio_source=music 时）：音乐任务 id 与标题，用于页面回显
    music_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    music_title: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 创建时已复制到 MV 任务目录，之后不依赖音乐模块文件
    audio_path: Mapped[str] = mapped_column(String(512), nullable=False)
    audio_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    audio_duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    audio_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # 画面风格 / 视觉基调（预设风格标签+描述），整支 MV 的统一视觉基调
    theme: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 数字人档案外观描述快照（建任务时从档案 visual_prompt 复制，后续修改档案不影响历史任务）
    appearance_prompt: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    # 歌词原文（必填；上传音频手动填写，音乐历史来源自动带入且可修改）
    lyrics: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 参考图存储路径 JSON 数组（已按哈希排序，供指纹与执行器使用）
    reference_paths: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    reference_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # 参考图角色清单 JSON：[{role, path}]，与 reference_paths 同序；旧任务为空，读取时按历史规则推断
    reference_manifest: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    # legacy（按张数推断角色）/ roles（显式声明角色）
    input_schema_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="legacy", server_default="legacy"
    )
    # 数字人母版审核方式：manual（默认等用户确认）/ auto（生成完自动继续）
    review_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="auto", server_default="auto"
    )

    # machine_id + audio_hash + reference_hash + theme (+ 旧任务无歌词时不含 lyrics)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    # queued / generating_keyframes / awaiting_keyframe_confirmation /
    # generating_segments / concatenating / succeeded / failed
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    segment_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 切片目标时长与目标帧数（与 H3 档位绑定，见文档 §2）
    segment_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=15.0)
    segment_frames: Mapped[int] = mapped_column(Integer, nullable=False, default=362)

    # 「重新生成全部关键帧」累计次数：达到 mv_keyframe_max_attempts 后需 force 二次确认
    keyframe_regenerate_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    task_type: Mapped[str] = mapped_column(String(16), nullable=False, default="mv", server_default="mv")
    aspect_ratio: Mapped[str] = mapped_column(String(8), nullable=False, default="16:9", server_default="16:9")
    audio_ref_enabled: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # 兼容字段：早期设想「保留 H3 生成音轨」。当前成片始终剥离段内音轨后 mux 用户原始
    # 完整歌曲（executor 拼接阶段 -an + mux_audio），该开关不产生任何导出分支；
    # 保留读写以兼容旧请求与旧记录，前端不提供实际上不起作用的开关。
    keep_bgm: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    singer_image_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    expression_style: Mapped[str] = mapped_column(String(32), nullable=False, default="natural", server_default="natural")
    output_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    output_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MvAsset(Base, TimestampMixin):
    """MV 内部形象参考图（角色定妆图 / 场景基准图 / 道具锚定图）。

    与主资产库完全隔离（docs/music/MV模块开发确认文档.md §1）：不写 Asset /
    Character / Scene / Prop 表，仅服务于本 MV 任务关键帧的角色一致性。
    从主题 LLM 提取后在生成关键帧前产出，作为关键帧的参考图注入。
    """

    __tablename__ = "mv_asset"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    task_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("mv_task.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # character / scene / prop
    asset_type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # 外观 / 空间 / 道具描述，用于生成资产图提示词
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    image_path: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # pending / generating / succeeded / failed
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    prompt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    instance_url: Mapped[str | None] = mapped_column(String(256), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DigitalAudioJob(Base, TimestampMixin):
    """数字人口播 TTS 音频任务 + 可提交草稿（持久化）。

    取代只在进程内 `mv_progress._DIGITAL_AUDIO` 保存 job 状态的做法：
    - 后端重启后仍能读到最终状态与产物（不会 404）；
    - 未消费且未过期的草稿音频受孤儿清理保护（`audio_jobs.protected_upload_names`）；
    - 草稿被任务消费时写 `consumed_at` / `consumed_by_task_id`，过期由 `expires_at` 表达。
    """

    __tablename__ = "digital_audio_job"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    machine_id: Mapped[str] = mapped_column(String(32), nullable=False, default="", index=True)

    # running / succeeded / failed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running", index=True)
    stage: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 请求参数（文案/音色/工作流）与最终结果（audio_id/audio_url/effective_params…）JSON
    request_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    result_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")

    # 草稿音频：uploads_dir 下的文件名（digital_tts_<hex>.wav）
    audio_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    audio_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    consumed_by_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)


class MvSegment(Base, TimestampMixin):
    __tablename__ = "mv_segment"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    task_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("mv_task.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)

    # 音频区间：end_ms - start_ms 为真实音频时长（末段可能小于生成时长）
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    target_frames: Mapped[int] = mapped_column(Integer, nullable=False)

    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    lyric_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    keyframe_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    video_path: Mapped[str | None] = mapped_column(String(512), nullable=True)

    prompt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    instance_url: Mapped[str | None] = mapped_column(String(256), nullable=True)

    # pending / generating_keyframe / keyframe_ready / generating_video / succeeded / failed
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
