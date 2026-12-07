"""MV（音乐转视频）任务模型：主任务 + 分段子任务。

V1 约束（docs/music/MV模块开发确认文档.md）：
- 独立表，不写入 Job / Workflow / Asset / 审核表，不注册进资产库；
- 主任务与子任务分表，状态机显式落库（不能只用百分比）；
- 历史按 machine_id 隔离，上限 mv_history_limit（默认 5），覆盖需用户确认；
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
    # 创建时已复制到 MV 任务目录，之后不依赖音乐模块文件
    audio_path: Mapped[str] = mapped_column(String(512), nullable=False)
    audio_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    audio_duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    audio_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # 全局主题 / 氛围描述
    theme: Mapped[str] = mapped_column(Text, nullable=False)
    # 参考图存储路径 JSON 数组（已按哈希排序，供指纹与执行器使用）
    reference_paths: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    reference_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    # machine_id + audio_hash + reference_hash + theme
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
    output_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    output_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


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
