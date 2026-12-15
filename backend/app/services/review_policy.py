"""项目级人工审核开关（Phase D D1）。

存储：`project.settings["review_policy"] = {"asset_review": bool, "keyframe_review": bool, "updated_at": iso}`。
- settings 中**没有这个键时视为两项都关闭**：所有存量项目自动保持现状，不需要数据迁移。
- 新建项目按 `settings.review_policy_new_project_default` 写入（默认开启）；
  对话随手生成用的草稿项目固定两项关闭（草稿项目没有生产流程）。
- 开关只决定门禁是否读取审核字段，不改变生成逻辑本身；关闭时零行为变化。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Asset, Character, Project, Prop, Scene
from app.services.workspace_event import write_workspace_event

SETTINGS_KEY = "review_policy"
REVIEW_STATUS_APPROVED = "approved"


@dataclass(frozen=True)
class ReviewPolicy:
    asset_review: bool = False
    keyframe_review: bool = False

    @property
    def any_enabled(self) -> bool:
        return self.asset_review or self.keyframe_review

    def to_dict(self) -> dict[str, bool]:
        return {"asset_review": self.asset_review, "keyframe_review": self.keyframe_review}


def get_review_policy(project: Project | None) -> ReviewPolicy:
    """读取项目审核开关；缺少键或结构异常时按「全部关闭」处理。"""
    if project is None:
        return ReviewPolicy()
    raw = (project.settings or {}).get(SETTINGS_KEY)
    if not isinstance(raw, dict):
        return ReviewPolicy()
    return ReviewPolicy(
        asset_review=bool(raw.get("asset_review")),
        keyframe_review=bool(raw.get("keyframe_review")),
    )


def new_project_policy() -> ReviewPolicy:
    """正式新建项目的默认开关（配置项，默认开启）。"""
    default = bool(get_settings().review_policy_new_project_default)
    return ReviewPolicy(asset_review=default, keyframe_review=default)


def draft_project_policy() -> ReviewPolicy:
    """草稿项目（随手生成）固定关闭：没有生产流程，审核只会造成卡点。"""
    return ReviewPolicy()


def policy_settings(policy: ReviewPolicy) -> dict[str, bool]:
    return policy.to_dict()


def apply_policy_to_settings(project: Project, policy: ReviewPolicy) -> None:
    """把开关写入 project.settings（调用方负责 commit）。"""
    settings = dict(project.settings or {})
    settings[SETTINGS_KEY] = {
        **policy_settings(policy),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    project.settings = settings


def set_review_policy(
    db: Session,
    project: Project,
    *,
    asset_review: bool,
    keyframe_review: bool,
) -> ReviewPolicy:
    """写入开关并发 review.policy_updated 事件；本函数不 commit。"""
    policy = ReviewPolicy(asset_review=bool(asset_review), keyframe_review=bool(keyframe_review))
    apply_policy_to_settings(project, policy)
    write_workspace_event(
        db,
        "review.policy_updated",
        project_id=project.id,
        payload={"project_id": project.id, **policy.to_dict()},
    )
    db.flush()
    return policy


def _pending_review(asset: Asset | None) -> bool:
    return asset is not None and asset.validity == "current" and asset.review_status != REVIEW_STATUS_APPROVED


def compute_enable_impact(db: Session, project_id: str) -> dict[str, int]:
    """开启审核前的影响评估：有多少 current 资产 / 分镜图会立即变为待审核。

    只统计「已经生成完成」的对象；尚未生成或版本失效的不计入（它们本来就被门禁拦着）。
    """
    pending_assets = 0
    for c in db.query(Character).filter(Character.project_id == project_id).all():
        if _pending_review(db.get(Asset, c.portrait_asset_id) if c.portrait_asset_id else None):
            pending_assets += 1
    for sc in db.query(Scene).filter(Scene.project_id == project_id).all():
        if _pending_review(db.get(Asset, sc.baseline_asset_id) if sc.baseline_asset_id else None):
            pending_assets += 1
    # 道具必需性口径与 assets_gate 保持一致：只看 anchor_required=True
    # （该字段由 script_parse 步骤 6.0 按「是否被任一镜头引用」回填）。
    for p in db.query(Prop).filter(Prop.project_id == project_id, Prop.anchor_required.is_(True)).all():
        if _pending_review(db.get(Asset, p.anchor_asset_id) if p.anchor_asset_id else None):
            pending_assets += 1

    keyframes = (
        db.query(Asset)
        .filter(
            Asset.project_id == project_id,
            Asset.asset_type == "keyframe",
            Asset.validity == "current",
        )
        .all()
    )
    pending_keyframes = sum(1 for a in keyframes if a.review_status != REVIEW_STATUS_APPROVED)

    return {"pending_assets": pending_assets, "pending_keyframes": pending_keyframes}
