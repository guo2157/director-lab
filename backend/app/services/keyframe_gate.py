"""分镜图门禁（Phase D D4）：从 generate.py 原样迁出的服务层判定。

规则（Phase C 原样保留）：
- 每个镜头必须有**当前有效**（validity=current）且来源任务 succeeded 的分镜图；
- 文件必须在磁盘上真实存在。

Phase D 新增（仅 keyframe_review 开关开启时）：
- 该分镜图资产行 review_status 必须为 approved；
- 审核不能过期：审核时记录的 review_refs 中任一参考资产已不是 current，
  说明分镜图是用旧版本角色/场景/道具画的 → reason=keyframe_review_stale。

开关关闭时完全不读取审核字段，结果与 Phase C 完全一致。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models import Asset, Job, Project, Scene, Shot
from app.services import errors
from app.services.assets_gate import media_file_exists
from app.services.review_policy import REVIEW_STATUS_APPROVED, get_review_policy

REASON_MISSING = "keyframe_missing"
REASON_PENDING = "keyframe_pending_review"
REASON_REJECTED = "keyframe_review_rejected"
REASON_STALE = "keyframe_review_stale"
REVIEW_BLOCK_REASONS = {REASON_PENDING, REASON_REJECTED, REASON_STALE}


@dataclass
class KeyframeShotBlocker:
    shot_id: str
    reason: str
    detail: str
    asset_id: str | None = None
    review_status: str | None = None

    def to_dict(self) -> dict:
        return {
            "shot_id": self.shot_id,
            "reason": self.reason,
            "detail": self.detail,
            "asset_id": self.asset_id,
            "review_status": self.review_status,
        }


@dataclass
class KeyframeGateResult:
    ready: bool
    blockers: list[KeyframeShotBlocker] = field(default_factory=list)
    review_enabled: bool = False


def _resolve_project_id(db: Session, project_id: str | None, shot_ids: list[str]) -> str | None:
    if project_id:
        return project_id
    row = (
        db.query(Scene.project_id)
        .join(Shot, Shot.scene_id == Scene.id)
        .filter(Shot.id.in_(shot_ids))
        .first()
    )
    return row[0] if row else None


def _stale_detail(db: Session, asset: Asset) -> str | None:
    """审核时绑定的参考资产是否已被替换；返回过期说明或 None。"""
    refs = asset.review_refs or {}
    ref_ids = refs.get("asset_ids") if isinstance(refs, dict) else None
    if not ref_ids:
        return None
    for ref_id in ref_ids:
        ref = db.get(Asset, ref_id)
        if ref is not None and ref.validity == "current":
            continue
        if ref is None:
            return f"参考资产 {ref_id} 已不存在"
        replacement = (
            db.query(Asset)
            .filter(
                Asset.project_id == ref.project_id,
                Asset.asset_type == ref.asset_type,
                Asset.name == ref.name,
                Asset.validity == "current",
            )
            .order_by(Asset.version.desc())
            .first()
        )
        if replacement is not None and replacement.id != ref.id:
            return f"参考资产「{ref.name}」已从 v{ref.version} 替换为 v{replacement.version}"
        return f"参考资产「{ref.name}」（v{ref.version}）已失效"
    return None


def evaluate_keyframe_gate(
    db: Session,
    project_id: str | None,
    shot_ids: list[str],
) -> KeyframeGateResult:
    """逐镜判定分镜图是否可用于生成视频（只读，不缓存）。"""
    result = KeyframeGateResult(ready=True)
    if not shot_ids:
        return result
    project_key = _resolve_project_id(db, project_id, shot_ids)
    project = db.get(Project, project_key) if project_key else None
    policy = get_review_policy(project)
    result.review_enabled = policy.keyframe_review

    rows = (
        db.query(Asset, Job.shot_id)
        .join(Job, Job.id == Asset.source_job_id)
        .filter(
            Job.shot_id.in_(shot_ids),
            Job.status == "succeeded",
            Asset.asset_type == "keyframe",
            Asset.validity == "current",
        )
        .all()
    )
    ready: dict[str, Asset] = {}
    for asset, shot_id in rows:
        if shot_id:
            ready[shot_id] = asset

    for shot_id in shot_ids:
        asset = ready.get(shot_id)
        if asset is None or not media_file_exists(asset.file_path):
            result.blockers.append(
                KeyframeShotBlocker(
                    shot_id,
                    REASON_MISSING,
                    "缺少有效分镜图（文件不存在或来源任务未成功）",
                )
            )
            continue
        if not policy.keyframe_review:
            continue
        status = asset.review_status
        if status in ("rejected", "revision_required"):
            comment = (asset.review_comment or "").strip()
            result.blockers.append(
                KeyframeShotBlocker(
                    shot_id,
                    REASON_REJECTED,
                    f"分镜图审核未通过：{comment}" if comment else "分镜图审核未通过",
                    asset.id,
                    status,
                )
            )
        elif status != REVIEW_STATUS_APPROVED:
            result.blockers.append(
                KeyframeShotBlocker(
                    shot_id, REASON_PENDING, "分镜图待审核", asset.id, status
                )
            )
        else:
            stale = _stale_detail(db, asset)
            if stale:
                result.blockers.append(
                    KeyframeShotBlocker(shot_id, REASON_STALE, stale, asset.id, status)
                )

    result.ready = not result.blockers
    return result


def assert_keyframe_gate(
    db: Session,
    project_id: str | None,
    shot_ids: list[str],
) -> KeyframeGateResult:
    """未就绪时抛出与原 _check_keyframe_ready 相同的 AppError(keyframe_not_ready, 409)。"""
    result = evaluate_keyframe_gate(db, project_id, shot_ids)
    if result.ready:
        return result
    ids = ", ".join(b.shot_id for b in result.blockers[:10])
    suffix = " 等" if len(result.blockers) > 10 else ""
    if all(b.reason in REVIEW_BLOCK_REASONS for b in result.blockers):
        message = (
            f"存在分镜图未通过审核或审核过期的镜头（{ids}{suffix}），"
            "请先在分镜看板完成审核后再生成视频"
        )
    else:
        message = (
            f"存在缺少有效分镜图的镜头（{ids}{suffix}），请先生成分镜图后再生成视频"
        )
    raise errors.AppError(
        "keyframe_not_ready",
        message,
        409,
        blockers=[b.to_dict() for b in result.blockers],
    )
