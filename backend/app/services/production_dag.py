"""生产 DAG（Phase C C1）：用代码描述整条生产流程与每个阶段的真实状态判定。

设计约束：
- 本模块**只读**：判定一律调用现有权威函数（derive_progress 口径、
  assets_gate.evaluate_assets_gate、stage_readiness.check_stage_readiness、
  pipeline_state.script_review_blocked_reason），不自己写 SQL 判断产物有效性；
- 单元（Unit）数据全部来自 StageReadiness.missing / blockers、
  GateResult.blockers 等既有结构，不重复推导；
- 阶段顺序即依赖顺序，同时用 depends_on 显式声明，供 Planner 展开使用。

阶段链：
  script → script_review → parse → parse_confirm → assets
  → keyframes → clips → audio → compose → export

关于 audio（计划第 5 条）：
pipeline_state 的 generate_clips 节点覆盖 clips 与 audio 两个 derive_progress 阶段。
H3 VA 工作流产出的分镜视频**内嵌音轨**（audio_source="h3_va"），不需要单独生成；
但 TTS 兜底路线（audio_source 为 tts_fallback / none）的对白与旁白镜头需要单独
generate_audio 产物。因此这里保留独立的 audio 阶段，单元粒度为镜头，
判定复用 shot_state.shot_audio_ready（与 derive_progress 同一口径），
另叠加 derive_progress 的音画容差检查（av_sync_delta 且 status=review 视为未就绪）。

关于 clips 的单元粒度（计划第 4 条）：
现有「一键批量出视频」入口是 API 路由 POST /projects/{id}/generate
（app/api/v1/generate.py:1724 generate_project），它混用 HTTP 依赖（Depends）
与请求体解析，没有对应的 service 层业务函数；按计划要求不自行实现串行链，
因此 clips 单元粒度为**镜头**，同一集内按 order_key 串行依赖（由 C3 Planner
把前序镜头作为 depends_on），不同集之间可并行。串行能力本身由现有
chain_mode=chained 的 chained_wait 机制提供，本模块不重复实现尾帧逻辑。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.models import Asset, Export, Job, ParseVersion, Project, Scene, ScriptVersion, Shot
from app.services.assets_gate import evaluate_assets_gate
from app.services.pipeline_state import script_review_blocked_reason
from app.services.stage_readiness import (
    STAGE_ASSETS,
    STAGE_COMPOSE,
    STAGE_STORYBOARD_IMAGES,
    STAGE_STORYBOARD_VIDEOS,
    StageReadiness,
    check_stage_readiness,
)

# ── 阶段标识（与 PipelineNode / derive_progress 对齐）──────────────────

STAGE_SCRIPT = "script"
STAGE_SCRIPT_REVIEW = "script_review"
STAGE_PARSE = "parse"
STAGE_PARSE_CONFIRM = "parse_confirm"
STAGE_KEYFRAMES = "keyframes"
STAGE_CLIPS = "clips"
STAGE_AUDIO = "audio"
STAGE_EXPORT = "export"

_INFLIGHT_STATUSES = ("queued", "running", "chained_wait", "submission_unknown")
_FAILED_STATUSES = ("failed", "lost", "cancelled")

# 解析类任务类型（与 derive_progress 规则 2 一致）
_PARSE_JOB_TYPES = ("parse", "script_agent")
_AUDIO_JOB_TYPES = ("generate_audio", "generate_bgm", "generate_sfx")

_AUDIO_REQUIRED_KINDS = ("dialogue", "narration")


@dataclass(frozen=True)
class StageDef:
    """阶段定义：顺序即依赖，produces_tool 为该阶段单元的生产工具。"""

    stage: str
    name: str
    depends_on: tuple[str, ...]
    produces_tool: str | None      # None = 没有可由 Agent 自动完成的工具
    unit_kind: str                 # 该阶段的最小单元类型
    # 是否允许「部分完成即进入下一阶段」（_STAGE_MIN_DONE 口径）
    partial_ok: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "name": self.name,
            "depends_on": list(self.depends_on),
            "produces_tool": self.produces_tool,
            "unit_kind": self.unit_kind,
            "partial_ok": self.partial_ok,
        }


# 阶段顺序（列表顺序即执行顺序）
STAGE_DEFS: list[StageDef] = [
    StageDef(STAGE_SCRIPT, "剧本已保存", (), None, "script"),
    StageDef(STAGE_SCRIPT_REVIEW, "剧本审核通过", (STAGE_SCRIPT,), None, "review"),
    StageDef(STAGE_PARSE, "解析已完成", (STAGE_SCRIPT_REVIEW,), "analyze_script", "parse"),
    StageDef(
        STAGE_PARSE_CONFIRM, "解析已确认", (STAGE_PARSE,), "confirm_parse", "parse_version"
    ),
    StageDef(STAGE_ASSETS, "公共资产齐全", (STAGE_PARSE_CONFIRM,), "request_generate", "asset"),
    StageDef(
        STAGE_KEYFRAMES, "分镜图", (STAGE_ASSETS,), "request_generate", "shot", partial_ok=True
    ),
    StageDef(STAGE_CLIPS, "分镜视频", (STAGE_KEYFRAMES,), "request_generate", "shot"),
    StageDef(STAGE_AUDIO, "配音", (STAGE_CLIPS,), "request_generate", "shot"),
    StageDef(STAGE_COMPOSE, "合成", (STAGE_AUDIO,), "compose_video", "composition"),
    StageDef(STAGE_EXPORT, "导出", (STAGE_COMPOSE,), "export_video", "export"),
]

STAGE_ORDER: list[str] = [d.stage for d in STAGE_DEFS]
_STAGE_DEF_BY_KEY: dict[str, StageDef] = {d.stage: d for d in STAGE_DEFS}


def stage_def(stage: str) -> StageDef:
    return _STAGE_DEF_BY_KEY[stage]


def stage_index(stage: str) -> int:
    return STAGE_ORDER.index(stage)


# ── 单元与状态 ────────────────────────────────────────────────────────

@dataclass
class Unit:
    """还缺产物 / 已有在途任务 / 已失败的最小单元。

    target_id 语义随 kind 变化：
      script → None；parse → None；parse_version → ParseVersion.id；
      asset → entity_id；shot → Shot.id；composition / export → 记录 id。
    """

    stage: str
    kind: str
    target_id: str | None = None
    episode: int | None = None
    order_key: tuple = ()
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "kind": self.kind,
            "target_id": self.target_id,
            "episode": self.episode,
            "order_key": list(self.order_key),
            "extra": dict(self.extra),
        }


@dataclass
class StageState:
    """单个阶段的真实状态。"""

    stage: str
    satisfied_for_downstream: bool
    complete_as_target: bool
    missing_units: list[Unit] = field(default_factory=list)
    inflight_units: list[Unit] = field(default_factory=list)
    failed_units: list[Unit] = field(default_factory=list)
    # Phase D：区分「还没生成」与「已生成、等待审核」
    review_pending_units: list[Unit] = field(default_factory=list)
    review_rejected_units: list[Unit] = field(default_factory=list)
    review_stale_units: list[Unit] = field(default_factory=list)
    blocked_reason: str | None = None
    total: int = 0
    done: int = 0
    message: str = ""

    @property
    def name(self) -> str:
        return _STAGE_DEF_BY_KEY[self.stage].name

    @property
    def has_work(self) -> bool:
        return bool(
            self.missing_units
            or self.inflight_units
            or self.failed_units
            or self.review_pending_units
            or self.review_rejected_units
            or self.review_stale_units
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "name": self.name,
            "satisfied_for_downstream": self.satisfied_for_downstream,
            "complete_as_target": self.complete_as_target,
            "total": self.total,
            "done": self.done,
            "missing_units": [u.to_dict() for u in self.missing_units],
            "inflight_units": [u.to_dict() for u in self.inflight_units],
            "failed_units": [u.to_dict() for u in self.failed_units],
            "review_pending_units": [u.to_dict() for u in self.review_pending_units],
            "review_rejected_units": [u.to_dict() for u in self.review_rejected_units],
            "review_stale_units": [u.to_dict() for u in self.review_stale_units],
            "blocked_reason": self.blocked_reason,
            "message": self.message,
        }


# ── 只读查询辅助 ──────────────────────────────────────────────────────

def _job_maps(
    db: Session, project_id: str, job_types: tuple[str, ...]
) -> tuple[dict[str, Job], dict[str, Job], list[Job], list[Job]]:
    """返回 (在途镜头→Job, 失败镜头→Job, 全部在途 Job, 全部失败 Job)。

    失败集合排除已有在途任务的镜头（正在重试，不再算失败）。
    """
    inflight_by_shot: dict[str, Job] = {}
    failed_by_shot: dict[str, Job] = {}
    inflight_all: list[Job] = []
    failed_all: list[Job] = []
    rows = (
        db.query(Job)
        .filter(Job.project_id == project_id, Job.job_type.in_(job_types))
        .order_by(Job.created_at.desc())
        .all()
    )
    for job in rows:
        if job.status in _INFLIGHT_STATUSES:
            inflight_all.append(job)
            if job.shot_id:
                inflight_by_shot.setdefault(job.shot_id, job)
        elif job.status in _FAILED_STATUSES:
            failed_all.append(job)
            if job.shot_id:
                failed_by_shot.setdefault(job.shot_id, job)
    for shot_id in inflight_by_shot:
        failed_by_shot.pop(shot_id, None)
    return inflight_by_shot, failed_by_shot, inflight_all, failed_all


def _shot_order(db: Session, project_id: str) -> dict[str, tuple[int, int]]:
    """镜头 → (集, 集内全局镜号)。只用于排序与串行依赖，不参与有效性判定。"""
    rows = (
        db.query(Shot.id, Shot.episode)
        .join(Scene, Shot.scene_id == Scene.id)
        .filter(Scene.project_id == project_id)
        .order_by(Shot.episode, Scene.seq, Shot.seq)
        .all()
    )
    counter: dict[int, int] = {}
    out: dict[str, tuple[int, int]] = {}
    for shot_id, episode in rows:
        counter[episode] = counter.get(episode, 0) + 1
        out[shot_id] = (episode, counter[episode])
    return out


def _blocker_units(
    readiness: StageReadiness,
    *,
    stage: str,
    order: dict[str, tuple[int, int]],
) -> tuple[list[Unit], list[Unit], list[Unit]]:
    """把 StageReadiness 的阻断项拆成 (missing, inflight, failed)。"""
    missing: list[Unit] = []
    inflight: list[Unit] = []
    failed: list[Unit] = []
    for blocker in readiness.blockers:
        unit = Unit(
            stage=stage,
            kind="shot",
            target_id=blocker.shot_id or None,
            episode=blocker.episode or None,
            order_key=order.get(blocker.shot_id, (blocker.episode, blocker.seq)),
            extra={"name": blocker.name, "reason": blocker.reason, "detail": blocker.detail},
        )
        if blocker.reason == "shot_generating":
            inflight.append(unit)
            continue
        missing.append(unit)
        if blocker.reason in ("shot_failed", "shot_file_missing"):
            failed.append(unit)
    return missing, inflight, failed


def _current_composition(db: Session, project_id: str):
    """当前有效合成记录（与 derive_progress 规则 10 同一口径）。"""
    from app.models import Composition

    return (
        db.query(Composition)
        .filter(
            Composition.project_id == project_id,
            # 与 derive_progress / compose_executor 同一口径：合成成功写作 "done"
            # （历史数据里也有 "succeeded"，两者都视为有效合成）
            Composition.status.in_(("done", "succeeded")),
            Composition.stale.is_(False),
        )
        .order_by(Composition.created_at.desc())
        .first()
    )


# ── 各阶段判定 ────────────────────────────────────────────────────────

def _state_script(db: Session, project: Project) -> StageState:
    sv = db.get(ScriptVersion, project.current_script_version_id) if project.current_script_version_id else None
    if sv is not None:
        return StageState(STAGE_SCRIPT, True, True, total=1, done=1)
    return StageState(
        STAGE_SCRIPT,
        False,
        False,
        missing_units=[Unit(STAGE_SCRIPT, "script", extra={"reason": "script_missing"})],
        total=1,
        done=0,
        message="项目还没有保存剧本",
    )


def _state_script_review(db: Session, project: Project) -> StageState:
    reason = script_review_blocked_reason(db, project.id)
    if reason is None:
        return StageState(STAGE_SCRIPT_REVIEW, True, True, total=1, done=1)
    return StageState(
        STAGE_SCRIPT_REVIEW,
        False,
        False,
        missing_units=[Unit(STAGE_SCRIPT_REVIEW, "review", extra={"reason": "script_review_rejected"})],
        blocked_reason=reason,
        total=1,
        done=0,
        message=reason,
    )


def _state_parse(db: Session, project: Project) -> StageState:
    pv = (
        db.query(ParseVersion)
        .filter(ParseVersion.project_id == project.id)
        .order_by(ParseVersion.version.desc())
        .first()
    )
    if pv is not None:
        return StageState(STAGE_PARSE, True, True, total=1, done=1)
    _inflight_map, _failed_map, inflight_all, failed_all = _job_maps(
        db, project.id, _PARSE_JOB_TYPES
    )
    inflight_units = [
        Unit(STAGE_PARSE, "parse", extra={"job_id": j.id, "status": j.status})
        for j in inflight_all
    ]
    failed_units = [
        Unit(
            STAGE_PARSE,
            "parse",
            extra={
                "job_id": j.id,
                "status": j.status,
                "error_code": (j.result or {}).get("error_code") if isinstance(j.result, dict) else None,
            },
        )
        for j in failed_all
    ]
    return StageState(
        STAGE_PARSE,
        False,
        False,
        missing_units=[Unit(STAGE_PARSE, "parse", extra={"reason": "parse_missing"})],
        inflight_units=inflight_units,
        failed_units=failed_units,
        total=1,
        done=0,
        message="剧本尚未解析（无解析版本）",
    )


def _state_parse_confirm(db: Session, project: Project) -> StageState:
    pv = db.get(ParseVersion, project.current_parse_version_id) if project.current_parse_version_id else None
    if pv is not None and pv.status == "current":
        return StageState(STAGE_PARSE_CONFIRM, True, True, total=1, done=1)
    candidate = (
        db.query(ParseVersion)
        .filter(ParseVersion.project_id == project.id, ParseVersion.status == "candidate")
        .order_by(ParseVersion.version.desc())
        .first()
    )
    return StageState(
        STAGE_PARSE_CONFIRM,
        False,
        False,
        missing_units=[
            Unit(
                STAGE_PARSE_CONFIRM,
                "parse_version",
                target_id=candidate.id if candidate else None,
                extra={"reason": "parse_not_confirmed", "version": candidate.version if candidate else None},
            )
        ],
        total=1,
        done=0,
        message="解析结果尚未确认",
    )


# 审核类阻断原因 → StageState 的审核单元列表
_REVIEW_REASON_BUCKETS = {
    "asset_pending_review": "pending",
    "asset_review_rejected": "rejected",
    "keyframe_pending_review": "pending",
    "keyframe_review_rejected": "rejected",
    "keyframe_review_stale": "stale",
}


def _state_assets(db: Session, project: Project) -> StageState:
    gate = evaluate_assets_gate(db, project.id)
    missing: list[Unit] = []
    inflight: list[Unit] = []
    failed: list[Unit] = []
    review_pending: list[Unit] = []
    review_rejected: list[Unit] = []
    for blocker in gate.blockers:
        unit = Unit(
            stage=STAGE_ASSETS,
            kind=blocker.asset_type,
            target_id=blocker.entity_id,
            order_key=(0,),
            extra={
                "asset_id": blocker.asset_id,
                "name": blocker.name,
                "reason": blocker.reason,
                "detail": blocker.detail,
            },
        )
        if blocker.reason == "asset_generating":
            inflight.append(unit)
            continue
        bucket = _REVIEW_REASON_BUCKETS.get(blocker.reason)
        if bucket in ("pending", "rejected"):
            # 已生成、等待审核 / 被驳回：不是「还没生成」，Planner 不应再提交生成步骤
            row = db.get(Asset, blocker.asset_id) if blocker.asset_id else None
            if row is not None:
                unit.extra["version"] = row.version
                unit.extra["review_status"] = row.review_status
                unit.extra["review_round"] = row.review_round
                unit.extra["review_comment"] = row.review_comment
            if bucket == "pending":
                review_pending.append(unit)
            else:
                review_rejected.append(unit)
            continue
        missing.append(unit)
        if blocker.reason in ("asset_invalid", "asset_file_missing"):
            failed.append(unit)
    return StageState(
        STAGE_ASSETS,
        gate.ready,
        gate.ready,
        missing_units=missing,
        inflight_units=inflight,
        failed_units=failed,
        review_pending_units=review_pending,
        review_rejected_units=review_rejected,
        total=gate.total,
        done=gate.done,
        message="" if gate.ready else gate.message,
    )


def _state_keyframes(db: Session, project: Project) -> StageState:
    from app.services.keyframe_gate import REVIEW_BLOCK_REASONS, evaluate_keyframe_gate

    readiness = check_stage_readiness(db, project.id, STAGE_STORYBOARD_IMAGES)
    order = _shot_order(db, project.id)
    missing, inflight, failed = _blocker_units(
        readiness, stage=STAGE_KEYFRAMES, order=order
    )
    # Phase D：分镜图已生成但未审核 / 被驳回 / 审核过期，单独成列，Planner 据此插审核步骤。
    # 注意必须对**全部镜头**判定，而不是只看 readiness.missing：
    # 有分镜图、只差审核的镜头不在 missing 里，否则永远无法进入审核步骤。
    review_pending: list[Unit] = []
    review_rejected: list[Unit] = []
    review_stale: list[Unit] = []
    if order and review_gate_enabled(db, project.id, STAGE_KEYFRAMES):
        gate = evaluate_keyframe_gate(db, project.id, list(order))
        by_id = {u.target_id: u for u in missing}
        for blocker in gate.blockers:
            if blocker.reason not in REVIEW_BLOCK_REASONS:
                continue
            base = by_id.get(blocker.shot_id)
            episode, order_seq = order.get(blocker.shot_id, (None, 0))
            if base is not None:
                episode = base.episode
            row = db.get(Asset, blocker.asset_id) if blocker.asset_id else None
            name = base.extra.get("name") if base is not None else None
            if name is None and episode is not None:
                name = f"第 {episode} 集 第 {order_seq} 镜"
            unit = Unit(
                stage=STAGE_KEYFRAMES,
                kind="shot",
                target_id=blocker.shot_id,
                episode=episode,
                order_key=order.get(blocker.shot_id, base.order_key if base else ()),
                extra={
                    "name": name or f"镜头 {blocker.shot_id}",
                    "asset_id": blocker.asset_id,
                    "version": row.version if row is not None else None,
                    "reason": blocker.reason,
                    "detail": blocker.detail,
                    "review_round": row.review_round if row is not None else None,
                    "review_comment": row.review_comment if row is not None else None,
                },
            )
            if base is not None:
                missing.remove(base)
            if blocker.reason == "keyframe_review_stale":
                review_stale.append(unit)
            elif blocker.reason == "keyframe_review_rejected":
                review_rejected.append(unit)
            else:
                review_pending.append(unit)
    # 审核开关开启时，未审核 / 驳回 / 过期的分镜图不算「足以进入下一阶段」：
    # 否则目标为 clips 时前沿会直接跳到 clips，审核步骤永远插不进来。
    review_blocked = bool(review_pending or review_rejected or review_stale)
    return StageState(
        STAGE_KEYFRAMES,
        readiness.ready and not review_blocked,
        readiness.total > 0 and readiness.done == readiness.total and not review_blocked,
        missing_units=missing,
        inflight_units=inflight,
        failed_units=failed,
        review_pending_units=review_pending,
        review_rejected_units=review_rejected,
        review_stale_units=review_stale,
        total=readiness.total,
        done=readiness.done,
        message=readiness.message,
    )


def _state_clips(db: Session, project: Project) -> StageState:
    readiness = check_stage_readiness(db, project.id, STAGE_STORYBOARD_VIDEOS)
    missing, inflight, failed = _blocker_units(
        readiness, stage=STAGE_CLIPS, order=_shot_order(db, project.id)
    )
    return StageState(
        STAGE_CLIPS,
        readiness.ready,
        readiness.total > 0 and readiness.done == readiness.total,
        missing_units=missing,
        inflight_units=inflight,
        failed_units=failed,
        total=readiness.total,
        done=readiness.done,
        message=readiness.message,
    )


def _state_audio(db: Session, project: Project) -> StageState:
    from app.services.shot_state import shot_audio_ready

    rows = (
        db.query(Shot)
        .join(Scene, Shot.scene_id == Scene.id)
        .filter(Scene.project_id == project.id)
        .order_by(Shot.episode, Scene.seq, Shot.seq)
        .all()
    )
    inflight_map, failed_map, _i, _f = _job_maps(db, project.id, _AUDIO_JOB_TYPES)
    order = _shot_order(db, project.id)
    missing: list[Unit] = []
    inflight: list[Unit] = []
    failed: list[Unit] = []
    total = 0
    done = 0
    for shot in rows:
        if shot.shot_kind not in _AUDIO_REQUIRED_KINDS:
            continue
        total += 1
        ready = shot_audio_ready(db, shot, has_clip=True)
        sync_pending = shot.av_sync_delta is not None and shot.status == "review"
        if ready and not sync_pending:
            done += 1
            continue
        reason = "audio_sync_mismatch" if ready and sync_pending else "audio_missing"
        unit = Unit(
            stage=STAGE_AUDIO,
            kind="shot",
            target_id=shot.id,
            episode=shot.episode,
            order_key=order.get(shot.id, (shot.episode, shot.seq)),
            extra={"reason": reason, "audio_source": shot.audio_source},
        )
        if shot.id in inflight_map:
            inflight.append(unit)
            continue
        missing.append(unit)
        if shot.id in failed_map:
            failed.append(unit)
    return StageState(
        STAGE_AUDIO,
        total == 0 or done == total,
        total == 0 or done == total,
        missing_units=missing,
        inflight_units=inflight,
        failed_units=failed,
        total=total,
        done=done,
        message="" if done == total else f"配音尚未完成（{done}/{total}）",
    )


def _state_compose(db: Session, project: Project) -> StageState:
    readiness = check_stage_readiness(db, project.id, STAGE_COMPOSE)
    _inflight_map, _failed_map, inflight_all, failed_all = _job_maps(
        db, project.id, ("compose",)
    )
    comp = _current_composition(db, project.id)
    missing: list[Unit] = []
    inflight: list[Unit] = []
    failed: list[Unit] = []
    if comp is None:
        unit = Unit(STAGE_COMPOSE, "composition", extra={"reason": "composition_missing"})
        if inflight_all:
            inflight.append(Unit(STAGE_COMPOSE, "composition", extra={"job_id": inflight_all[0].id}))
        else:
            missing.append(unit)
            if failed_all:
                failed.append(Unit(STAGE_COMPOSE, "composition", extra={"job_id": failed_all[0].id}))
    # 合成就绪要求分镜视频全量完成：未就绪时把缺失镜头也作为阻断明细带出
    missing += [
        Unit(
            STAGE_COMPOSE,
            "shot",
            target_id=b.shot_id or None,
            episode=b.episode or None,
            order_key=(b.episode, b.seq),
            extra={"name": b.name, "reason": b.reason},
        )
        for b in readiness.blockers
        if b.reason != "shot_generating"
    ]
    satisfied = comp is not None and readiness.ready
    return StageState(
        STAGE_COMPOSE,
        satisfied,
        satisfied,
        missing_units=missing,
        inflight_units=inflight,
        failed_units=failed,
        blocked_reason=None if readiness.ready else (readiness.message or None),
        total=1,
        done=1 if comp is not None else 0,
        message="" if satisfied else (readiness.message or "尚未合成成片"),
    )


def _state_export(db: Session, project: Project) -> StageState:
    comp = _current_composition(db, project.id)
    _inflight_map, _failed_map, inflight_all, failed_all = _job_maps(db, project.id, ("export",))
    exp = None
    if comp is not None:
        # 与 agent_tool_impls.tool_list_exports 的查询口径一致：
        # 只按 project_id + composition_id 取记录，不额外按 status 过滤。
        exp = (
            db.query(Export)
            .filter(Export.project_id == project.id, Export.composition_id == comp.id)
            .order_by(Export.created_at.desc())
            .first()
        )
    if exp is not None:
        return StageState(STAGE_EXPORT, True, True, total=1, done=1)
    missing: list[Unit] = []
    inflight: list[Unit] = []
    failed: list[Unit] = []
    if inflight_all:
        inflight.append(Unit(STAGE_EXPORT, "export", extra={"job_id": inflight_all[0].id}))
    else:
        missing.append(
            Unit(
                STAGE_EXPORT,
                "export",
                target_id=comp.id if comp else None,
                extra={"reason": "export_missing"},
            )
        )
        if failed_all:
            failed.append(Unit(STAGE_EXPORT, "export", extra={"job_id": failed_all[0].id}))
    return StageState(
        STAGE_EXPORT,
        False,
        False,
        missing_units=missing,
        inflight_units=inflight,
        failed_units=failed,
        total=1,
        done=0,
        message="尚未导出成片" if comp is not None else "尚无可用合成记录，无法导出",
    )


_BUILDERS = {
    STAGE_SCRIPT: _state_script,
    STAGE_SCRIPT_REVIEW: _state_script_review,
    STAGE_PARSE: _state_parse,
    STAGE_PARSE_CONFIRM: _state_parse_confirm,
    STAGE_ASSETS: _state_assets,
    STAGE_KEYFRAMES: _state_keyframes,
    STAGE_CLIPS: _state_clips,
    STAGE_AUDIO: _state_audio,
    STAGE_COMPOSE: _state_compose,
    STAGE_EXPORT: _state_export,
}


# ── 对外接口 ──────────────────────────────────────────────────────────

def stage_state(db: Session, project_id: str, stage: str) -> StageState:
    """单阶段真实状态（只读）。"""
    if stage not in _BUILDERS:
        raise ValueError(f"未知阶段：{stage}")
    project = db.get(Project, project_id)
    if project is None or project.deleted_at is not None:
        return StageState(
            stage,
            False,
            False,
            blocked_reason="项目不存在",
            message="项目不存在",
        )
    return _BUILDERS[stage](db, project)


def stage_states(db: Session, project_id: str) -> dict[str, StageState]:
    """全部阶段的真实状态（按 STAGE_ORDER 顺序返回 dict）。"""
    return {stage: stage_state(db, project_id, stage) for stage in STAGE_ORDER}


def first_unsatisfied_stage(db: Session, project_id: str) -> StageState | None:
    """第一个「不满足进入下游要求」的阶段 = 当前生产前沿。

    全部阶段都满足时返回 None（项目已可交付）。
    """
    for stage in STAGE_ORDER:
        state = stage_state(db, project_id, stage)
        if not state.satisfied_for_downstream:
            return state
    return None


def review_gate_enabled(db: Session, project_id: str, stage: str) -> bool:
    """阶段级人工审核闸口（Phase D）：assets 读 asset_review，keyframes 读 keyframe_review。

    其他阶段本期不做人工审核（视频审核未纳入范围），恒为 False。
    """
    from app.services.review_policy import get_review_policy

    project = db.get(Project, project_id)
    if project is None:
        return False
    policy = get_review_policy(project)
    if stage == STAGE_ASSETS:
        return policy.asset_review
    if stage == STAGE_KEYFRAMES:
        return policy.keyframe_review
    return False
