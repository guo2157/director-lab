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
