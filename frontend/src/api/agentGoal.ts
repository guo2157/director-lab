import { del, get, patch, post } from './client'

/**
 * Agent 目标（Goal）状态接口封装（Agent Runtime Phase E · E0）
 *
 * 字段名一律以后端实际返回为准，对应后端入口：
 * - GET  /api/agent/{session_id}/goal        -> app/api/v1/agent_goals.py::get_current_goal
 * - GET  /api/agent/{session_id}/goals       -> app/api/v1/agent_goals.py::list_session_goals
 * - GET  /api/agent/goals/{goal_id}          -> app/api/v1/agent_goals.py::get_goal_by_goal_id
 * - POST /api/agent/goals/{goal_id}/pause    -> app/api/v1/agent_goals.py::pause_goal_endpoint
 * - POST /api/agent/goals/{goal_id}/resume   -> app/api/v1/agent_goals.py::resume_goal_endpoint
 * - POST /api/agent/goals/{goal_id}/cancel   -> app/api/v1/agent_goals.py::cancel_goal_endpoint
 * - POST /api/agent/goals/{goal_id}/budget   -> app/api/v1/agent_goals.py::adjust_goal_budget_endpoint
 *
 * 载荷拼装位置（类型字段的唯一依据）：
 * - goal / latest_plan / steps / execution_logs -> app/services/agent_runtime.py::get_goal_status_by_id
 * - budget                                     -> app/services/goal_budget.py::budget_payload
 * - completion                                 -> app/services/goal_manager.py::check_goal_completion
 *
 * 硬性约束：页面展示的目标/计划/步骤状态只来自这些接口，事件只作为需要刷新的信号。
 */

/** 目标生命周期状态（后端 goal.lifecycle_state，由 TickResult 推导） */
export type LifecycleState =
  | 'planning'
  | 'running'
  | 'waiting_job'
  | 'waiting_approval'
  | 'waiting_user'
  | 'paused'
  | 'partially_completed'
  | 'completed'
  | 'failed'
  | 'cancelled'

/** 步骤类型（step_type，仅计划步骤明细接口返回） */
export type StepType = 'tool_call' | 'track_job' | 'stage_expand' | 'clarification' | 'review_gate'

/** 步骤状态（step.status） */
export type StepStatus =
  | 'pending'
  | 'ready'
  | 'running'
  | 'waiting_job'
  | 'waiting_approval'
  | 'waiting_user'
  | 'succeeded'
  | 'failed'
  | 'skipped'
  | 'cancelled'

/** 目标规格（constraints.goal_spec，Phase C 的 GoalSpec 模型） */
export interface GoalSpec {
  target_stage?: string | null
  scope?: string | null
  stop_before?: string | null
  budget?: GoalBudgetSpec | null
  [key: string]: unknown
}

/** 目标规格中的预算声明 */
export interface GoalBudgetSpec {
  max_jobs?: number | null
  max_llm_calls?: number | null
  max_runtime_seconds?: number | null
  [key: string]: unknown
}

/** 目标约束（agent_goal.constraints 的 JSON） */
export interface GoalConstraints {
  goal_spec?: GoalSpec | null
  budget_usage?: Record<string, unknown> | null
  budget_limits?: Record<string, number> | null
  /** 同一会话的历次描述（后端最多保留 10 条） */
  history?: string[]
  [key: string]: unknown
}

/** 目标（后端 Goal.to_dict + loop_status） */
export interface AgentGoal {
  goal_id: string
  session_id: string
  project_id: string | null
  description: string
  goal_type: string
  constraints: GoalConstraints | null
  success_criteria: unknown[] | null
  /** active / paused / completed / failed / cancelled / superseded */
  status: string
  fingerprint: string | null
  created_at: string | null
  updated_at: string | null
  agent_task_id: string | null
  /** 一个 Goal 对应一个统一 Task，其下所有 Job 挂在它的 TaskStage 上 */
  task_id: string | null
  lifecycle_state: LifecycleState | null
  last_tick_at: string | null
  /** 与顶层 loop_status 同值，便于卡片直接读取 */
  loop_status: string
}

/** 最新计划摘要（latest_plan） */
export interface AgentPlan {
  plan_id: string
  revision: number
  /** active / superseded / completed / failed */
  status: string
  parent_plan_id: string | null
}

/**
 * 计划步骤（目标状态接口 steps 数组的元素）
 *
 * 注意：目标状态接口目前只返回下面这些字段，不含 step_type / result / retry_count。
 * step_type 只出现在计划明细接口，因此这里把扩展字段标为可选，
 * 由 agentStatus.stepView 做双路径兼容；缺口由 Phase E · E1 补齐接口。
 */
export interface AgentPlanStep {
  id: string
  step_index: number
  step_key: string | null
  tool_name: string
  status: StepStatus | string
  requires_approval: boolean | null
  job_id: string | null
  confirmation_id: string | null
  error_code: string | null
  error_message: string
  /** 以下字段来自计划明细接口（E1），目标状态接口暂不返回 */
  step_type?: StepType | null
  description?: string | null
  args?: Record<string, unknown> | null
  depends_on?: string[] | null
  retry_count?: number | null
  result?: Record<string, unknown> | null
}

/** 目标预算（budget_payload） */
export interface GoalBudget {
  goal_id: string | null
  limits: {
    max_jobs: number
    max_llm_calls: number
    max_wall_seconds: number
    max_steps: number
  }
  usage: {
    jobs_created: number
    llm_calls: number
    steps_executed: number
    tokens: number
    started_at: string | null
    last_violation: unknown
  }
  elapsed_seconds: number
  released_steps: number
}

/** 目标完成度（check_goal_completion） */
export interface GoalCompletion {
  is_complete: boolean
  progress: string
  loop_status: string
  blockers: string[]
  pending_stage: string | null
  plan_id: string | null
  revision: number | null
}

/** 执行日志（get_execution_logs） */
export interface AgentExecutionLog {
  id: string
  goal_id: string | null
  plan_id: string | null
  step_id: string | null
  tool_name: string | null
  status: string | null
  error_code: string | null
  error_message: string
  duration_ms: number | null
  created_at: string | null
}

/* ------------------------------------------------------------------ */
/* E1 新增字段：stage_progress 与 waiting                             */
/* ------------------------------------------------------------------ */

/** 阶段进度条目（_stage_progress_for_goal，数据来自 production_dag.stage_state） */
export interface StageProgressEntry {
  stage: string
  label: string
  total: number
  done: number
  generating: number
  failed: number
  reviewed: number
  complete_as_target: boolean
  satisfied_for_downstream: boolean
}

/** 审批等待项 */
export interface WaitingApproval {
  step_id: string
  confirmation_id: string
  tool_name: string
  title: string
}

/** Job 等待项 */
export interface WaitingJob {
  step_id: string
  job_id: string
}

/** 用户等待项（waiting_user 步骤，含可用操作选项） */
export interface WaitingUser {
  step_id: string
  error_code: string
  message: string
  options: string[]
}

/** 审核等待项（review_gate 步骤） */
export interface WaitingReview {
  step_id: string
  stage: string
}

/** 等待项汇总（_waiting_from_steps 聚合四类阻塞） */
export interface WaitingSummary {
  approvals: WaitingApproval[]
  jobs: WaitingJob[]
  user: WaitingUser[]
  reviews: WaitingReview[]
}

/** 目标状态完整载荷（get_goal_status_by_id） */
export interface GoalStatusResponse {
  has_active_goal: boolean
  goal_id?: string
  /** 没有目标时为 null */
  goal: AgentGoal | null
  completion?: GoalCompletion
  latest_plan?: AgentPlan | null
  steps?: AgentPlanStep[]
  loop_status: string
  budget?: GoalBudget | null
  /** 阶段进度（到 target_stage 为止），无 project_id 或 spec 时可能为 null */
  stage_progress?: StageProgressEntry[] | null
  /** 等待项汇总：approvals / jobs / user / reviews */
  waiting?: WaitingSummary
  execution_logs?: AgentExecutionLog[]
}

/** 历史目标列表项（list_session_goals 的 items 元素） */
export interface GoalHistoryItem {
  goal_id: string
  description: string
  goal_type: string
  status: string
  lifecycle_state: LifecycleState | null
  project_id: string | null
  fingerprint: string | null
  created_at: string | null
  updated_at: string | null
  /** E6：该目标的计划版本数（后端聚合返回） */
  plan_count?: number
}

/** 历史目标分页结果 */
export interface GoalHistoryResponse {
  items: GoalHistoryItem[]
  total: number
  page: number
  page_size: number
}

/** 目标预算调整请求（只允许提高，或降低到不低于当前用量） */
export interface GoalBudgetUpdate {
  max_jobs?: number
  max_llm_calls?: number
  max_wall_seconds?: number
  max_steps?: number
}

/* ------------------------------------------------------------------ */
/* 查询                                                               */
/* ------------------------------------------------------------------ */

/** 当前 active 目标状态；没有目标时返回 { goal: null } */
export function getActiveGoal(sessionId: string) {
  return get<GoalStatusResponse>(`/agent/${sessionId}/goal`)
}

/** 会话的历史目标列表（按 updated_at 倒序分页） */
export function listGoals(sessionId: string, page = 1, pageSize = 20) {
  return get<GoalHistoryResponse>(`/agent/${sessionId}/goals`, { page, page_size: pageSize })
}

/** 按 goal_id 查询完整状态（与 getActiveGoal 同一份载荷） */
export function getGoal(goalId: string) {
  return get<GoalStatusResponse>(`/agent/goals/${goalId}`)
}

/* ------------------------------------------------------------------ */
/* 控制                                                               */
/* ------------------------------------------------------------------ */

/** 暂停目标：不再推进新步骤，已在跑的 Job 不取消 */
export function pauseGoal(goalId: string) {
  return post<GoalStatusResponse>(`/agent/goals/${goalId}/pause`)
}

/** 恢复目标并立即推进一次 */
export function resumeGoal(goalId: string) {
  return post<GoalStatusResponse>(`/agent/goals/${goalId}/resume`)
}

/** 取消目标：在途 Job 与 pending 审批一并取消，执行记录保留 */
export function cancelGoal(goalId: string, reason?: string) {
  return post<GoalStatusResponse>(`/agent/goals/${goalId}/cancel`, reason ? { reason } : undefined)
}

/** 调整目标预算；提高上限后后端会自动解除预算等待态并推进一次 */
export function updateGoalBudget(goalId: string, body: GoalBudgetUpdate) {
  return post<GoalStatusResponse>(`/agent/goals/${goalId}/budget`, body)
}

/* ------------------------------------------------------------------ */
/* E1 新增接口（签名先就位，待后端 E1 合并后联调）                      */
/* ------------------------------------------------------------------ */

/** 计划版本摘要（所有 revision） */
export interface GoalPlanSummary {
  plan_id: string
  revision: number
  status: string
  parent_plan_id: string | null
  /** 该版本的触发原因（初始计划 / 重新规划 / 具体原因），来自后端 _plan_reason */
  reason?: string | null
  created_at?: string | null
  /** 步骤数：后端 list_goal_plans 返回的键名是 steps_count（不是 step_count） */
  steps_count?: number
}

/** 计划版本明细（只读完整步骤列表） */
export interface GoalPlanDetail {
  plan_id: string
  revision: number
  status: string
  parent_plan_id?: string | null
  reason?: string | null
  created_at?: string | null
  steps: AgentPlanStep[]
}

/** 目标规格调整请求（服务端用 GoalSpec 模型校验，指纹变化时 supersede 旧目标） */
export interface GoalSpecPatch {
  target_stage?: string
  scope?: string
  stop_before?: string | null
}

/** 计划历史：所有 revision 的摘要 */
export function listGoalPlans(goalId: string) {
  return get<{ items: GoalPlanSummary[] }>(`/agent/goals/${goalId}/plans`)
}

/** 指定 revision 的完整步骤列表（只读） */
export function getGoalPlan(goalId: string, planId: string) {
  return get<GoalPlanDetail>(`/agent/goals/${goalId}/plans/${planId}`)
}

/** 单步重试：只允许 failed / waiting_user 且错误码不属于确定性错误 */
export function retryGoalStep(goalId: string, stepId: string) {
  return post<GoalStatusResponse>(`/agent/goals/${goalId}/steps/${stepId}/retry`)
}

/** 调整目标规格（不提供直接编辑计划步骤的接口） */
export function updateGoalSpec(goalId: string, body: GoalSpecPatch) {
  return post<GoalStatusResponse>(`/agent/goals/${goalId}/spec`, body)
}
/* ------------------------------------------------------------------ */
/* 项目横幅（Phase E · E7）                                            */
/* ------------------------------------------------------------------ */

/** 项目横幅目标摘要（GET /api/agent/projects/{project_id}/goal） */
export interface ProjectGoalSummary {
  goal_id: string
  session_id: string
  description: string
  lifecycle_state: LifecycleState | null
  waiting_count: number
  headline: string
}

export interface ProjectGoalResponse {
  goal: ProjectGoalSummary | null
}

/** 按项目查询当前非终态目标摘要；没有目标时返回 { goal: null } */
export function getProjectGoal(projectId: string) {
  return get<ProjectGoalResponse>(`/agent/projects/${projectId}/goal`)
}

/* ------------------------------------------------------------------ */
/* 运行统计看板（Phase F · F3）                                        */
/* ------------------------------------------------------------------ */

/** 指标分组：目标 */
export interface MetricsGoals {
  total: number
  active: number
  by_lifecycle: Record<string, number>
  created_last_24h: number
}

/** 指标分组：计划 */
export interface MetricsPlans {
  total: number
  avg_revisions_per_goal: number | null
}

/** 指标分组：步骤 */
export interface MetricsSteps {
  total: number
  succeeded: number
  failed: number
  success_rate_pct: number | null
  avg_steps_per_goal: number | null
}

/** 指标分组：执行 */
export interface MetricsExecution {
  total: number
  avg_duration_ms: number | null
  llm_calls_total: number
  llm_prompt_tokens_sum: number
  llm_completion_tokens_sum: number
  executed_last_24h: number
}

/** 指标分组：等待 */
export interface MetricsWaiting {
  waiting_steps: number
  approval_steps: number
}

/** GET /api/agent/metrics 返回的完整指标载荷 */
export interface AgentMetricsResponse {
  computed_at: string
  goals: MetricsGoals
  plans: MetricsPlans
  steps: MetricsSteps
  execution: MetricsExecution
  waiting: MetricsWaiting
}

/** 获取 Agent Runtime 16 项运行指标 */
export function getAgentMetrics() {
  return get<AgentMetricsResponse>('/agent/metrics')
}

/* ------------------------------------------------------------------ */
/* 记忆管理（Phase F · F4）                                            */
/* ------------------------------------------------------------------ */

/** 记忆类型 */
export type MemoryType = 'project' | 'preference' | 'experience'

/** 记忆状态（active/superseded 为既有口径；deleted 软删除、candidate 候选为 F4 新增） */
export type MemoryStatus = 'active' | 'superseded' | 'deleted' | 'candidate'

/** 单条记忆（后端 _memory_out） */
export interface AgentMemoryItem {
  id: string
  memory_type: MemoryType
  project_id: string | null
  content: string
  source: 'user' | 'agent'
  source_ref: Record<string, unknown> | null
  status: MemoryStatus
  superseded_by: string | null
  scope_entity: string | null
  expires_at: string | null
  last_used_at: string | null
  use_count: number
  created_at: string | null
  updated_at: string | null
}

/** GET /api/agent/memories 返回 */
export interface AgentMemoryListResponse {
  items: AgentMemoryItem[]
  total: number
}

/** PATCH /api/agent/memories/{id} 返回 */
export interface AgentMemoryPatchResponse {
  memory: AgentMemoryItem
  /** true = 内容修改走了 supersede（旧记忆保留，新记忆生效） */
  replaced: boolean
}

/** 查询记忆列表（不带 project_id 时只返回全局记忆，与检索隔离规则一致） */
export function listAgentMemories(params: {
  project_id?: string
  type?: MemoryType
  status?: MemoryStatus
  limit?: number
}) {
  return get<AgentMemoryListResponse>('/agent/memories', params)
}

/** 修改记忆：改内容 = supersede；修改/清除过期时间 */
export function patchAgentMemory(id: string, payload: {
  content?: string
  expires_at?: string | null
  clear_expires_at?: boolean
}) {
  return patch<AgentMemoryPatchResponse>(`/agent/memories/${id}`, payload)
}

/** 软删除记忆（不再注入，记录保留） */
export function deleteAgentMemory(id: string) {
  return del<{ memory: AgentMemoryItem; deleted: boolean }>(`/agent/memories/${id}`)
}

/** 确认候选记忆（candidate → active） */
export function confirmAgentMemory(id: string) {
  return post<{ memory: AgentMemoryItem; status: MemoryStatus }>(`/agent/memories/${id}/confirm`)
}
