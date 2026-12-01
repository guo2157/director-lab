/**
 * Agent 工作台模拟数据（Phase E · E10）
 *
 * 12 种场景的 GoalStatusResponse 与相关载荷，用于单测和开发预览。
 * 字段必须与真实后端接口 (get_goal_status_by_id) 一致。
 * 不打包进生产代码（仅单测 / dev 预览引用）。
 */
import type {
  AgentGoal,
  AgentPlanStep,
  GoalStatusResponse,
  StageProgressEntry,
  WaitingSummary,
} from '@/api/agentGoal'

// ── 公用辅助 ──
function baseGoal(overrides: Partial<AgentGoal> = {}): AgentGoal {
  return {
    goal_id: 'goal-fixture-01',
    session_id: 'sess-fixture-01',
    project_id: 'prj_fixture',
    description: 'Fixture 测试目标',
    goal_type: 'user_request',
    constraints: { goal_spec: { target_stage: 'keyframes', scope: {} } },
    success_criteria: [],
    status: 'active',
    fingerprint: null,
    created_at: '2026-12-01T00:00:00',
    updated_at: '2026-12-01T01:00:00',
    agent_task_id: null,
    task_id: null,
    lifecycle_state: 'running',
    last_tick_at: null,
    loop_status: 'running',
    ...overrides,
  }
}

function baseSteps(overrides: Partial<AgentPlanStep>[] = []): AgentPlanStep[] {
  if (overrides.length > 0) {
    return overrides.map((s, i) => ({
      id: `step-${i}`,
      step_index: i,
      step_key: `step_${i}`,
      tool_name: 'test_tool',
      status: 'succeeded',
      requires_approval: null,
      job_id: null,
      confirmation_id: null,
      error_code: null,
      error_message: '',
      ...s,
    }))
  }
  return [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_assets', status: 'succeeded', requires_approval: null, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'step_1', tool_name: 'generate_keyframes', status: 'running', requires_approval: null, job_id: 'job-1', confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-2', step_index: 2, step_key: 'step_2', tool_name: 'review_gate', status: 'pending', requires_approval: true, job_id: null, confirmation_id: null, error_code: null, error_message: '', step_type: 'review_gate' as const },
  ]
}

function baseWaiting(overrides: Partial<WaitingSummary> = {}): WaitingSummary {
  return { approvals: [], jobs: [], user: [], reviews: [], ...overrides }
}

function baseStageProgress(overrides: StageProgressEntry[] = []): StageProgressEntry[] {
  if (overrides.length > 0) return overrides
  return [
    { stage: 'script', label: '剧本', total: 3, done: 3, generating: 0, failed: 0, reviewed: 3, complete_as_target: true, satisfied_for_downstream: true },
    { stage: 'assets', label: '资产', total: 30, done: 20, generating: 3, failed: 2, reviewed: 15, complete_as_target: false, satisfied_for_downstream: false },
    { stage: 'keyframes', label: '分镜图', total: 26, done: 8, generating: 5, failed: 1, reviewed: 5, complete_as_target: false, satisfied_for_downstream: false },
  ]
}

// ── 12 种场景 ──

/** 1. 等待审批 */
export const scenarioWaitingApproval: GoalStatusResponse = {
  has_active_goal: true,
  goal_id: 'goal-approval',
  goal: baseGoal({
    goal_id: 'goal-approval',
    description: '批量生成角色定妆图',
    lifecycle_state: 'waiting_approval',
    loop_status: 'waiting_approval',
  }),
  latest_plan: { plan_id: 'plan-1', revision: 1, status: 'active', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_assets', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'step_1', tool_name: 'review_gate', status: 'waiting_approval', requires_approval: true, job_id: null, confirmation_id: 'confirm-001', error_code: null, error_message: '', step_type: 'review_gate' },
  ],
  loop_status: 'waiting_approval',
  stage_progress: baseStageProgress(),
  waiting: baseWaiting({ approvals: [{ step_id: 'step-1', confirmation_id: 'confirm-001', tool_name: 'review_gate', title: '请确认资产生成结果' }] }),
  execution_logs: [],
}

/** 2. 生成中 */
export const scenarioGenerating: GoalStatusResponse = {
  has_active_goal: true,
  goal_id: 'goal-generating',
  goal: baseGoal({
    goal_id: 'goal-generating',
    description: '为第2集生成分镜图',
    lifecycle_state: 'waiting_job',
    loop_status: 'waiting_job',
  }),
  latest_plan: { plan_id: 'plan-2', revision: 1, status: 'active', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_keyframes', status: 'waiting_job', requires_approval: false, job_id: 'job-100', confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'step_1', tool_name: 'generate_keyframes', status: 'pending', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
  ],
  loop_status: 'waiting_job',
  stage_progress: baseStageProgress(),
  waiting: baseWaiting({ jobs: [{ step_id: 'step-0', job_id: 'job-100' }] }),
  execution_logs: [],
}

/** 3. 等待审核 */
export const scenarioWaitingReview: GoalStatusResponse = {
  has_active_goal: true,
  goal_id: 'goal-review',
  goal: baseGoal({
    goal_id: 'goal-review',
    description: '审核分镜图后进入合成',
    lifecycle_state: 'waiting_approval',
    loop_status: 'waiting_approval',
  }),
  latest_plan: { plan_id: 'plan-3', revision: 1, status: 'active', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_assets', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'keyframes', tool_name: 'review_gate', status: 'waiting_approval', requires_approval: true, job_id: null, confirmation_id: null, error_code: null, error_message: '', step_type: 'review_gate' },
  ],
  loop_status: 'waiting_approval',
  stage_progress: [
    { stage: 'assets', label: '资产', total: 30, done: 30, generating: 0, failed: 0, reviewed: 30, complete_as_target: true, satisfied_for_downstream: true },
    { stage: 'keyframes', label: '分镜图', total: 26, done: 26, generating: 0, failed: 0, reviewed: 0, complete_as_target: true, satisfied_for_downstream: false },
  ],
  waiting: baseWaiting({ reviews: [{ step_id: 'step-1', stage: 'keyframes' }] }),
  execution_logs: [],
}

/** 4. 预算超限 */
export const scenarioBudgetExceeded: GoalStatusResponse = {
  has_active_goal: true,
  goal_id: 'goal-budget',
  goal: baseGoal({
    goal_id: 'goal-budget',
    description: '批量生成全部集数分镜',
    lifecycle_state: 'waiting_user',
    loop_status: 'waiting_user',
  }),
  latest_plan: { plan_id: 'plan-4', revision: 1, status: 'active', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_keyframes', status: 'waiting_user', requires_approval: false, job_id: null, confirmation_id: null, error_code: 'budget_exceeded', error_message: '生成任务数已达上限（100/100）' },
  ],
  loop_status: 'waiting_user',
  budget: {
    goal_id: 'goal-budget',
    limits: { max_jobs: 100, max_llm_calls: 500, max_wall_seconds: 3600, max_steps: 200 },
    usage: { jobs_created: 100, llm_calls: 480, steps_executed: 90, tokens: 320000, started_at: '2026-12-01T00:00:00', last_violation: null },
    elapsed_seconds: 1200,
    released_steps: 0,
  },
  stage_progress: baseStageProgress(),
  waiting: baseWaiting({ user: [{ step_id: 'step-0', error_code: 'budget_exceeded', message: '生成任务数已达上限（100/100），请提高上限或等待已完成任务释放', options: ['increase_budget', 'cancel'] }] }),
  execution_logs: [],
}

/** 5. 分镜图审核过期 */
export const scenarioKeyframeReviewStale: GoalStatusResponse = {
  has_active_goal: true,
  goal_id: 'goal-stale',
  goal: baseGoal({
    goal_id: 'goal-stale',
    description: '生成并审核第3集分镜图',
    lifecycle_state: 'waiting_approval',
    loop_status: 'waiting_approval',
  }),
  latest_plan: { plan_id: 'plan-5', revision: 1, status: 'active', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_keyframes', status: 'succeeded', requires_approval: false, job_id: 'job-200', confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'keyframes', tool_name: 'review_gate', status: 'waiting_approval', requires_approval: true, job_id: null, confirmation_id: null, error_code: 'review_stale', error_message: '审核已超过72小时，建议重新生成或保留现有结果', step_type: 'review_gate' },
  ],
  loop_status: 'waiting_approval',
  stage_progress: [
    { stage: 'keyframes', label: '分镜图', total: 26, done: 26, generating: 0, failed: 0, reviewed: 0, complete_as_target: true, satisfied_for_downstream: false },
  ],
  waiting: baseWaiting({
    approvals: [{ step_id: 'step-1', confirmation_id: 'confirm-stale', tool_name: 'review_gate', title: '分镜图审核过期，请选择保留或重新生成' }],
    reviews: [{ step_id: 'step-1', stage: 'keyframes' }],
  }),
  execution_logs: [],
}

/** 6. 部分完成 */
export const scenarioPartiallyCompleted: GoalStatusResponse = {
  has_active_goal: true,
  goal_id: 'goal-partial',
  goal: baseGoal({
    goal_id: 'goal-partial',
    description: '为角色库补充 5 个新角色',
    lifecycle_state: 'partially_completed',
    loop_status: 'partially_completed',
  }),
  latest_plan: { plan_id: 'plan-6', revision: 1, status: 'active', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_assets', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'step_1', tool_name: 'generate_assets', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-2', step_index: 2, step_key: 'step_2', tool_name: 'generate_assets', status: 'failed', requires_approval: false, job_id: null, confirmation_id: null, error_code: 'tool_internal_error', error_message: '角色4 生成失败：参考图清晰度不足' },
    { id: 'step-3', step_index: 3, step_key: 'step_3', tool_name: 'generate_assets', status: 'failed', requires_approval: false, job_id: null, confirmation_id: null, error_code: 'tool_internal_error', error_message: '角色5 生成失败：描述信息缺失' },
    { id: 'step-4', step_index: 4, step_key: 'step_4', tool_name: 'stage_expand', status: 'pending', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '', step_type: 'stage_expand' },
  ],
  loop_status: 'partially_completed',
  stage_progress: [
    { stage: 'assets', label: '资产', total: 30, done: 27, generating: 0, failed: 3, reviewed: 27, complete_as_target: false, satisfied_for_downstream: false },
  ],
  waiting: baseWaiting(),
  execution_logs: [],
}

/** 7. 失败 */
export const scenarioFailed: GoalStatusResponse = {
  has_active_goal: false,
  goal_id: 'goal-failed',
  goal: baseGoal({
    goal_id: 'goal-failed',
    description: '批量出图第4集',
    lifecycle_state: 'failed',
    loop_status: 'failed',
    status: 'active',
  }),
  latest_plan: { plan_id: 'plan-7', revision: 1, status: 'failed', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_keyframes', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'step_1', tool_name: 'generate_keyframes', status: 'failed', requires_approval: false, job_id: null, confirmation_id: null, error_code: 'agent_task_crashed', error_message: 'ComfyUI 工作流节点崩溃' },
    { id: 'step-2', step_index: 2, step_key: 'step_2', tool_name: 'generate_keyframes', status: 'failed', requires_approval: false, job_id: null, confirmation_id: null, error_code: 'tool_internal_error', error_message: '' },
  ],
  loop_status: 'failed',
  stage_progress: baseStageProgress(),
  waiting: baseWaiting(),
  execution_logs: [
    { id: 'log-1', goal_id: 'goal-failed', plan_id: 'plan-7', step_id: 'step-1', tool_name: 'generate_keyframes', status: 'failed', error_code: 'agent_task_crashed', error_message: 'ComfyUI 工作流节点崩溃', duration_ms: 12000, created_at: '2026-12-01T00:30:00' },
  ],
}

/** 8. 已完成 */
export const scenarioCompleted: GoalStatusResponse = {
  has_active_goal: false,
  goal_id: 'goal-done',
  goal: baseGoal({
    goal_id: 'goal-done',
    description: '第1集全流程制作',
    lifecycle_state: 'completed',
    loop_status: 'completed',
    status: 'active',
  }),
  latest_plan: { plan_id: 'plan-8', revision: 1, status: 'completed', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_assets', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'step_1', tool_name: 'generate_keyframes', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-2', step_index: 2, step_key: 'step_2', tool_name: 'review_gate', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
  ],
  loop_status: 'completed',
  completion: { is_complete: true, progress: 'completed', loop_status: 'completed', blockers: [], pending_stage: null, plan_id: 'plan-8', revision: 1 },
  stage_progress: [
    { stage: 'script', label: '剧本', total: 3, done: 3, generating: 0, failed: 0, reviewed: 3, complete_as_target: true, satisfied_for_downstream: true },
    { stage: 'assets', label: '资产', total: 30, done: 30, generating: 0, failed: 0, reviewed: 30, complete_as_target: true, satisfied_for_downstream: true },
    { stage: 'keyframes', label: '分镜图', total: 26, done: 26, generating: 0, failed: 0, reviewed: 26, complete_as_target: true, satisfied_for_downstream: true },
  ],
  waiting: baseWaiting(),
  execution_logs: [],
}

/** 9. 已被替代 */
export const scenarioSuperseded: GoalStatusResponse = {
  has_active_goal: false,
  goal_id: 'goal-old',
  goal: baseGoal({
    goal_id: 'goal-old',
    description: '调整目标后旧计划',
    lifecycle_state: 'completed',
    loop_status: 'completed',
    status: 'superseded',
  }),
  latest_plan: { plan_id: 'plan-9', revision: 1, status: 'superseded', parent_plan_id: null },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_assets', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
  ],
  loop_status: 'completed',
  stage_progress: baseStageProgress(),
  waiting: baseWaiting(),
  execution_logs: [],
}

/** 10. 200 步大计划 */
export const scenarioLargePlan: GoalStatusResponse = {
  has_active_goal: true,
  goal_id: 'goal-large',
  goal: baseGoal({
    goal_id: 'goal-large',
    description: '全5集合成导出',
    lifecycle_state: 'running',
    loop_status: 'running',
  }),
  latest_plan: { plan_id: 'plan-10', revision: 1, status: 'active', parent_plan_id: null },
  steps: Array.from({ length: 200 }, (_, i) => {
    const status: AgentPlanStep['status'] =
      i < 80 ? 'succeeded' : i < 85 ? 'running' : 'pending'
    const step_type = i >= 190 ? ('stage_expand' as const) : undefined
    return {
      id: `step-${i}`,
      step_index: i,
      step_key: `step_${i}`,
      tool_name: i >= 150 ? 'compose_clip' : i >= 100 ? 'generate_audio' : 'generate_keyframes',
      status,
      requires_approval: i === 85,
      job_id: i < 85 ? `job-${i}` : null,
      confirmation_id: i === 85 ? 'confirm-large' : null,
      error_code: null,
      error_message: '',
      step_type,
    }
  }),
  loop_status: 'running',
  stage_progress: baseStageProgress(),
  waiting: baseWaiting(),
  execution_logs: [],
}

/** 11. 带 3 个历史版本 */
export const scenarioThreeHistory: GoalStatusResponse = {
  has_active_goal: true,
  goal_id: 'goal-history',
  goal: baseGoal({
    goal_id: 'goal-history',
    description: '反复调整后的最终目标',
    lifecycle_state: 'running',
    loop_status: 'running',
  }),
  latest_plan: { plan_id: 'plan-13', revision: 4, status: 'active', parent_plan_id: 'plan-12' },
  steps: [
    { id: 'step-0', step_index: 0, step_key: 'step_0', tool_name: 'generate_keyframes', status: 'succeeded', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-1', step_index: 1, step_key: 'step_1', tool_name: 'generate_keyframes', status: 'running', requires_approval: false, job_id: 'job-300', confirmation_id: null, error_code: null, error_message: '' },
    { id: 'step-2', step_index: 2, step_key: 'step_2', tool_name: 'stage_expand', status: 'pending', requires_approval: false, job_id: null, confirmation_id: null, error_code: null, error_message: '', step_type: 'stage_expand' as const },
  ],
  loop_status: 'running',
  stage_progress: baseStageProgress(),
  waiting: baseWaiting({ jobs: [{ step_id: 'step-1', job_id: 'job-300' }] }),
  execution_logs: [],
}

/** 12. 空目标（无进行中目标） */
export const scenarioNullGoal: GoalStatusResponse = {
  has_active_goal: false,
  goal: null,
  loop_status: 'unknown',
}

/** 所有场景的映射表 */
export const ALL_SCENARIOS: Record<string, GoalStatusResponse> = {
  waiting_approval: scenarioWaitingApproval,
  generating: scenarioGenerating,
  waiting_review: scenarioWaitingReview,
  budget_exceeded: scenarioBudgetExceeded,
  keyframe_review_stale: scenarioKeyframeReviewStale,
  partially_completed: scenarioPartiallyCompleted,
  failed: scenarioFailed,
  completed: scenarioCompleted,
  superseded: scenarioSuperseded,
  large_plan: scenarioLargePlan,
  three_history: scenarioThreeHistory,
  null_goal: scenarioNullGoal,
}

/** 场景名称列表 */
export const SCENARIO_NAMES = Object.keys(ALL_SCENARIOS) as (keyof typeof ALL_SCENARIOS)[]
