# -*- coding: utf-8 -*-
"""经验记忆挖掘（Phase F F5）：从验证过的执行结果中提炼确定性模式。

设计约束（plan/phase-f-agent-prompts.md F5 任务一）：
- 经验只来自**验证过的结果**：同一 error_code 在同一工具上重复出现，
  且经同一种处理（重试 / 换实例 / 修改参数）后成功，至少 2 次；
  或某工作流在某类镜头上的 Job 失败率显著偏高（失败数 ≥3 且失败率 ≥50%）。
- 产出写入 agent_memory：memory_type=experience、source=agent、status=candidate
  （用户在记忆抽屉确认后才生效，30 天未确认自动过期）。
- **不调用 LLM 生成经验内容**，内容一律由模板生成（确定性）。
- source_ref 包含支撑该经验的 job id / execution_log id 列表，保证可追溯。

挖掘口径（与 docs/agent-runtime/metrics.md 的统计口径对齐）：
1. 错误→处置模式：按 (project_id, job_type, error_code) 分组统计失败 Job。
   - 至少出现 2 次，且每条失败之后都有同 (project, job_type, shot) 的 succeeded Job
     （重试成功 / 换实例成功 / 修改参数后成功在 job 表上都体现为这一事实）；
     记忆内容模板："<job_type> 任务出现 error_code=<code>（N 次），失败后经重试/调整处理均成功，建议优先重试"。
   - 不使用 attempts>=1 作为"已解决"证据（那只能证明重试过，不能证明成功）。
2. 工作流×镜头类型失败率：按 (workflow_id, shot_kind) 分组，
   失败数 ≥3 且失败率 ≥50% 时产出候选经验。

不挖掘的内容：任何无法从表结构确定性推导的结论（不猜原因、不猜修复方式）。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AgentMemory, Job
from app.services.agent_memory import add_memory

_log = logging.getLogger(__name__)

_MIN_DT = datetime.min

# 候选经验的确认窗口（F5：30 天未确认自动过期，惰性判断，读取时过滤）
CANDIDATE_TTL_DAYS = 30

# 模式一阈值：同一 (job_type, error_code) 至少出现 2 次且处理后成功
ERROR_PATTERN_MIN_OCCURRENCES = 2

# 模式二阈值：失败数 ≥3 且失败率 ≥50%
WORKFLOW_FAILURE_MIN_COUNT = 3
WORKFLOW_FAILURE_MIN_RATIO = 0.5

# 单次挖掘扫描的 Job 时间窗上限（避免首次运行扫全表）
_SCAN_WINDOW_DAYS = 90

# 上次挖掘时间戳的存放位置（现有设置位置：data 目录下的运行期 JSON，
# 与 machine_id.json 同类；不新建数据库表、不进 runtime_settings.json
# ——那是设置页管理的用户配置，写入会破坏"不改 .env / runtime_settings"约束）。
_STATE_FILENAME = "agent_experience_state.json"

# 经验内容的来源引用上限（防止 source_ref 无限膨胀）
_SOURCE_REF_MAX_IDS = 20


@dataclass
class MineResult:
    """一次挖掘的结果摘要（供日志与测试断言）。"""

    created: list[str]  # 新建候选经验 memory_id
    skipped_existing: int  # 与既有候选/生效经验重复而跳过的模式数
    scanned_jobs: int  # 扫描的 Job 总数
    error_patterns: int  # 命中的错误模式数（去重前）
    workflow_patterns: int  # 命中的工作流模式数（去重前）


def _pattern_key(project_id: str | None, kind: str, *args: str) -> str:
    """模式的去重键：跨次挖掘判断同一模式是否已产出过候选。"""
    parts = [p if p else "-" for p in (project_id, kind, *args)]
    return "|".join(parts)


def _existing_pattern_keys(db: Session) -> set[str]:
    """已存在的 experience 记忆（含 candidate/active/superseded）的 pattern 集合。

    deleted 的不参与去重：用户删除过一条经验后重新挖掘到同一模式，
    说明问题仍然存在，允许再次产出候选。
    """
    rows = db.scalars(
        select(AgentMemory)
        .where(
            AgentMemory.memory_type == "experience",
            AgentMemory.status != "deleted",
        )
    ).all()
    keys: set[str] = set()
    for m in rows:
        ref = m.source_ref or {}
        key = ref.get("pattern")
        if isinstance(key, str) and key:
            keys.add(key)
    return keys


def _scan_jobs(db: Session, since: datetime | None) -> list[Job]:
    """读取时间窗内的终态 Job（失败与成功都要看，按 project 全局）。"""
    q = select(Job).where(Job.status.in_(("failed", "succeeded")))
    if since is not None:
        q = q.where(Job.created_at >= since)
    return list(db.scalars(q.order_by(Job.created_at)).all())


def _shot_kind(shot) -> str:
    """镜头分类（用于"某类镜头"口径）。取 shot.shot_kind，缺省归 'default'。"""
    kind = getattr(shot, "shot_kind", None)
    if isinstance(kind, str) and kind.strip():
        return kind.strip()
    return "default"


def _execution_log_ids(db: Session, job_ids: list[str]) -> list[str]:
    """按 job_id 反查执行日志 id（F0 的 AgentExecutionLog.job_id），作为 source_ref 的补充追溯。"""
    if not job_ids:
        return []
    from app.models import AgentExecutionLog

    rows = db.scalars(
        select(AgentExecutionLog.id)
        .where(AgentExecutionLog.job_id.in_(job_ids))
        .order_by(AgentExecutionLog.started_at)
    ).all()
    return list(rows)[:_SOURCE_REF_MAX_IDS]


def _group_resolved_by_success(members: list[Job], all_jobs: list[Job]) -> Job | None:
    """判断一组失败 Job 是否都在之后被成功 Job 解决，返回最近一次成功 Job。

    可确定性验证的"处理后成功"口径（不引入 LLM、不猜原因）：
    对每条失败 Job，同 project_id + job_type + shot_id 之下存在一个 created_at 更晚的
    succeeded Job。重试成功 / 换实例成功 / 修改参数后成功在 job 表上都落成
    "同一 (project, job_type, shot) 失败之后出现成功 Job"这一事实。
    不再使用 attempts>=1 作为弱证据：那只能证明重试过，不能证明已解决。
    """
    latest_success: Job | None = None
    for f in members:
        f_at = f.created_at or _MIN_DT
        success: Job | None = None
        for j in all_jobs:
            if j.status != "succeeded":
                continue
            if j.project_id != f.project_id or j.job_type != f.job_type or j.shot_id != f.shot_id:
                continue
            j_at = j.created_at or _MIN_DT
            if j_at <= f_at:
                continue
            if success is None or j_at > (success.created_at or _MIN_DT):
                success = j
        if success is None:
            return None
        if latest_success is None or (success.created_at or _MIN_DT) > (
            latest_success.created_at or _MIN_DT
        ):
            latest_success = success
    return latest_success


def _mine_error_patterns(
    db: Session, jobs: list[Job], existing_keys: set[str]
) -> tuple[list[dict], int]:
    """模式一：同一 (project, job_type, error_code) 重复出现且处理后成功。"""
    groups: dict[tuple, list[Job]] = {}
    for j in jobs:
        if j.status != "failed" or not j.error_code:
            continue
        groups.setdefault((j.project_id, j.job_type, j.error_code), []).append(j)

    candidates: list[dict] = []
    hits = 0
    for (project_id, job_type, error_code), members in sorted(
        groups.items(), key=lambda kv: (kv[0][0] or "", kv[0][1], kv[0][2])
    ):
        if len(members) < ERROR_PATTERN_MIN_OCCURRENCES:
            continue
        members_sorted = sorted(members, key=lambda j: (j.created_at, j.id))
        latest_success = _group_resolved_by_success(members_sorted, jobs)
        if latest_success is None:
            continue
        hits += 1
        key = _pattern_key(project_id, "error", job_type, error_code)
        if key in existing_keys:
            continue
        job_ids = [j.id for j in members_sorted[-_SOURCE_REF_MAX_IDS:]]
        content = (
            f"{job_type} 任务出现 error_code={error_code}（{len(members)} 次），"
            f"失败后经重试/调整处理均成功，建议优先重试该类任务"
            f"（最近成功任务：{latest_success.id}）"
        )
        candidates.append(
            {
                "pattern": key,
                "project_id": project_id,
                "content": content,
                "source_ref": {
                    "pattern": key,
                    "kind": "error_retry",
                    "job_ids": job_ids,
                    "success_job_id": latest_success.id,
                    "execution_log_ids": _execution_log_ids(db, job_ids),
                },
            }
        )
    return candidates, hits


def _mine_workflow_patterns(
    db: Session, jobs: list[Job], shots_by_id: dict, existing_keys: set[str]
) -> tuple[list[dict], int]:
    """模式二：某工作流在某类镜头上失败率显著偏高（失败数 ≥3 且 ≥50%）。"""
    groups: dict[tuple, list[Job]] = {}
    for j in jobs:
        if not j.workflow_id:
            continue
        shot = shots_by_id.get(j.shot_id) if j.shot_id else None
        kind = _shot_kind(shot) if shot is not None else "unknown"
        groups.setdefault((j.project_id, j.workflow_id, kind), []).append(j)

    candidates: list[dict] = []
    hits = 0
    for (project_id, workflow_id, kind), members in sorted(
        groups.items(), key=lambda kv: (kv[0][0] or "", kv[0][1], kv[0][2])
    ):
        failed = [m for m in members if m.status == "failed"]
        if len(failed) < WORKFLOW_FAILURE_MIN_COUNT:
            continue
        ratio = len(failed) / len(members)
        if ratio < WORKFLOW_FAILURE_MIN_RATIO:
            continue
        hits += 1
        key = _pattern_key(project_id, "workflow", workflow_id, kind)
        if key in existing_keys:
            continue
        failed_sorted = sorted(failed, key=lambda j: (j.created_at, j.id))
        job_ids = [j.id for j in failed_sorted[-_SOURCE_REF_MAX_IDS:]]
        candidates.append(
            {
                "pattern": key,
                "project_id": project_id,
                "content": (
                    f"工作流 {workflow_id} 在 {kind} 类镜头上失败 {len(failed)}/{len(members)}"
                    f"（失败率 {ratio:.0%}），建议检查该类镜头的参数或改用其他工作流"
                ),
                "source_ref": {
                    "pattern": key,
                    "kind": "workflow_failure",
                    "job_ids": job_ids,
                    "execution_log_ids": _execution_log_ids(db, job_ids),
                },
            }
        )
    return candidates, hits


def mine_experiences(db: Session, since: datetime | None = None) -> MineResult:
    """挖掘一次经验候选（不 commit；调用方决定提交时机）。

    - since 之前的 Job 不参与统计（增量口径）；None 表示取扫描窗上限。
    - 只产出 status=candidate 的记忆，确认后才生效（F4 confirm 接口）。
    - 幂等：同一模式已存在（candidate/active/superseded）不重复产出。
    """
    if since is None:
        since = datetime.now() - timedelta(days=_SCAN_WINDOW_DAYS)
    jobs = _scan_jobs(db, since)
    shot_ids = {j.shot_id for j in jobs if j.shot_id}
    shots_by_id = {}
    if shot_ids:
        from app.models import Shot

        for shot in db.scalars(select(Shot).where(Shot.id.in_(shot_ids))).all():
            shots_by_id[shot.id] = shot

    existing_keys = _existing_pattern_keys(db)
    error_candidates, error_hits = _mine_error_patterns(db, jobs, existing_keys)
    workflow_candidates, workflow_hits = _mine_workflow_patterns(
        db, jobs, shots_by_id, existing_keys
    )

    created: list[str] = []
    expires_at = datetime.now() + timedelta(days=CANDIDATE_TTL_DAYS)
    for cand in error_candidates + workflow_candidates:
        try:
            mem = add_memory(
                db,
                content=cand["content"],
                memory_type="experience",
                project_id=cand["project_id"],
                source="agent",
                source_ref=cand["source_ref"],
                status="candidate",
                expires_at=expires_at,
            )
        except ValueError:  # 敏感内容拒绝等：跳过该候选，不中断整次挖掘
            _log.warning("experience_miner 跳过候选 %s: %s", cand.get("pattern"), "内容校验未通过")
            continue
        created.append(mem.id)

    return MineResult(
        created=created,
        skipped_existing=max(
            0, (error_hits + workflow_hits) - len(error_candidates) - len(workflow_candidates)
        ),
        scanned_jobs=len(jobs),
        error_patterns=error_hits,
        workflow_patterns=workflow_hits,
    )


# ── 运行时机：agent-resume 线程内每日一次 ─────────────────────────────
# 上次执行时间存放在 data/agent_experience_state.json（运行期状态文件，
# 与 machine_id.json 同类；不新建表、不动 runtime_settings.json / .env）。


def _state_path() -> Path:
    from app.core.config import get_settings

    return Path(get_settings().data_dir) / _STATE_FILENAME


def load_last_mining_at() -> datetime | None:
    """读取上次挖掘时间（无状态文件或损坏时返回 None）。"""
    p = _state_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        ts = data.get("last_mining_at")
        if isinstance(ts, str):
            return datetime.fromisoformat(ts)
    except (OSError, ValueError):
        return None
    return None


def save_last_mining_at(ref: datetime) -> None:
    """持久化上次挖掘时间（原子写；失败只记日志不抛出——挖掘是非关键路径）。"""
    import os
    import tempfile

    p = _state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"last_mining_at": ref.isoformat()}, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001 - 状态写失败不影响主流程
        _log.warning("experience_miner 状态写入失败: %s", _STATE_FILENAME)


def mine_if_due(session_factory, *, interval_hours: float = 24.0, now: datetime | None = None) -> bool:
    """agent-resume 线程的每日入口：距上次挖掘超过 interval_hours 才执行。

    - session_factory 为 None 时用 app.db 的 SessionLocal（与其他后台任务一致）。
    - 返回是否实际执行了挖掘（False = 未到时间或不可用）。
    - 挖掘异常只记日志（线程不允许死掉，与 run_resume_loop 同策略）。
    """
    from datetime import datetime as _dt

    ref = now or _dt.now()
    last = load_last_mining_at()
    if last is not None and (ref - last) < timedelta(hours=interval_hours):
        return False
    if session_factory is None:
        from app.core.database import SessionLocal as session_factory  # noqa: N813
    db = session_factory()
    try:
        result = mine_experiences(db, since=last)
        db.commit()
        save_last_mining_at(ref)
        if result.created:
            _log.info(
                "experience_miner: 产出 %d 条候选经验（扫描 %d 个 Job，"
                "错误模式 %d / 工作流模式 %d，跳过重复 %d）",
                len(result.created), result.scanned_jobs,
                result.error_patterns, result.workflow_patterns, result.skipped_existing,
            )
        return True
    except Exception:  # noqa: BLE001 - 挖掘失败不能拖垮 resume 线程
        db.rollback()
        _log.warning("experience_miner 挖掘失败: %s", __import__("traceback").format_exc())
        return False
    finally:
        db.close()
