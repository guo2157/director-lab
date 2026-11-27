"""Worker 兜底审核门禁（Phase D D5）。

Job 的创建点分散（API / Agent / 批量 / 重试复制 / 链式生成），入口检查无法保证
全覆盖；执行器在任务认领为 running 之后、提交 ComfyUI 之前用本模块再兜底检查
一次审核状态，避免「入队后审核被驳回/过期，仍提交渲染」。

只做「审核」相关的拦截，不扩张 Worker 的责任边界：
- generate_keyframe（镜头分镜图）：asset_review 开启时，复用资产门禁中的审核部分；
  资产缺失 / 生成中等其他阻断保持入口处的既有行为，Worker 不新增拦截。
- generate_clip：keyframe_review 开启时，该镜头的分镜图必须审核通过且未过期；
  其他阻断（分镜图缺失）同样保持入口处行为。
- generate_keyframe 且 shot_id 为空（定妆/基准/锚定图等公共资产本身的生成）→ 不检查。
- 合成 / 导出等其他任务类型 → 不检查：它们依赖视频齐全，而视频生成已受分镜图
  审核门禁约束。
- 两项开关都关闭 → 只读一次项目拿配置，不做任何资产查询（行为与 Phase C 一致）。
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import Job, Project
from app.services.review_policy import get_review_policy

# 资产门禁中属于「审核」的阻断原因（其余原因 Worker 不拦截）
_ASSET_REVIEW_REASONS = {"asset_pending_review", "asset_review_rejected"}


def check_job_against_review_gate(db: Session, job: Job) -> str | None:
    """返回阻断原因码；None 表示放行。只读，不修改任何状态。"""
    if not job.project_id:
        return None
    policy = get_review_policy(db.get(Project, job.project_id))
    if not policy.any_enabled:
        return None

    if job.job_type == "generate_keyframe":
        if not job.shot_id or not policy.asset_review:
            return None
        from app.services.assets_gate import evaluate_assets_gate

        gate = evaluate_assets_gate(db, job.project_id)
        for blocker in gate.blockers:
            if blocker.reason in _ASSET_REVIEW_REASONS:
                return blocker.reason
        return None

    if job.job_type == "generate_clip":
        if not job.shot_id or not policy.keyframe_review:
            return None
        from app.services.keyframe_gate import REVIEW_BLOCK_REASONS, evaluate_keyframe_gate

        result = evaluate_keyframe_gate(db, job.project_id, [job.shot_id])
        for blocker in result.blockers:
            if blocker.reason in REVIEW_BLOCK_REASONS:
                return blocker.reason
        return None

    return None
