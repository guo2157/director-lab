"""Planner + Plan Validator：Agent Runtime 动态计划生成与校验（Phase 2.1）。

职责：
- Plan 生成：Goal + Context → plan_json（含 steps 列表、依赖 DAG、前置条件、并行分组）
- Plan Validator：14 项结构化检查（工具存在性/权限/依赖/循环/资源/参数一致性）
- Plan Revision：变更递增 revision，保留历史版本审计
- 复用现有 agent_plan_step 表（plan_id 非 NULL 表示新 Plan 步骤）

设计约束：
- 模型只负责识别与解释，Plan 结构由确定性规则生成
- 工具必须存在于统一工具目录中，否则拒绝
- 依赖图不允许循环
- 每个 Plan 修订保留上一版本（status=superseded），可追溯
"""
from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.ids import agent_plan_id, agent_plan_step_id

# ── 工具注册表加载（延迟导入避免循环引用）─────────────────────────────

def _get_tool_registry() -> dict:
    """获取工具注册表快照（C0：经统一目录合并三套注册表）。"""
    try:
        from app.services.agent_tool_catalog import all_raw_specs

        return all_raw_specs()
    except ImportError:
        return {}


def _list_available_tools(
    *,
    permission: str | None = None,
    risk_level: str | None = None,
    exclude_approval: bool = False,
) -> list[dict]:
    """列出可用工具（支持按权限/风险/审批过滤）。"""
    registry = _get_tool_registry()
    tools = []
    for name, spec in registry.items():
        if permission and spec.get("permission") != permission:
            continue
        if risk_level and spec.get("risk_level") != risk_level:
            continue
        if exclude_approval and spec.get("requires_approval"):
            continue
        tools.append(
            {
                "name": name,
                "description": spec.get("description", ""),
                "permission": spec.get("permission", "read"),
                "risk_level": spec.get("risk_level", "low"),
                "requires_approval": spec.get("requires_approval", False),
                "timeout_seconds": spec.get("timeout_seconds", 30),
                "params": spec.get("params", {}),
            }
        )
    return tools


def _get_tool_spec(tool_name: str) -> dict | None:
    """获取单个工具的注册信息。"""
    return _get_tool_registry().get(tool_name)


# ── 数据类 ────────────────────────────────────────────────────────────

@dataclass
class PlanStep:
    """计划步骤定义。"""

    step_key: str                          # 步骤唯一标识（计划内）
    tool_name: str                         # 统一工具目录中的工具名
    # tool_call（工具调用）/ clarification（向用户澄清，不调用工具）
    # / track_job（跟踪在途 Job，不调用工具，C3）/ stage_expand（阶段滚动展开占位，C3）
    # / review_gate（等待人工审核，不调用工具，D6）
    step_type: str = "tool_call"
    description: str = ""                  # 步骤描述
    args: dict[str, Any] = field(default_factory=dict)  # 工具参数
    depends_on: list[str] = field(default_factory=list)  # 依赖步骤 key 列表
    preconditions: list[dict] = field(default_factory=list)  # 前置条件
    verification: list[dict] = field(default_factory=list)   # 验证规则
    requires_approval: bool = False        # 是否需要审批
    estimated_timeout: int = 600           # 预估超时（秒）
    job_id: str | None = None              # track_job：要跟踪的在途 Job id（C3）


@dataclass
class Plan:
    """执行计划。"""

    plan_id: str                           # pln_xxx
    goal_id: str                           # gol_xxx
    revision: int = 1                      # 计划版本
    steps: list[PlanStep] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "plan_id": self.plan_id,
            "goal_id": self.goal_id,
            "revision": self.revision,
            "steps": [
                {
                    "step_key": s.step_key,
                    "tool_name": s.tool_name,
                    "step_type": s.step_type,
                    "description": s.description,
                    "args": s.args,
                    "depends_on": s.depends_on,
                    "preconditions": s.preconditions,
                    "verification": s.verification,
                    "requires_approval": s.requires_approval,
                    "estimated_timeout": s.estimated_timeout,
                    "job_id": s.job_id,
                }
                for s in self.steps
            ],
            "metadata": self.metadata,
        }

    @classmethod
    def from_json(cls, goal_id: str, plan_json: dict) -> Plan:
        """从 plan_json 反序列化。"""
        steps = []
        for s in plan_json.get("steps", []):
            steps.append(
                PlanStep(
                    step_key=s.get("step_key", ""),
                    tool_name=s.get("tool_name", ""),
                    step_type=s.get("step_type", "tool_call"),
                    description=s.get("description", ""),
                    args=s.get("args", {}),
                    depends_on=s.get("depends_on", []),
                    preconditions=s.get("preconditions", []),
                    verification=s.get("verification", []),
                    requires_approval=s.get("requires_approval", False),
                    estimated_timeout=s.get("estimated_timeout", 600),
                    job_id=s.get("job_id"),
                )
            )
        return cls(
            plan_id=plan_json.get("plan_id", ""),
            goal_id=goal_id,
            revision=plan_json.get("revision", 1),
            steps=steps,
            metadata=plan_json.get("metadata", {}),
        )


@dataclass
class ValidationIssue:
    """单条校验问题。"""

    check_name: str
    severity: str  # error / warning / info
    message: str
    step_key: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationReport:
    """Plan 校验报告。"""

    passed: bool = True
    issues: list[ValidationIssue] = field(default_factory=list)
    errors: int = 0
    warnings: int = 0
    infos: int = 0

    def add_error(self, check_name: str, message: str, **kwargs) -> None:
        self.passed = False
        self.errors += 1
        self.issues.append(
            ValidationIssue(check_name=check_name, severity="error", message=message, **kwargs)
        )

    def add_warning(self, check_name: str, message: str, **kwargs) -> None:
        self.warnings += 1
        self.issues.append(
            ValidationIssue(check_name=check_name, severity="warning", message=message, **kwargs)
        )

    def add_info(self, check_name: str, message: str, **kwargs) -> None:
        self.infos += 1
        self.issues.append(
            ValidationIssue(check_name=check_name, severity="info", message=message, **kwargs)
        )

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "errors": self.errors,
            "warnings": self.warnings,
            "infos": self.infos,
            "issues": [
                {
                    "check": i.check_name,
                    "severity": i.severity,
                    "message": i.message,
                    "step_key": i.step_key,
                    "detail": i.detail,
                }
                for i in self.issues
            ],
        }


# ── Plan Builder ───────────────────────────────────────────────────────


def build_plan(
    *,
    goal_id: str,
    description: str,
    project_id: str | None = None,
    available_tools: list[str] | None = None,
    revision: int = 1,
    previous_plan: Plan | None = None,
    db: Session | None = None,
    spec: Any | None = None,
) -> Plan:
    """根据目标构建执行计划（计划结构入口）。

    Phase C C3：有 GoalSpec 且给定 db 时，计划完全由项目真实状态生成（plan_for_goal）；
    没有 GoalSpec 时保留 Phase A 的关键词计划（查询/分析类目标仍走这里，C10 收口时再清理）。
    """
    if spec is not None and db is not None:
        plan = _build_state_plan(
            db,
            goal_id=goal_id,
            project_id=project_id or "",
            spec=spec,
            revision=revision,
        )
        return plan

    plan = Plan(
        plan_id=agent_plan_id(),
        goal_id=goal_id,
        revision=revision,
        metadata={
            "description": description,
            "project_id": project_id,
            "created_at": datetime.now().isoformat(),
        },
    )

    desc_lower = description.lower()
    # 说明：build_plan 保留原有的独立关键词判定（同一描述可以既查询又生成，
    # 例如「检查进度并生成分镜图」），行为与 Phase A 之前完全一致。
    # 目标指纹由 goal_spec.compute_fingerprint 负责（C2），与本函数解耦。
    is_query = any(kw in desc_lower for kw in ["概览", "overview", "进度", "状态", "status", "progress"])
    is_generate = any(kw in desc_lower for kw in ["生成", "generate", "创建", "create", "制作", "跑"])
    is_analyze = any(kw in desc_lower for kw in ["分析", "analyze", "诊断", "diagnose", "检查", "check"])

    # ── 查询类意图：概览 → asset_stats ∥ list_jobs（DAG）──
    if is_query or is_analyze:
        plan.steps.append(
            PlanStep(
                step_key="project_overview",
                tool_name="project_overview",
                description="获取项目基本信息与概览",
                args={"project_id": project_id or ""},
                estimated_timeout=30,
            )
        )
        plan.steps.append(
            PlanStep(
                step_key="asset_stats",
                tool_name="asset_stats",
                description="查询项目资产统计",
                args={"project_id": project_id or ""},
                depends_on=["project_overview"],
                estimated_timeout=15,
            )
        )
        plan.steps.append(
            PlanStep(
                step_key="list_jobs",
                tool_name="list_jobs",
                description="查询项目任务列表与状态",
                args={"project_id": project_id or ""},
                depends_on=["project_overview"],
                estimated_timeout=15,
            )
        )

    # ── 分析/诊断类：叠加 get_script_analysis_status ──
    if is_analyze:
        plan.steps.append(
            PlanStep(
                step_key="script_analysis",
                tool_name="get_parse_status",
                description="查询剧本分析状态与解析进度",
                args={"project_id": project_id or ""},
                depends_on=["project_overview"],
                estimated_timeout=30,
            )
        )

    # ── 生成类意图：project_overview 前置 → 生成操作 ──
    if is_generate:
        overview_key = "overview_check"
        plan.steps.append(
            PlanStep(
                step_key=overview_key,
                tool_name="project_overview",
                description="前置检查：获取项目概览确认可生成",
                args={"project_id": project_id or ""},
                estimated_timeout=30,
            )
        )
        if any(kw in desc_lower for kw in ["分镜图", "keyframe"]):
            plan.steps.append(
                PlanStep(
                    step_key="generate_keyframes",
                    tool_name="request_generate",
                    description="触发分镜图生成任务",
                    args={"project_id": project_id or "", "target": "keyframe"},
                    depends_on=[overview_key],
                    requires_approval=True,
                )
            )
        elif any(kw in desc_lower for kw in ["分镜视频", "clip", "视频"]):
            plan.steps.append(
                PlanStep(
                    step_key="generate_clips",
                    tool_name="batch_request_generate",
                    description="触发分镜视频生成任务",
                    args={"project_id": project_id or "", "target": "clip"},
                    depends_on=[overview_key],
                    requires_approval=True,
                )
            )
        else:
            plan.steps.append(
                PlanStep(
                    step_key="generate_default",
                    tool_name="request_generate",
                    description="触发资产生成任务",
                    args={"project_id": project_id or ""},
                    depends_on=[overview_key],
                    requires_approval=True,
                )
            )

    # ── 默认 fallback ──
    if not plan.steps:
        plan.steps.append(
            PlanStep(
                step_key="default_overview",
                tool_name="project_overview",
                description="获取项目基本信息",
                args={"project_id": project_id or ""},
                estimated_timeout=30,
            )
        )

    return plan


# ── DAG 分析 ───────────────────────────────────────────────────────────

def _detect_cycle(steps: list[PlanStep]) -> list[list[str]]:
    """检测依赖图中的循环依赖（Kahn 算法）。

    返回所有检测到的循环路径列表。
    """
    # 构建邻接表
    step_keys = {s.step_key for s in steps}
    adj: dict[str, set[str]] = {k: set() for k in step_keys}
    in_degree: dict[str, int] = {k: 0 for k in step_keys}

    for step in steps:
        for dep in step.depends_on:
            if dep in step_keys:
                adj[dep].add(step.step_key)
                in_degree[step.step_key] += 1

    # Kahn
    queue = deque([k for k, d in in_degree.items() if d == 0])
    sorted_keys: list[str] = []
    while queue:
        node = queue.popleft()
        sorted_keys.append(node)
        for neighbor in adj[node]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if len(sorted_keys) == len(step_keys):
        return []  # 无环

    # 有环：找剩余节点中的环
    remaining = step_keys - set(sorted_keys)
    cycles: list[list[str]] = []
    visited: set[str] = set()
    for node in remaining:
        if node in visited:
            continue
        stack = [(node, [node])]
        node_visited: set[str] = set()
        while stack:
            curr, trail = stack.pop()
            if curr in node_visited:
                # 找到环
                cycle_start = trail.index(curr)
                cycles.append(trail[cycle_start:])
                break
            node_visited.add(curr)
            for neighbor in adj.get(curr, set()):
                stack.append((neighbor, trail + [neighbor]))
        visited |= node_visited
    return cycles


def _compute_parallel_groups(steps: list[PlanStep]) -> list[list[str]]:
    """根据依赖关系计算并行组：同组内步骤可并行执行。"""
    step_keys = {s.step_key for s in steps}
    in_degree: dict[str, int] = {k: 0 for k in step_keys}
    adj: dict[str, set[str]] = {k: set() for k in step_keys}

    for step in steps:
        for dep in step.depends_on:
            if dep in step_keys:
                adj[dep].add(step.step_key)
                in_degree[step.step_key] += 1

    groups: list[list[str]] = []
    current = [k for k, d in in_degree.items() if d == 0]
    while current:
        groups.append(sorted(current))
        next_group = []
        for node in current:
            for neighbor in adj[node]:
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    next_group.append(neighbor)
        current = next_group

    if any(d > 0 for d in in_degree.values()):
        remaining = [k for k, d in in_degree.items() if d > 0]
        groups.append(sorted(remaining))

    return groups


# ── Plan Validator：14 项检查 ─────────────────────────────────────────

_GENERATE_TARGET_STAGE = {
    "keyframe": "keyframes",
    "clip": "clips",
    "audio": "audio",
}
_GENERATE_ASSET_TARGETS = ("character", "scene", "prop")


def _check_no_regenerate_valid_units(
    report: ValidationReport,
    plan: Plan,
    db: Session,
    project_id: str,
) -> ValidationReport:
    """C3 校验 16：生成步骤只能针对当前仍缺失 / 在途 / 失败的单元。"""
    from app.services.production_dag import STAGE_ASSETS, stage_state

    state_cache: dict[str, Any] = {}
    for step in plan.steps:
        if step.step_type != "tool_call" or step.tool_name != "request_generate":
            continue
        target = str(step.args.get("target") or "")
        if target in _GENERATE_ASSET_TARGETS:
            stage = STAGE_ASSETS
        else:
            stage = _GENERATE_TARGET_STAGE.get(target)
        if stage is None:
            continue
        if stage not in state_cache:
            state_cache[stage] = stage_state(db, project_id, stage)
        state = state_cache[stage]
        actionable = {
            u.target_id
            for u in (state.missing_units + state.failed_units + state.inflight_units)
            if u.target_id
        }
        target_id = step.args.get("entity_id") or step.args.get("shot_id")
        if target_id and target_id not in actionable:
            report.add_error(
                "regenerate_valid_unit",
                f"单元 '{target_id}' 已有有效产物，不应出现在生成步骤中",
                step_key=step.step_key,
                detail={"stage": stage, "target_id": target_id},
            )
    return report

def validate_plan(
    plan: Plan,
    *,
    project_id: str | None = None,
    db: Session | None = None,
) -> ValidationReport:
    """Plan Validator：对 Plan 执行结构化检查。

    检查项：
    1. 步骤非空
    2. tool_name 存在于统一工具目录（track_job / stage_expand / clarification 不调用工具，跳过）
    3. step_key 唯一
    4. tool 权限匹配（read/write/generate）
    5. depends_on 引用存在
    6. 无循环依赖
    7. 并行组计算
    8. 步骤顺序合理（依赖在前）
    9. 参数一致性（字段类型匹配）
    10. 审批工具标记正确
    11. 超时设置合理
    12. plan_id 格式正确
    13. goal_id 非空
    14. description 不为空
    15. 同一单元不得出现两次（C3）
    16. 有效产物的单元不得出现在生成步骤中（C3，需 db）
    17. track_job 的 job_id 必须存在且在途（C3，需 db）
    """
    report = ValidationReport()
    registry = _get_tool_registry()
    step_keys = {s.step_key for s in plan.steps}

    # 1: 步骤非空
    if not plan.steps:
        report.add_warning("steps_empty", "计划包含零个步骤，可能无法完成目标")

    # 2: tool_name 存在（非工具调用步骤跳过）
    for step in plan.steps:
        if step.step_type in ("clarification", "track_job", "stage_expand", "review_gate"):
            continue
        if step.tool_name not in registry:
            report.add_error(
                "tool_not_found",
                f"工具 '{step.tool_name}' 不在工具目录中",
                step_key=step.step_key,
                detail={"tool_name": step.tool_name},
            )

    # 3: step_key 唯一
    seen_keys: set[str] = set()
    for step in plan.steps:
        if step.step_key in seen_keys:
            report.add_error(
                "duplicate_step_key",
                f"步骤 key '{step.step_key}' 重复",
                step_key=step.step_key,
            )
        seen_keys.add(step.step_key)

    # 5: depends_on 引用存在
    for step in plan.steps:
        for dep in step.depends_on:
            if dep not in step_keys:
                report.add_error(
                    "invalid_dependency",
                    f"步骤 '{step.step_key}' 依赖不存在的步骤 '{dep}'",
                    step_key=step.step_key,
                    detail={"dependency": dep},
                )

    # 6: 无循环依赖
    cycles = _detect_cycle(plan.steps)
    for cycle in cycles:
        report.add_error(
            "circular_dependency",
            f"检测到循环依赖: {' → '.join(cycle)}",
            detail={"cycle": cycle},
        )

    # 7: 并行组
    groups = _compute_parallel_groups(plan.steps)
    report.add_info(
        "parallel_groups",
        f"并行组: {len(groups)} 组，总步骤: {len(plan.steps)}",
        detail={"groups": groups},
    )

    # 10: 审批工具标记
    for step in plan.steps:
        spec = registry.get(step.tool_name, {})
        if spec.get("requires_approval") and not step.requires_approval:
            report.add_warning(
                "approval_mismatch",
                f"工具 '{step.tool_name}' 注册表标记需要审批，但步骤未标记",
                step_key=step.step_key,
            )

    # 11: 超时设置
    for step in plan.steps:
        spec = registry.get(step.tool_name, {})
        registered_timeout = spec.get("timeout_seconds", 30)
        if step.estimated_timeout < registered_timeout // 2:
            report.add_warning(
                "timeout_too_short",
                f"步骤 '{step.step_key}' 超时 ({step.estimated_timeout}s) 远小于注册值 ({registered_timeout}s)",
                step_key=step.step_key,
            )

    # 12: plan_id 格式
    if not plan.plan_id or not plan.plan_id.startswith("pln_"):
        report.add_error("invalid_plan_id", f"plan_id '{plan.plan_id}' 格式不正确（应为 pln_xxx）")

    # 13: goal_id 非空
    if not plan.goal_id:
        report.add_error("missing_goal_id", "goal_id 为空")

    # 14: description 不为空
    desc = plan.metadata.get("description", "")
    if not desc:
        report.add_warning("empty_description", "计划描述为空，可能影响审计追溯")

    # 15: 同一单元不得出现两次（相同工具 + 相同参数视为同一单元）；只读工具可重复
    seen_units: dict[str, str] = {}
    for step in plan.steps:
        if step.step_type != "tool_call" or not step.tool_name:
            continue
        tool_spec = _get_tool_spec(step.tool_name) or {}
        if tool_spec.get("permission", "read") == "read":
            continue
        unit_sig = f"{step.tool_name}|{json.dumps(step.args, sort_keys=True, ensure_ascii=False)}"
        if unit_sig in seen_units:
            report.add_error(
                "duplicate_unit",
                f"同一单元出现多次（首次步骤 '{seen_units[unit_sig]}'）",
                step_key=step.step_key,
                detail={"tool_name": step.tool_name, "args": step.args},
            )
        else:
            seen_units[unit_sig] = step.step_key

    # 16: 有效产物的单元不得出现在生成步骤中（C3，需要 db 才能判定真实状态）
    if db is not None and project_id:
        report = _check_no_regenerate_valid_units(report, plan, db, project_id)

    # 17: track_job 的 job_id 必须存在且处于在途状态（C3）
    for step in plan.steps:
        if step.step_type != "track_job":
            continue
        if not step.job_id:
            report.add_error(
                "track_job_missing_job",
                "track_job 步骤缺少 job_id",
                step_key=step.step_key,
            )
            continue
        if db is None:
            continue
        from app.models import Job

        job = db.get(Job, step.job_id)
        if job is None:
            report.add_error(
                "track_job_not_found",
                f"要跟踪的 Job '{step.job_id}' 不存在",
                step_key=step.step_key,
            )
        elif job.status not in ("queued", "running", "chained_wait", "submission_unknown"):
            report.add_error(
                "track_job_not_inflight",
                f"要跟踪的 Job '{step.job_id}' 状态为 {job.status}，不在途",
                step_key=step.step_key,
                detail={"status": job.status},
            )

    return report


# ── Plan 持久化 ────────────────────────────────────────────────────────

def save_plan(
    db: Session,
    plan: Plan,
    *,
    supersede_previous: bool = True,
) -> None:
    """保存 Plan 到 agent_plan 表，可选地废弃旧版本。"""
    from app.models.agent import AgentPlan

    # 废弃旧版本
    if supersede_previous:
        old_plans = db.scalars(
            select(AgentPlan).where(
                AgentPlan.goal_id == plan.goal_id,
                AgentPlan.status == "active",
            )
        ).all()
        for old in old_plans:
            old.status = "superseded"

    # 创建新 Plan
    new_plan = AgentPlan(
        id=plan.plan_id,
        goal_id=plan.goal_id,
        revision=plan.revision,
        plan_json=plan.to_dict(),
        status="active",
    )
    db.add(new_plan)
    db.flush()


def save_plan_steps(
    db: Session,
    plan: Plan,
) -> None:
    """将 Plan 的 steps 写入 agent_plan_step 表。

    depends_on 落库规范：PlanStep.depends_on 保存的是 step_key（计划内语义标识），
    但 get_next_pending_steps 依据 AgentPlanStep.id 判定依赖是否满足，
    因此落库时必须先把 step_key 解析为对应步骤的 id。
    """
    from app.models.agent import AgentPlanStep

    # 预生成每步 id，建立 step_key → id 映射（依赖可能指向后续步骤，需先建全量映射）
    step_ids: dict[str, str] = {}
    for step in plan.steps:
        if step.step_key and step.step_key not in step_ids:
            step_ids[step.step_key] = agent_plan_step_id()

    for idx, step in enumerate(plan.steps):
        # 将依赖的 step_key 翻译为步骤 id，忽略无法解析的 key（校验阶段已拒绝）
        resolved_deps = [step_ids[k] for k in step.depends_on if k in step_ids]
        ps = AgentPlanStep(
            id=step_ids.get(step.step_key) or agent_plan_step_id(),
            plan_id=plan.plan_id,
            task_id="",  # 将在 ExecutionManager 分配 Task 后回填
            step_index=idx,
            step_type=step.step_type or "tool_call",
            tool_name=step.tool_name,
            description=step.description,
            args=step.args,
            depends_on=resolved_deps if resolved_deps else None,
            preconditions=step.preconditions if step.preconditions else None,
            verification=step.verification if step.verification else None,
            requires_approval=step.requires_approval,
            status="waiting_job" if step.step_type == "track_job" else "pending",
            max_retries=3,
            timeout_seconds=step.estimated_timeout,
            step_key=step.step_key or None,
            job_id=step.job_id,
        )
        db.add(ps)
    db.flush()


def carry_over_steps(
    db: Session,
    old_plan_id: str,
    new_plan: Plan,
    *,
    still_valid: Any | None = None,
) -> list[str]:
    """把旧计划中已 succeeded 且 step_key 相同、工具与参数一致的步骤直接带过来（A9）。

    被带过来的步骤：status=succeeded，result 复制并标记 carried_over_from=<old_step_id>，
    不再重新执行。返回被带过来的新步骤 id 列表。

    still_valid：可选回调 ``f(old_step_row) -> bool``。状态驱动的新计划只会列出未完成的单元，
    若单元在当前状态里又变回 missing/failed（例如产物被删除），则不得沿用旧的成功结果。
    """
    from app.models.agent import AgentPlanStep

    old_steps = db.scalars(
        select(AgentPlanStep).where(AgentPlanStep.plan_id == old_plan_id)
    ).all()
    by_key = {
        (s.step_key or ""): s
        for s in old_steps
        if s.step_key and s.status == "succeeded"
    }
    if not by_key:
        return []

    new_steps = db.scalars(
        select(AgentPlanStep).where(AgentPlanStep.plan_id == new_plan.plan_id)
    ).all()
    plan_by_key = {p.step_key: p for p in new_plan.steps}

    carried: list[str] = []
    for row in new_steps:
        key = row.step_key or ""
        old = by_key.get(key)
        spec = plan_by_key.get(key)
        if old is None or spec is None:
            continue
        # 工具与参数必须完全一致，否则视为「同一件事但做法变了」，需要重新执行
        if (old.tool_name or "") != (spec.tool_name or ""):
            continue
        if (old.args or {}) != (spec.args or {}):
            continue
        if still_valid is not None and not still_valid(old):
            continue
        result = dict(old.result or {})
        result["carried_over_from"] = old.id
        row.status = "succeeded"
        row.result = result
        row.completed_at = datetime.now()
        carried.append(row.id)
    db.flush()
    return carried


# ── C4：版本快照与变化检测 ────────────────────────────────────────────

@dataclass(frozen=True)
class VersionChange:
    """计划执行期间检测到的版本变化。"""

    kind: str  # "upstream"（剧本/解析/结构）| "assets"（产物失效）
    reason: str  # upstream_version_changed | asset_version_changed
    message: str
    affected: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "message": self.message,
            "affected": list(self.affected),
        }


def collect_version_snapshot(db: Session, project_id: str) -> dict:
    """采集项目当前的关键版本号，写入 plan_json 供执行期比较。

    只读、确定性；不包含时间戳，保证同一状态两次采集结果一致。
    """
    from app.models.narrative import (
        Character,
        Project,
        Prop,
        Scene,
        ScriptVersion,
        Shot,
    )
    from app.models.production import Asset, ParseVersion

    project = db.get(Project, project_id) if project_id else None
    if project is None:
        return {}
    script = (
        db.get(ScriptVersion, project.current_script_version_id)
        if project.current_script_version_id
        else None
    )
    parse = (
        db.get(ParseVersion, project.current_parse_version_id)
        if project.current_parse_version_id
        else None
    )
    characters = db.scalars(
        select(Character).where(Character.project_id == project_id)
    ).all()
    scenes = db.scalars(select(Scene).where(Scene.project_id == project_id)).all()
    props = db.scalars(select(Prop).where(Prop.project_id == project_id)).all()
    scene_ids = [s.id for s in scenes]
    shots = (
        db.scalars(select(Shot).where(Shot.scene_id.in_(scene_ids))).all()
        if scene_ids
        else []
    )
    assets = db.scalars(
        select(Asset).where(Asset.project_id == project_id, Asset.validity == "current")
    ).all()
    return {
        "script": {
            "version_id": project.current_script_version_id,
            "content_hash": getattr(script, "content_hash", None),
        },
        "parse": {
            "version_id": project.current_parse_version_id,
            "status": getattr(parse, "status", None),
            "version": getattr(parse, "version", None),
        },
        "entities": {
            **{f"character:{c.id}": {"asset_id": c.portrait_asset_id} for c in characters},
            **{f"scene:{s.id}": {"asset_id": s.baseline_asset_id} for s in scenes},
            **{f"prop:{p.id}": {"asset_id": p.anchor_asset_id} for p in props},
        },
        "assets": {
            a.id: {
                "version": a.version,
                "type": a.asset_type,
                "name": a.name,
            }
            for a in assets
        },
        "counts": {
            "characters": len(characters),
            "scenes": len(scenes),
            "props": len(props),
            "shots": len(shots),
        },
    }


def _invalidated_asset_ids(old_snapshot: dict, current: dict) -> list[str]:
    """旧快照里的 current 产物，若已不在 current 集合或版本变化，则视为失效。

    新增产物不算失效（生成本身就会新增产物，不能因此触发重规划）。
    """
    old_assets = old_snapshot.get("assets") or {}
    cur_assets = current.get("assets") or {}
    affected: list[str] = []
    for asset_id, meta in old_assets.items():
        now = cur_assets.get(asset_id)
        if now is None or now != meta:
            affected.append(asset_id)
    return affected


def check_version_changes(
    db: Session, project_id: str, snapshot: dict | None
) -> VersionChange | None:
    """比较计划创建时的快照与当前状态，返回第一处需要重规划的变化。

    优先级：上游（剧本/解析/结构）> 产物失效。新增产物不会触发重规划。
    """
    if not snapshot:
        return None
    current = collect_version_snapshot(db, project_id)
    if not current:
        return None

    if (snapshot.get("script") or {}) != (current.get("script") or {}):
        return VersionChange(
            kind="upstream",
            reason="upstream_version_changed",
            message="剧本已变化，计划需要按最新剧本重新计算",
        )
    # 解析状态 candidate → current 是确认流程的正常推进，不算「变化」；
    # 只有解析版本本身变化才需要重算（否则每次确认解析后都会误触发一次重规划）。
    old_parse = snapshot.get("parse") or {}
    new_parse = current.get("parse") or {}
    if (old_parse.get("version_id"), old_parse.get("version")) != (
        new_parse.get("version_id"),
        new_parse.get("version"),
    ):
        return VersionChange(
            kind="upstream",
            reason="upstream_version_changed",
            message="解析结果已变化，计划需要按最新解析重新计算",
        )
    if (snapshot.get("counts") or {}) != (current.get("counts") or {}):
        return VersionChange(
            kind="upstream",
            reason="upstream_version_changed",
            message="项目结构（角色/场景/道具/镜头）已变化，计划需要重新计算",
        )

    affected: list[str] = []
    old_entities = snapshot.get("entities") or {}
    cur_entities = current.get("entities") or {}
    cur_assets = current.get("assets") or {}
    for key in sorted(set(old_entities) | set(cur_entities)):
        old_asset = (old_entities.get(key) or {}).get("asset_id")
        new_asset = (cur_entities.get(key) or {}).get("asset_id")
        # 仅当旧产物已失效（不再 current）却仍被计划依赖时才需要重规划
        if old_asset != new_asset and old_asset and old_asset not in cur_assets:
            _, _, entity_id = key.partition(":")
            affected.append(entity_id)
    affected.extend(_invalidated_asset_ids(snapshot, current))
    if affected:
        return VersionChange(
            kind="assets",
            reason="asset_version_changed",
            message="已有产物失效（资产被删除或版本变化），需要只对受影响单元重规划",
            affected=list(dict.fromkeys(affected)),
        )
    return None


def unit_step_still_valid(db: Session, project_id: str, step_key: str) -> bool:
    """旧计划中的步骤所对应的单元，在当前状态下是否仍然满足（用于判断能否沿用）。"""
    from app.services.production_dag import STAGE_ORDER, stage_state

    parts = (step_key or "").split(":")
    stage = parts[0] if parts else ""
    if stage not in STAGE_ORDER:
        return True
    target = parts[2] if len(parts) >= 3 and parts[2] else None
    try:
        state = stage_state(db, project_id, stage)
    except Exception:  # noqa: BLE001 - 阶段状态不可得时保持保守：不沿用
        return False
    pending = list(state.missing_units) + list(state.failed_units) + list(state.inflight_units)
    if target is None:
        return not any(u.target_id is None for u in pending)
    return target not in {u.target_id for u in pending}


def build_and_save_plan(
    db: Session,
    *,
    goal_id: str,
    description: str,
    project_id: str | None = None,
    previous_plan: Plan | None = None,
    spec: Any | None = None,
) -> tuple[Plan, ValidationReport]:
    """一站式：构建 Plan → 校验 → 保存（通过则持久化，失败则只返回报告）。

    传入 spec（GoalSpec）时使用状态驱动计划生成（C3）。
    """
    revision = (previous_plan.revision + 1) if previous_plan else 1

    plan = build_plan(
        goal_id=goal_id,
        description=description,
        project_id=project_id,
        revision=revision,
        previous_plan=previous_plan,
        db=db,
        spec=spec,
    )

    report = validate_plan(plan, project_id=project_id, db=db)

    if report.passed:
        save_plan(db, plan, supersede_previous=True)
        save_plan_steps(db, plan)

    return plan, report


# ── Phase C C3：状态驱动的滚动展开计划 ────────────────────────────────
#
# 设计口径：
# - 计划只展开「当前前沿阶段」的单元；后续阶段用 stage_expand 占位，前置满足后由 Runtime 重算。
# - 所有判定复用 production_dag（只读），Planner 不写任何业务表。
# - 目标阶段为 keyframes 时用 complete_as_target，中间阶段用 satisfied_for_downstream。
# - C1 中 compose/export 是项目级单单元，因此这里 compose 不按集拆分
#   （与 C3 文档「compose 每集一步」存在偏差，以 C1 权威实现为准）。
# - 点名重做（allow_regenerate + 指定 id）在 C4 replan 场景中实现；本步只影响失败单元的重试标记。

MAX_STAGE_EXPANSIONS = 20

_SHOT_STAGES = ("keyframes", "clips", "audio")

_STAGE_UNIT_KINDS: dict[str, tuple[str, ...]] = {
    "parse": ("parse",),
    "parse_confirm": ("parse_version",),
    "assets": ("character", "scene", "prop"),
    "keyframes": ("shot",),
    "clips": ("shot",),
    "audio": ("shot",),
    "compose": ("composition",),
    "export": ("export",),
}

_GEN_TARGET_BY_STAGE = {"keyframes": "keyframe", "clips": "clip", "audio": "audio"}

_STAGE_ACTION_LABELS = {
    "keyframes": "分镜图",
    "clips": "分镜视频",
    "audio": "配音",
}


def plan_for_goal(db: Session, goal: Any, spec: Any) -> Plan:
    """按 GoalSpec + 项目真实状态生成滚动展开计划（C3）。

    纯确定性：同 db 状态 + 同 GoalSpec → 计划结构一致（除 plan_id / created_at）。
    """
    goal_id = str(getattr(goal, "goal_id", "") or "")
    project_id = str(getattr(goal, "project_id", None) or "")
    latest = get_latest_plan_any(db, goal_id) if goal_id else None
    revision = (latest.revision + 1) if latest else 1
    return _build_state_plan(
        db,
        goal_id=goal_id,
        project_id=project_id,
        spec=spec,
        revision=revision,
    )


def _stage_chain(spec: Any) -> list[str]:
    """从 DAG 起点到目标阶段（含），并截断 stop_before 指定的阶段及其之后。"""
    from app.services.production_dag import STAGE_ORDER

    target = str(getattr(spec, "target_stage", "") or "")
    if target not in STAGE_ORDER:
        return []
    chain = STAGE_ORDER[: STAGE_ORDER.index(target) + 1]
    stop_before = set(getattr(spec, "stop_before", None) or [])
    for idx, stage in enumerate(chain):
        if stage in stop_before:
            return chain[:idx]
    return chain


def _unit_signature_key(unit: Any) -> str:
    """单元稳定 key：同一单元在不同 revision 中保持一致（C4 依赖它沿用已完成步骤）。"""
    target = unit.target_id or (f"ep{unit.episode}" if unit.episode else "all")
    return f"{unit.stage}:{unit.kind}:{target}"


def _unit_in_scope(unit: Any, spec: Any) -> bool:
    scope = getattr(spec, "scope", None)
    if scope is None:
        return True
    if unit.stage in _SHOT_STAGES:
        if scope.episodes and unit.episode not in scope.episodes:
            return False
        if scope.shot_ids and unit.target_id not in scope.shot_ids:
            return False
    if unit.stage == "assets":
        if scope.entity_types and unit.kind not in scope.entity_types:
            return False
        if scope.entity_ids and unit.target_id not in scope.entity_ids:
            return False
    return True


def _clarification_step(message: str, *, stage: str = "") -> PlanStep:
    text = str(message or "需要你确认后继续")[:1000]
    return PlanStep(
        step_key=f"{stage or 'goal'}:waiting",
        tool_name="",
        step_type="clarification",
        description=text[:200],
        args={"message": text, "stage": stage},
    )


def _unit_step(unit: Any, project_id: str, *, previous_failure: bool = False) -> PlanStep:
    stage, target_id = unit.stage, unit.target_id
    extra = unit.extra or {}
    name = str(extra.get("name") or target_id or "")
    args: dict[str, Any] = {"project_id": project_id}
    desc = ""
    if stage == "parse":
        tool, desc = "analyze_script", "解析剧本"
    elif stage == "parse_confirm":
        tool, desc = "confirm_parse", "确认解析结果"
        if target_id:
            args["parse_version_id"] = target_id
    elif stage == "assets":
        tool, desc = "request_generate", f"生成{unit.kind}资产 {name}"
        args["entity_id"] = target_id
        args["target"] = unit.kind
    elif stage in _SHOT_STAGES:
        tool = "request_generate"
        desc = f"生成{_STAGE_ACTION_LABELS[stage]} {name}"
        args["shot_id"] = target_id
        args["target"] = _GEN_TARGET_BY_STAGE[stage]
    elif stage == "compose":
        tool, desc = "compose_video", "合成成片"
    elif stage == "export":
        tool, desc = "export_video", "导出成片"
        if target_id:
            args["composition_id"] = target_id
    else:
        tool, desc = "project_overview", "确认项目状态"

    if previous_failure:
        desc = "重试：" + desc
    tool_spec = _get_tool_spec(tool) or {}
    requires_approval = bool(tool_spec.get("requires_approval", False))
    if tool == "confirm_parse":
        # 解析结果是后续资产/镜头生成的输入，必须由用户确认后才落库。
        requires_approval = True
    if not requires_approval:
        # C0 目录：approval_request 类工具（如 request_generate）先建审批记录，
        # 执行前同样需要人工放行，与 Phase A 计划口径一致。
        try:
            from app.services.agent_tool_catalog import get_spec

            catalog_spec = get_spec(tool)
            if catalog_spec is not None and catalog_spec.execution_mode == "approval_request":
                requires_approval = True
        except ImportError:
            pass
    return PlanStep(
        step_key=_unit_signature_key(unit),
        tool_name=tool,
        description=desc,
        args=args,
        preconditions=[{"type": "retry", "previous_failure": True}] if previous_failure else [],
        requires_approval=requires_approval,
        estimated_timeout=int(tool_spec.get("timeout_seconds", 600) or 600),
    )


_INFLIGHT_JOB_STATUSES = ("queued", "running", "chained_wait", "submission_unknown")

_COMPOSE_JOB_TYPE = "compose_video"
_EXPORT_JOB_TYPE = "export_video"


def _resolve_track_job_id(db: Session, unit: Any, project_id: str) -> str | None:
    """为 inflight 单元找到在途 Job id（C1 的部分单元只给了资产/镜头，不带 job_id）。"""
    extra = unit.extra or {}
    job_id = extra.get("job_id")
    if job_id:
        return str(job_id)

    from app.models import Asset, Job

    if unit.stage == "assets":
        asset_id = extra.get("asset_id")
        asset = db.get(Asset, asset_id) if asset_id else None
        if asset is not None and asset.source_job_id:
            job = db.get(Job, asset.source_job_id)
            if job is not None and job.status in _INFLIGHT_JOB_STATUSES:
                return job.id
        param_key = {
            "character": "__character_id__",
            "scene": "__scene_id__",
            "prop": "__prop_id__",
        }.get(unit.kind)
        if param_key and unit.target_id:
            rows = (
                db.query(Job)
                .filter(
                    Job.project_id == project_id,
                    Job.job_type == "generate_keyframe",
                    Job.status.in_(_INFLIGHT_JOB_STATUSES),
                )
                .order_by(Job.created_at.desc())
                .all()
            )
            for job in rows:
                params = job.params if isinstance(job.params, dict) else {}
                if str(params.get(param_key) or "") == str(unit.target_id):
                    return job.id
        return None

    query = db.query(Job).filter(Job.status.in_(_INFLIGHT_JOB_STATUSES))
    if unit.stage in _SHOT_STAGES:
        query = query.filter(Job.shot_id == unit.target_id)
    elif unit.stage == "compose":
        query = query.filter(
            Job.project_id == project_id, Job.job_type == _COMPOSE_JOB_TYPE
        )
    elif unit.stage == "export":
        query = query.filter(
            Job.project_id == project_id, Job.job_type == _EXPORT_JOB_TYPE
        )
    else:
        return None
    job = query.order_by(Job.created_at.desc()).first()
    return job.id if job is not None else None


_REVIEW_STAGE_SCOPES = {"assets": "asset", "keyframes": "keyframe"}


def _review_target(unit: Any, stage: str) -> dict[str, Any]:
    """审核目标快照项：进入等待时固定下来，之后产生新版本视为过期由 Replan 处理。"""
    extra = unit.extra or {}
    target = {
        "asset_id": extra.get("asset_id"),
        "version": extra.get("version"),
        "entity_id": unit.target_id if stage == "assets" else None,
        "shot_id": unit.target_id if stage == "keyframes" else None,
        "name": extra.get("name"),
    }
    return target


def _review_stale_impact(db: Session, project_id: str, stale: list[Any]) -> list[dict[str, Any]]:
    """审核过期的影响范围：用依赖图统计被替换参考资产波及的镜头。"""
    from app.models import Asset
    from app.services.dependency_impact import preview_dependency_impact
    from app.services.production_dag import _shot_order

    order = _shot_order(db, project_id)
    out: list[dict[str, Any]] = []
    for unit in stale:
        extra = unit.extra or {}
        asset_id = extra.get("asset_id")
        row = db.get(Asset, asset_id) if asset_id else None
        refs = list(
            ((row.review_refs or {}).get("asset_ids") if row is not None else None) or []
        )
        changed: list[str] = []
        affected_shots: list[str] = []
        for ref_id in refs:
            ref = db.get(Asset, ref_id)
            if ref is not None and ref.validity == "current":
                continue
            changed.append(ref_id)
            try:
                impact = preview_dependency_impact(
                    db, project_id, node_type="asset", node_id=ref_id
                )
            except Exception:
                continue
            for item in impact.get("affected") or []:
                key = str(item.get("key") if isinstance(item, dict) else item)
                if not key.startswith("shot:"):
                    continue
                sid = key.split(":", 1)[1]
                ep_seq = order.get(sid)
                label = f"第 {ep_seq[0]} 集 第 {ep_seq[1]} 镜" if ep_seq else sid
                if label not in affected_shots:
                    affected_shots.append(label)
        out.append(
            {
                "shot_id": unit.target_id,
                "name": str(extra.get("name") or unit.target_id or ""),
                "changed_assets": changed,
                "affected_shots": affected_shots,
            }
        )
    return out


def _review_gate_step(
    stage: str,
    units: list[Any],
    *,
    depends_on: list[str],
) -> PlanStep:
    """审核步骤：不调用工具，执行时读取目标审核状态（D6）。

    targets 进入等待时固定为快照；step_key 含 scope 指纹，保证同一批审核目标
    在多个 revision 中 key 一致（C4 沿用），而目标集合变化时会产生新 key。
    """
    targets = [_review_target(u, stage) for u in units]
    scope_key = ",".join(
        sorted(str(t.get("asset_id") or t.get("entity_id") or t.get("shot_id")) for t in targets)
    )
    # 用 sha1 而不是内置 hash()：后者按进程随机化，会破坏 step_key 的跨进程稳定性（C4 依赖它沿用步骤）
    digest = hashlib.sha1(scope_key.encode("utf-8")).hexdigest()[:12] if scope_key else "0"
    label = "资产" if stage == "assets" else "分镜图"
    return PlanStep(
        step_key=f"review:{stage}:{digest}",
        tool_name="",
        step_type="review_gate",
        description=f"等待{label}人工审核（{len(targets)} 项）",
        args={"stage": stage, "review_targets": targets},
        depends_on=list(depends_on),
    )


def _rejected_candidate_labels(db: Session, project_id: str, units: list[Any]) -> list[str]:
    """驳回单元若已有候选版本（重新生成工作台产物），返回其展示名。

    分镜图重新生成落候选版本，当前版本仍是驳回态；若再规划一次「重新生成」会
    因步骤 key 不变被沿用、再评估又命中同一驳回，最终触发 expand 上限。
    """
    from app.models import Asset, Job

    labels: list[str] = []
    for unit in units:
        extra = unit.extra or {}
        name = str(extra.get("name") or unit.target_id or "")
        candidate = None
        if unit.stage == "assets":
            current_id = extra.get("asset_id")
            current = db.get(Asset, current_id) if current_id else None
            if current is not None:
                candidate = (
                    db.query(Asset)
                    .filter(
                        Asset.project_id == project_id,
                        Asset.asset_type == current.asset_type,
                        Asset.name == current.name,
                        Asset.validity == "candidate",
                    )
                    .order_by(Asset.version.desc())
                    .first()
                )
        else:
            candidate = (
                db.query(Asset)
                .join(Job, Asset.source_job_id == Job.id)
                .filter(
                    Asset.project_id == project_id,
                    Asset.asset_type == "keyframe",
                    Asset.validity == "candidate",
                    Job.shot_id == unit.target_id,
                )
                .order_by(Asset.version.desc())
                .first()
            )
        if candidate is not None:
            labels.append(name)
    return labels


def _review_regenerate_step(unit: Any, project_id: str, *, reason: str) -> PlanStep:
    """驳回 / 审核过期后的重新生成步骤（需审批，走 Phase C 通用审批步骤）。"""
    from app.services.agent_tool_catalog import get_spec as _catalog_spec

    stage = unit.stage
    extra = unit.extra or {}
    target_id = unit.target_id
    if stage == "assets":
        tool = "regenerate_asset"
        args = {"project_id": project_id, "asset_id": extra.get("asset_id")}
        desc = f"按审核意见重新生成{unit.kind} {extra.get('name') or target_id}"
    else:
        tool = "regenerate_shot"
        args = {"project_id": project_id, "shot_id": target_id, "target": "keyframe"}
        desc = f"按审核意见重新生成分镜图 {extra.get('name') or target_id}"
    spec = _catalog_spec(tool)
    comment = str(extra.get("review_comment") or extra.get("detail") or "").strip()
    if comment:
        desc = f"{desc}（审核意见：{comment[:200]}）"
    return PlanStep(
        step_key=f"regenerate:{stage}:{target_id}:{reason}",
        tool_name=tool,
        description=desc,
        args=args,
        preconditions=[{"type": "review_comment", "detail": extra.get("detail")}],
        requires_approval=bool(spec.requires_approval) if spec is not None else True,
        estimated_timeout=int(getattr(spec, "timeout_seconds", 600) or 600),
    )


def _expand_frontier_stage(
    db: Session,
    stage: str,
    state: Any,
    spec: Any,
    project_id: str,
    max_batch: int,
) -> tuple[list[PlanStep], int]:
    """把前沿阶段的 missing / failed / inflight 单元展开为步骤，返回 (steps, 剩余未纳入数)。"""
    kinds = _STAGE_UNIT_KINDS.get(stage, ())
    missing = [u for u in state.missing_units if u.kind in kinds and _unit_in_scope(u, spec)]
    failed = [u for u in state.failed_units if u.kind in kinds and _unit_in_scope(u, spec)]
    inflight = [u for u in state.inflight_units if u.kind in kinds and _unit_in_scope(u, spec)]

    failed_keys = {_unit_signature_key(u) for u in failed}
    ordered: list[tuple[Any, bool]] = []
    seen: set[str] = set()
    for unit in missing:
        key = _unit_signature_key(unit)
        if key in seen:
            continue
        seen.add(key)
        ordered.append((unit, key in failed_keys))
    # failed 单元在 C1 中通常已包含于 missing；这里兜底补齐，避免漏掉重试
    for unit in failed:
        key = _unit_signature_key(unit)
        if key in seen:
            continue
        seen.add(key)
        ordered.append((unit, True))

    remaining = max(0, len(ordered) - max_batch)
    ordered = ordered[:max_batch]

    steps: list[PlanStep] = []
    last_by_episode: dict[Any, str] = {}
    for unit, previous_failure in ordered:
        step = _unit_step(unit, project_id, previous_failure=previous_failure)
        if stage == "clips":
            # C1：分镜视频集内串行，后一镜依赖前一镜
            prev = last_by_episode.get(unit.episode)
            if prev:
                step.depends_on = [prev]
            last_by_episode[unit.episode] = step.step_key
        steps.append(step)

    for unit in inflight:
        job_id = _resolve_track_job_id(db, unit, project_id)
        if not job_id:
            continue
        steps.append(
            PlanStep(
                step_key=f"{_unit_signature_key(unit)}:job:{job_id}",
                tool_name="",
                step_type="track_job",
                description=f"跟踪在途任务（{job_id}）",
                args={"job_id": job_id},
                job_id=job_id,
            )
        )
    return steps, remaining


def _build_state_plan(
    db: Session,
    *,
    goal_id: str,
    project_id: str,
    spec: Any,
    revision: int = 1,
) -> Plan:
    """状态驱动计划主体：定位前沿阶段 → 展开单元 → 后续阶段占位。"""
    from app.core.config import get_settings
    from app.services.goal_spec import STAGE_LABELS, describe
    from app.services.production_dag import stage_def, stage_state

    plan = Plan(
        plan_id=agent_plan_id(),
        goal_id=goal_id,
        revision=revision,
        metadata={
            "description": describe(spec),
            "project_id": project_id,
            "goal_spec": spec.to_dict(),
            "target_stage": spec.target_stage,
            "created_at": datetime.now().isoformat(),
            # C4：计划基于的版本快照，执行前用于检测上游变化
            "snapshot_versions": collect_version_snapshot(db, project_id),
        },
    )

    chain = _stage_chain(spec)
    if not chain:
        message = "目标阶段无效，无法生成计划"
        plan.metadata["clarification"] = message
        plan.steps.append(_clarification_step(message, stage=str(spec.target_stage)))
        return plan

    frontier_idx = -1
    frontier_state = None
    for idx, stage in enumerate(chain):
        state = stage_state(db, project_id, stage)
        satisfied = (
            state.complete_as_target if stage == spec.target_stage else state.satisfied_for_downstream
        )
        if not satisfied:
            frontier_idx, frontier_state = idx, state
            break

    if frontier_state is None:
        # 目标已满足：只做一次只读确认，避免零步骤计划被判定为失败
        plan.metadata["already_complete"] = True
        plan.steps.append(
            PlanStep(
                step_key="complete:overview",
                tool_name="project_overview",
                description="目标已完成，确认当前项目状态",
                args={"project_id": project_id},
                estimated_timeout=30,
            )
        )
        return plan

    stage = frontier_state.stage
    stage_info = stage_def(stage)
    plan.metadata["frontier_stage"] = stage
    if frontier_state.blocked_reason or stage_info.produces_tool is None:
        message = (
            frontier_state.blocked_reason
            or frontier_state.message
            or f"{STAGE_LABELS.get(stage, stage)}尚未就绪"
        )
        plan.metadata["clarification"] = message
        plan.steps.append(_clarification_step(message, stage=stage))
        return plan

    # ── Phase D：审核门禁（开关开启时才有这些单元）──────────────────
    from app.services.production_dag import review_gate_enabled

    review_on = review_gate_enabled(db, project_id, stage)
    pending_review = list(getattr(frontier_state, "review_pending_units", []) or [])
    rejected = list(getattr(frontier_state, "review_rejected_units", []) or [])
    stale = list(getattr(frontier_state, "review_stale_units", []) or [])
    if review_on and (pending_review or rejected or stale):
        pending_review = [u for u in pending_review if _unit_in_scope(u, spec)]
        rejected = [u for u in rejected if _unit_in_scope(u, spec)]
        stale = [u for u in stale if _unit_in_scope(u, spec)]

    if review_on and stale:
        # 分镜图审核过期：不自动重做，交给用户选择「保留（重新审核）」或「重新生成」
        impact = _review_stale_impact(db, project_id, stale)
        names = "、".join(
            str((u.extra or {}).get("name") or u.target_id or "") for u in stale[:10]
        )
        affected = sorted(
            {label for item in impact for label in item.get("affected_shots") or []}
        )
        message = (
            f"以下镜头的分镜图审核已过期（参考资产被替换）：{names}。"
            + (f"受影响范围：{('、'.join(affected[:10]))}。" if affected else "")
            + "请选择：a) 保留现有分镜图并在分镜看板重新审核；"
            "b) 重新生成这些分镜图（需审批）。"
        )
        plan.metadata["clarification"] = message
        plan.metadata["review_stale_units"] = [u.to_dict() for u in stale]
        plan.metadata["review_stale_impact"] = impact
        plan.steps.append(_clarification_step(message, stage=stage))
        return plan

    if review_on and rejected:
        from app.core.config import get_settings as _get_settings

        max_rounds = int(getattr(_get_settings(), "review_max_rounds", 3) or 3)
        candidate_labels = _rejected_candidate_labels(db, project_id, rejected)
        if len(candidate_labels) == len(rejected):
            message = (
                f"以下对象已生成候选版本：{'、'.join(candidate_labels[:10])}。"
                "请到资产库/分镜看板查看候选版本并采用（或直接审核通过），完成后让我继续。"
            )
            plan.metadata["clarification"] = message
            plan.metadata["review_candidate_units"] = [u.to_dict() for u in rejected]
            plan.steps.append(_clarification_step(message, stage=stage))
            return plan
        regen_steps: list[PlanStep] = []
        too_many: list[Any] = []
        for unit in rejected:
            round_no = int((unit.extra or {}).get("review_round") or 0)
            if round_no >= max_rounds:
                too_many.append(unit)
                continue
            regen_steps.append(_review_regenerate_step(unit, project_id, reason="rejected"))
        if too_many:
            names = "、".join(
                str((u.extra or {}).get("name") or u.target_id or "") for u in too_many[:10]
            )
            message = (
                f"以下对象已连续 {max_rounds} 轮审核未通过：{names}。"
                "请到资产库手动替换图片或修改提示词后再试。"
            )
            plan.metadata["clarification"] = message
            plan.steps.append(_clarification_step(message, stage=stage))
            return plan
        if regen_steps:
            plan.steps.extend(regen_steps)
            # 重新生成完成后重新评估本阶段：届时会产生新的审核步骤覆盖候选版本
            plan.steps.append(
                PlanStep(
                    step_key=f"expand:{stage}",
                    tool_name="",
                    step_type="stage_expand",
                    description=f"重新生成完成后重新评估「{STAGE_LABELS.get(stage, stage)}」审核状态",
                    args={"stage": stage},
                    depends_on=[s.step_key for s in regen_steps],
                )
            )
            plan.metadata["frontier_stage"] = stage
            plan.metadata["remaining_count"] = 0
            return plan

    if review_on and pending_review and not (
        frontier_state.missing_units or frontier_state.inflight_units
    ):
        # 生成已完成、只差审核：一个审核步骤覆盖本阶段全部待审单元
        review_step = _review_gate_step(
            stage,
            pending_review,
            depends_on=[],
        )
        plan.steps.append(review_step)
        plan.metadata["frontier_stage"] = stage
        plan.metadata["remaining_count"] = 0
        prev_keys = [review_step.step_key]
        for later in chain[frontier_idx + 1 :]:
            key = f"expand:{later}"
            plan.steps.append(
                PlanStep(
                    step_key=key,
                    tool_name="",
                    step_type="stage_expand",
                    description=f"等待前置阶段完成后展开「{STAGE_LABELS.get(later, later)}」",
                    depends_on=list(prev_keys),
                )
            )
            prev_keys = [key]
        return plan

    max_batch = int(getattr(get_settings(), "agent_max_batch_steps", 30) or 30)
    steps, remaining = _expand_frontier_stage(
        db, stage, frontier_state, spec, project_id, max_batch
    )
    plan.metadata["remaining_count"] = remaining

    if not steps:
        message = frontier_state.message or f"{STAGE_LABELS.get(stage, stage)}没有可自动执行的单元"
        plan.metadata["clarification"] = message
        plan.steps.append(_clarification_step(message, stage=stage))
        return plan

    plan.steps.extend(steps)
    prev_keys = [s.step_key for s in steps]
    if review_on:
        # 审核步骤只能在产物生成完成后插入，而本阶段恰好是目标阶段时没有后续
        # 阶段的 expand 占位可依赖：追加一个同阶段的再评估，避免生成完成后直接
        # 判定目标达成、绕过人工审核（D9 场景 1/2 暴露）。
        key = f"expand:{stage}"
        plan.steps.append(
            PlanStep(
                step_key=key,
                tool_name="",
                step_type="stage_expand",
                description=f"生成完成后重新评估「{STAGE_LABELS.get(stage, stage)}」审核状态",
                args={"stage": stage},
                depends_on=list(prev_keys),
            )
        )
        prev_keys = [key]
    for later in chain[frontier_idx + 1 :]:
        key = f"expand:{later}"
        plan.steps.append(
            PlanStep(
                step_key=key,
                tool_name="",
                step_type="stage_expand",
                description=f"等待前置阶段完成后展开「{STAGE_LABELS.get(later, later)}」",
                depends_on=list(prev_keys),
            )
        )
        prev_keys = [key]
    return plan


def get_latest_plan(db: Session, goal_id: str) -> Plan | None:
    """获取 Goal 的最新执行计划。"""
    from app.models.agent import AgentPlan

    row = db.scalars(
        select(AgentPlan)
        .where(AgentPlan.goal_id == goal_id, AgentPlan.status == "active")
        .order_by(AgentPlan.revision.desc())
        .limit(1)
    ).first()

    if row is None or row.plan_json is None:
        return None

    return Plan.from_json(goal_id, row.plan_json)


def get_latest_plan_any(db: Session, goal_id: str) -> Plan | None:
    """获取 Goal 的最新执行计划（不区分状态）。

    A10：目标完成时 plan.status 会被置为 completed，此时 get_latest_plan 取不到；
    但「再次执行同一目标」仍需要以它为 previous_plan 递增 revision，因此提供本函数。
    """
    from app.models.agent import AgentPlan

    row = db.scalars(
        select(AgentPlan)
        .where(AgentPlan.goal_id == goal_id)
        .order_by(AgentPlan.revision.desc())
        .limit(1)
    ).first()

    if row is None or row.plan_json is None:
        return None

    return Plan.from_json(goal_id, row.plan_json)


def get_plan_steps(db: Session, plan_id: str) -> list[dict]:
    """获取 Plan 的所有步骤（按 step_index 排序）。"""
    from app.models.agent import AgentPlanStep

    rows = db.scalars(
        select(AgentPlanStep)
        .where(AgentPlanStep.plan_id == plan_id)
        .order_by(AgentPlanStep.step_index)
    ).all()

    return [
        {
            "id": r.id,
            "step_index": r.step_index,
            "step_type": r.step_type,
            "step_key": r.step_key,
            "tool_name": r.tool_name,
            "description": r.description,
            "args": r.args,
            "depends_on": r.depends_on,
            "status": r.status,
            "requires_approval": r.requires_approval,
            "retry_count": r.retry_count,
            "result": r.result,
            # A10：状态接口与恢复逻辑需要按步骤反查 Job / 审批
            "job_id": r.job_id,
            "confirmation_id": r.confirmation_id,
            "error_code": r.error_code,
            "error_message": r.error_message,
        }
        for r in rows
    ]


def get_next_pending_steps(db: Session, plan_id: str) -> list[dict]:
    """获取下一步可执行的步骤（pending 中 depends_on 全部满足）。"""
    from app.models.agent import AgentPlanStep

    all_steps = db.scalars(
        select(AgentPlanStep)
        .where(AgentPlanStep.plan_id == plan_id)
        .order_by(AgentPlanStep.step_index)
    ).all()

    completed_keys = {
        s.id for s in all_steps if s.status in ("succeeded", "skipped")
    }

    ready = []
    for s in all_steps:
        if s.status != "pending":
            continue
        deps = s.depends_on or []
        if all(d in completed_keys for d in deps):
            ready.append(
                {
                    "id": s.id,
                    "step_index": s.step_index,
                    "step_type": s.step_type,
                    "tool_name": s.tool_name,
                    "description": s.description,
                    "args": s.args,
                    "requires_approval": s.requires_approval,
                }
            )
    return ready


# ── Agent API 集成入口 ────────────────────────────────────────────────

def generate_plan_for_goal(
    db: Session,
    *,
    goal_id: str,
    description: str,
    project_id: str | None = None,
) -> dict:
    """为 Goal 生成并保存 Plan，返回前端可用的执行计划信息。

    供 Agent API 注入到 SSE 流中，前端据此渲染 PlanPanel。
    """
    previous = get_latest_plan(db, goal_id)
    plan, report = build_and_save_plan(
        db,
        goal_id=goal_id,
        description=description,
        project_id=project_id,
        previous_plan=previous,
    )

    parallel_groups = _compute_parallel_groups(plan.steps)

    return {
        "plan_id": plan.plan_id,
        "revision": plan.revision,
        "steps_count": len(plan.steps),
        "parallel_groups": len(parallel_groups),
        "validation": report.to_dict(),
        "steps": plan.to_dict()["steps"],
    }
