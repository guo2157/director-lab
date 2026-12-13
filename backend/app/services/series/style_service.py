"""系列级生产配置：风格配置规范化、旧字段派生、画幅锁定判定。"""
from __future__ import annotations

from typing import Any

from app.services.style_config import (
    TARGET_AUDIENCES,
    VISUAL_STYLES,
    normalize_style_config,
)

from .. import errors

ASPECT_RATIOS: tuple[str, ...] = ("9:16", "16:9", "1:1")


def normalize_series_style(raw: Any) -> dict:
    return normalize_style_config(raw)


def derive_legacy_fields(style_config: Any) -> dict[str, str | None]:
    """genre / style / target_audience 只由服务层从 style_config 派生（展示名）。"""
    cfg = normalize_series_style(style_config)
    genre_tags = cfg.get("genre_tags") or []
    visual = VISUAL_STYLES.get(cfg.get("visual_style") or "", {})
    audience = TARGET_AUDIENCES.get(cfg.get("target_audience") or "", {})
    return {
        "genre": (genre_tags[0] if genre_tags else None),
        "style": visual.get("label"),
        "target_audience": audience.get("label"),
    }


def ensure_aspect_ratio(value: str | None) -> str:
    if value is None:
        return "9:16"
    if value not in ASPECT_RATIOS:
        raise errors.invalid_request(f"画幅须为 {ASPECT_RATIOS} 之一")
    return value


def assert_aspect_ratio_editable(has_started_production: bool) -> None:
    if has_started_production:
        raise errors.series_aspect_ratio_locked()
