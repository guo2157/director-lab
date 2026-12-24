"""数字人档案库（DigitalAvatarProfile）模型。

方案 §8：把「反复用同一个数字人」沉淀为档案——保存人物完整画面 / 人物身份图 / 场景基准，
以及默认音色和视觉约束，避免每次口播从零上传、从零猜。

- composite_path：已经包含人物与背景的完整画面，可直接作为母版（不重绘）；
- portrait_path：人物身份图，与场景图融合时使用；
- default_scene_path：可选默认场景基准图；
- engine / engine_metadata_json：生成引擎与扩展参数（如 LoRA 版本），便于后续切换引擎；
- status：ready（可用）/ draft（缺关键素材）/ review_required（素材过期或需复核）。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models import ids
from app.models.base import Base, TimestampMixin


def avatar_profile_id() -> str:
    return ids.new_id("dap")


class DigitalAvatarProfile(Base, TimestampMixin):
    __tablename__ = "digital_avatar_profile"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=avatar_profile_id)
    machine_id: Mapped[str] = mapped_column(String(32), nullable=False, default="", index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)

    # 素材路径（media_dir 相对或绝对，统一走 stored_path 解析）
    composite_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    portrait_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    default_scene_path: Mapped[str | None] = mapped_column(String(512), nullable=True)

    voice_library_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    visual_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")

    engine: Mapped[str] = mapped_column(String(32), nullable=False, default="qwen_image")
    engine_metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")

    # ready / draft / review_required
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ready", index=True)
    # 素材过期时间（临时上传素材的保留期），None 表示长期
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 软删除标记：被作品引用的档案不物理删除
    archived: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


def digital_shot_id() -> str:
    return ids.new_id("dsh")


def digital_caption_id() -> str:
    return ids.new_id("dcp")


class DigitalShot(Base, TimestampMixin):
    """语义镜头（时间线单位），与 H3 的 10 秒技术分段解耦（方案 §5.4）。"""

    __tablename__ = "digital_shot"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=digital_shot_id)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    shot_type: Mapped[str] = mapped_column(String(16), nullable=False, default="presenter")
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    script_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    visual_brief: Mapped[str] = mapped_column(Text, nullable=False, default="")
    caption_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    asset_requests_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # planned / generating / ready / failed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="planned", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_snapshot: Mapped[str] = mapped_column(Text, nullable=False, default="")
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    workflow_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    image_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    video_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class DigitalCaption(Base, TimestampMixin):
    """字幕（与口播视频轨分离，方案 §5.5）。"""

    __tablename__ = "digital_caption"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=digital_caption_id)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    shot_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    style_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    enabled: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # tts / asr / manual / estimated
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="estimated")
    confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)
