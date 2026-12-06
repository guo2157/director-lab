"""音乐小工具任务模型。

V1 约束（docs/music/音乐模块开发确认文档.md）：
- 独立表，不写入 Job / Workflow / Asset，避免污染主业务队列与资产库；
- 由 worker 主循环在无主业务任务时认领，共用同一线程池与 ComfyUI 实例池；
- 历史记录按 fingerprint 覆盖：同歌词/风格再次提交只换 seed 重新生成。
"""
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class MusicTask(Base, TimestampMixin):
    __tablename__ = "music_task"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # 机器级持久标识（app/core/machine.py）：历史列表 / 计数 / 淘汰 / 指纹查重都按它收口；
    # 同一后端实例下所有浏览器共享同一份历史。旧行由启动回填补齐，不再写 NULL。
    machine_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    # 前端会话标识：已废弃，仅保留列兼容旧数据，不再参与历史过滤（不参与鉴权）
    session_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)

    # 内容指纹：歌词 + Caption + 时长 + 解码模式等，不含 seed；用于「重新生成」覆盖同一条历史
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    # 歌曲名称（用户填写，可留空；历史记录优先展示）
    title: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    lyrics: Mapped[str] = mapped_column(Text, nullable=False, default="")
    caption: Mapped[str] = mapped_column(Text, nullable=False, default="")
    style: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    mood: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    vocal_gender: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    free_text: Mapped[str] = mapped_column(Text, nullable=False, default="")

    duration_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=60.0)
    seed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tiled_decode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # queued / running / succeeded / failed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued", index=True)
    progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    prompt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    instance_url: Mapped[str | None] = mapped_column(String(256), nullable=True)

    audio_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    waveform_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
