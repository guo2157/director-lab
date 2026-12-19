"""系列公共素材库：人工从某一集资产中收录、供后续集复用的图片快照。

与 `series_assets`（跨集身份）不同，本表只保存一张自包含的图片副本：
- 收录是人工动作，名称由用户确认；
- 引入到某一集时复制成本集 Project 的独立资产，之后互不联动；
- 删除本表条目不会影响任何已引入的集。
"""
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models import ids
from app.models.base import Base

# 可收录的资产类型（与单集资产库保持一致）
SERIES_LIBRARY_ASSET_TYPES: tuple[str, ...] = ("character", "scene", "prop")


class SeriesLibraryAsset(Base):
    """系列公共素材条目：名称 + 类型 + 一张图（系列私有副本）。"""

    __tablename__ = "series_library_assets"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=ids.series_library_asset_id
    )
    series_id: Mapped[str] = mapped_column(String(32), ForeignKey("series.id"), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # 去空白/全半角/大小写后的名称，同名自动引入与判重都按它比较
    normalized_name: Mapped[str] = mapped_column(String(200), nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    thumb_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    source_episode_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_asset_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 角色音色快照（仅 character；新集同名引入角色时自动继承，不追溯已引入的集）
    # voice_mode: preset（系统预设）/ clone（参考音频克隆）/ design（提示词生成）
    voice_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    voice_library_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    voice_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    voice_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    voice_language: Mapped[str | None] = mapped_column(String(32), nullable=True)
    voice_design_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    voice_seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    voice_reference_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    voice_reference_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    voice_reference_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 自动生成试听音频与试听台词（仅 design；试听音频为系列私有副本）
    voice_audition_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    voice_audition_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "series_id",
            "asset_type",
            "normalized_name",
            name="uq_series_library_series_type_name",
        ),
        Index("ix_series_library_list", "series_id", "asset_type"),
    )
