"""阶段级产物验证（Phase C · C8）。

Job 成功只代表执行器返回成功，不代表产物可用（文件可能丢失、版本可能被 superseded、
镜头可能没有当前有效资产）。这里按工具目录的 `verify` 规则做一次独立校验，
校验不通过则把步骤判为 failed（error_code=artifact_verification_failed）。

判定权威：`production_dag.stage_state` 的实时缺口（复用 C1 的 DAG 口径），
不重复实现「什么算有效产物」。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session


@dataclass
class ArtifactCheck:
    ok: bool
    message: str = ""
    details: dict = field(default_factory=dict)


# Job 类型 → 需要校验的阶段（run_generate 的 produces 留空，按 Job 参数/类型判定）
_JOB_TYPE_STAGE = {
    "generate_keyframe": "keyframes",
    "generate_clip": "clips",
    "generate_audio": "audio",
    "generate_bgm": "audio",
    "generate_sfx": "audio",
    "compose": "compose",
    "export": "export",
}

_ENTITY_KEYS = ("character_id", "scene_id", "prop_id")

# 同步工具的 verify 规则 → 阶段（项目级）
_SYNC_VERIFY_STAGE = {
    "parse_confirmed": "parse_confirm",
    "composition_current": "compose",
    "export_exists": "export",
}


def _stage_target_ok(db: Session, project_id: str, stage: str, target_id: str | None) -> ArtifactCheck:
    from app.services.production_dag import stage_state

    state = stage_state(db, project_id, stage)
    if state.done:
        return ArtifactCheck(True, details={"stage": stage, "target_id": target_id})
    if target_id:
        missing = {u.target_id for u in state.missing_units}
        if target_id not in missing:
            return ArtifactCheck(True, details={"stage": stage, "target_id": target_id})
    missing_ids = [u.target_id for u in state.missing_units][:10]
    return ArtifactCheck(
        False,
        message=f"产物校验未通过：阶段 {stage} 仍有未完成单元（{state.message}）",
        details={"stage": stage, "target_id": target_id, "missing_units": missing_ids},
    )


def verify_job_artifact(db: Session, *, job_id: str, project_id: str | None) -> ArtifactCheck | None:
    """Job 成功后校验其产物；无法判定（未知类型/无项目）时返回 None 表示跳过。"""
    if not project_id:
        return None
    from app.models import Job

    job = db.get(Job, job_id)
    if job is None:
        return None

    params = job.params if isinstance(job.params, dict) else {}
    entity_key = next((k for k in _ENTITY_KEYS if params.get(k)), None)
    if entity_key is not None:
        return _stage_target_ok(db, project_id, "assets", str(params[entity_key]))

    stage = _JOB_TYPE_STAGE.get(job.job_type)
    if stage is None:
        return None

    if stage in ("keyframes", "clips", "audio"):
        target = job.shot_id
    else:
        # compose / export 是项目级单单元
        target = None
    return _stage_target_ok(db, project_id, stage, target)


def verify_sync_artifact(
    db: Session,
    *,
    tool_name: str,
    args: dict | None,
    project_id: str | None,
) -> ArtifactCheck | None:
    """同步工具产物校验（目前仅 confirm_parse 等落库型工具）。"""
    if not project_id:
        return None
    from app.services.agent_tool_catalog import get_spec

    spec = get_spec(tool_name)
    if spec is None:
        return None
    stage = _SYNC_VERIFY_STAGE.get(spec.verify)
    if stage is None:
        return None
    target = None
    if isinstance(args, dict):
        target = args.get("shot_id") or args.get("character_id")
    return _stage_target_ok(db, project_id, stage, target)


def failed_step_payload(check: ArtifactCheck) -> dict[str, Any]:
    """把校验结果转成步骤失败时写入的结构（便于前端展示）。"""
    return {
        "error_code": "artifact_verification_failed",
        "error_message": check.message,
        "details": check.details,
    }
