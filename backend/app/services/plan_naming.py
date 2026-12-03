"""资产计划命名与路径（单一权威来源）。

从 asset_plan.py 拆出，只负责「名称/路径如何生成」，不碰数据库与提示词：
- 名称固定：{类型前缀}_{语义片段}_{8 位短哈希}，一经生成永不修改；
  分镜图/分镜视频额外带镜头序号，便于人工核对；
- 路径固定：data/media/plans/{project_id}/{asset_key}.png|mp4，生成前即确定。
"""
import hashlib
import re
from pathlib import Path

from app.core.config import get_settings

PLAN_PREFIX = {"character": "chr", "scene": "scn", "prop": "prp", "keyframe": "kf", "clip": "clip"}
PLAN_EXT = {"character": ".png", "scene": ".png", "prop": ".png", "keyframe": ".png", "clip": ".mp4"}


def _slug(text: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", text or "").strip("_").lower()
    return s[:24]


def _short(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:8]


def make_asset_key(plan_type: str, name: str, salt: str, seq: int | None = None) -> str:
    """生成固定唯一名称；salt 用于稳定区分同项目内同名实体。"""
    prefix = PLAN_PREFIX[plan_type]
    slug = _slug(name)
    digest = _short(f"{salt}|{name}|{plan_type}")
    if seq is not None:
        return f"{prefix}_{slug}_{seq:03d}_{digest}" if slug else f"{prefix}_{seq:03d}_{digest}"
    return f"{prefix}_{slug}_{digest}" if slug else f"{prefix}_{digest}"


def make_media_path(project_id: str, asset_key: str, plan_type: str) -> str:
    root = Path(get_settings().media_dir) / "plans" / project_id
    return str(root / f"{asset_key}{PLAN_EXT[plan_type]}")


def make_asset_media_path(project_id: str, stem: str, ext: str = ".png") -> str:
    """非计划类资产（如角色-道具组合图）的集中路径生成。

    与 make_media_path 同一套目录规则，避免调用方手写 ``data/media/xxx``
    字符串模板——迁移存储目录时只需改这一处。
    """
    root = Path(get_settings().media_dir) / "plans" / project_id
    return str(root / f"{stem}{ext}")
