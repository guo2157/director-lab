import type { AgentPlanStep, LifecycleState, StepStatus, StepType } from '@/api/agentGoal'

/**
 * Agent 工作台展示映射（Agent Runtime Phase E · E0）
 *
 * 三条硬性约束（Phase E 通用上下文）：
 * 1. 只复用 global.css 已有的 .status-tag 修饰类（is-pending / is-running / is-succeeded /
 *    is-failed / is-generating / is-locked / is-stale），不新增色值、不新增类名；
 * 2. 状态不能只靠颜色表达：label 始终带中文文字，tagClass 只做辅助通道；
 * 3. 文案如实：只有 lifecycle_state=completed 才出现「已完成」，waiting_job 只写「生成中」。
 *
 * 本文件为纯函数集合（无 Vue 依赖、无副作用），可在 node 环境下直接单测。
 */

/** global.css 中已定义的 .status-tag 修饰类 */
export type StatusTagClass =
  | 'is-pending'
  | 'is-running'
  | 'is-succeeded'
  | 'is-failed'
  | 'is-generating'
  | 'is-locked'
  | 'is-stale'

export interface LifecycleView {
  /** 中文文案（如实描述，不夸大） */
  label: string
  /** 状态标签修饰类 */
  tagClass: StatusTagClass
  /** 是否使用 status-tag-pulse 动效（仅进行中的状态） */
  pulse: boolean
  /** 是否为终态（不再自动推进） */
  isTerminal: boolean
  /** 是否在等待外部输入（审批 / 用户处理 / Job） */
  isWaiting: boolean
}

/**
 * 生命周期映射表。
 * 取值来源：backend/app/models/agent.py::AgentGoal.lifecycle_state 注释（TickResult 推导）。
 */
const LIFECYCLE_VIEWS: Record<LifecycleState, LifecycleView> = {
  planning: { label: '规划中', tagClass: 'is-running', pulse: true, isTerminal: false, isWaiting: false },
  running: { label: '进行中', tagClass: 'is-running', pulse: true, isTerminal: false, isWaiting: false },
  waiting_job: { label: '生成中', tagClass: 'is-generating', pulse: true, isTerminal: false, isWaiting: true },
  waiting_approval: { label: '等待你审批', tagClass: 'is-pending', pulse: false, isTerminal: false, isWaiting: true },
  waiting_user: { label: '需要你处理', tagClass: 'is-pending', pulse: false, isTerminal: false, isWaiting: true },
  paused: { label: '已暂停', tagClass: 'is-locked', pulse: false, isTerminal: false, isWaiting: false },
  partially_completed: { label: '部分完成', tagClass: 'is-pending', pulse: false, isTerminal: false, isWaiting: false },
  completed: { label: '已完成', tagClass: 'is-succeeded', pulse: false, isTerminal: true, isWaiting: false },
  failed: { label: '失败', tagClass: 'is-failed', pulse: false, isTerminal: true, isWaiting: false },
  cancelled: { label: '已取消', tagClass: 'is-stale', pulse: false, isTerminal: true, isWaiting: false },
}

/** 未知生命周期：如实展示原值，不猜测为某个已知状态 */
export function lifecycleView(state: LifecycleState | string | null | undefined): LifecycleView {
  if (state && state in LIFECYCLE_VIEWS) {
    return LIFECYCLE_VIEWS[state as LifecycleState]
  }
  return {
    label: state ? `未知状态（${state}）` : '状态未知',
    tagClass: 'is-stale',
    pulse: false,
    isTerminal: false,
    isWaiting: false,
  }
}

export interface StepView {
  label: string
  tagClass: StatusTagClass
  /** 图标名（@vicons/ionicons5 组件名的 kebab 形式，由组件映射） */
  icon: string
  /** 该步骤当前是否需要用户/前端的操作入口 */
  actionable: boolean
}

/** 步骤状态映射表（来源：AgentPlanStep.status 注释） */
const STEP_STATUS_VIEWS: Record<StepStatus, StepView> = {
  pending: { label: '待执行', tagClass: 'is-stale', icon: 'time-outline', actionable: false },
  ready: { label: '准备就绪', tagClass: 'is-pending', icon: 'time-outline', actionable: false },
  running: { label: '执行中', tagClass: 'is-running', icon: 'sync-outline', actionable: false },
  waiting_job: { label: '生成中', tagClass: 'is-generating', icon: 'hourglass-outline', actionable: false },
  waiting_approval: { label: '等待你审批', tagClass: 'is-pending', icon: 'hand-left-outline', actionable: true },
  waiting_user: { label: '需要你处理', tagClass: 'is-pending', icon: 'alert-circle-outline', actionable: true },
  succeeded: { label: '已完成', tagClass: 'is-succeeded', icon: 'checkmark-circle-outline', actionable: false },
  failed: { label: '失败', tagClass: 'is-failed', icon: 'close-circle-outline', actionable: true },
  skipped: { label: '已跳过', tagClass: 'is-stale', icon: 'remove-circle-outline', actionable: false },
  cancelled: { label: '已取消', tagClass: 'is-stale', icon: 'remove-circle-outline', actionable: false },
}

/**
 * 步骤类型映射表：只用于 pending / ready 这类「尚未有真实状态」的步骤，
 * 说明它将以什么方式执行；一旦已有 running / succeeded 等真实状态，以状态为准。
 * 来源：AgentPlanStep.step_type（取值见 plan/final-plan.md）。
 * 注意：目标状态接口当前不返回 step_type，因此这里全部按可选处理。
 */
const STEP_TYPE_VIEWS: Record<StepType, StepView> = {
  stage_expand: { label: '待展开', tagClass: 'is-stale', icon: 'git-branch-outline', actionable: false },
  track_job: { label: '跟踪已有任务', tagClass: 'is-stale', icon: 'layers-outline', actionable: false },
  review_gate: { label: '等待审核', tagClass: 'is-pending', icon: 'shield-checkmark-outline', actionable: true },
  clarification: { label: '需要你确认', tagClass: 'is-pending', icon: 'help-circle-outline', actionable: true },
  tool_call: { label: '待执行', tagClass: 'is-stale', icon: 'time-outline', actionable: false },
}

/**
 * 步骤展示映射。
 *
 * 优先级：真实状态（非 pending / ready）> 步骤类型 > 兜底。
 * 这样 pending 的 stage_expand 步骤显示「待展开」，而已经 running 的同名步骤显示「执行中」。
 */
export function stepView(
  step: Pick<AgentPlanStep, 'status'> & { step_type?: StepType | string | null },
): StepView {
  const status = step.status as StepStatus
  const type = step.step_type as StepType | null | undefined
  const byStatus = status in STEP_STATUS_VIEWS ? STEP_STATUS_VIEWS[status] : null
  const byType = type && type in STEP_TYPE_VIEWS ? STEP_TYPE_VIEWS[type as StepType] : null

  if (status === 'pending' || status === 'ready') {
    if (byType) return byType
  }
  if (byStatus) return byStatus
  return {
    label: step.status ? `未知步骤状态（${step.status}）` : '状态未知',
    tagClass: 'is-stale',
    icon: 'help-circle-outline',
    actionable: false,
  }
}

/** 错误后的建议操作类型 */
export type ErrorAction =
  | 'retry'
  | 'go_script'
  | 'raise_budget'
  | 'review'
  | 'keep_or_regenerate'
  | 'none'

export interface ErrorView {
  /** 人话说明 */
  message: string
  /** 建议操作类型 */
  action: ErrorAction
  /** 建议操作的按钮文案（action=none 时为空字符串） */
  actionLabel: string
  /** 原始错误码（可能带 job_failed:xxx 这类复合前缀） */
  code: string
}

/**
 * 错误码 → 人话 + 建议操作。
 *
 * 数据来源（逐条可回溯，勿凭印象新增）：
 * 1. backend/app/services/replanner.py::ERROR_CODE_ACTIONS
 *    → tool_internal_error / job_failed / job_cancelled / tool_invalid_args / tool_not_found /
 *      precondition_failed / approval_required / approval_rejected / policy_denied /
 *      budget_exceeded / verification_failed
 * 2. backend/app/services/replanner.py::RETRYABLE_ERRORS
 *    → TimeoutError / ConnectionError / OperationalError / ConnectionResetError /
 *      BrokenPipeError / ResourceBusy / TemporaryUnavailable
 * 3. backend/app/services/replanner.py::WAITABLE_ERRORS
 *    → JobStillRunning / AwaitingApproval / WaitingUserInput / JobQueued
 * 4. backend 代码中 error_code= 字面量（grep 'error_code="' backend/app，排除 __pycache__）
 *    → agent_runtime_failed / approval_submit_failed / empty_results / llm_error /
 *      llm_invalid_output / lock_timeout / no_valid_results / pipeline_gate_blocked /
 *      search_failed / artifact_verification_failed
 * 5. 审核门禁阻断原因（frontend/src/api/reviews.ts::REVIEW_REASON_HINTS + 后端 blockers）
 *    → asset_pending_review / asset_review_rejected / keyframe_pending_review /
 *      keyframe_review_rejected / keyframe_review_stale / shot_keyframe_pending_review /
 *      shot_keyframe_review_stale / review_gate_blocked / job_failed:review_gate_blocked
 * 6. LLM 路由可重试码（backend/app/services/intent_router.py::_RETRYABLE_CODES）
 *    → llm_unreachable / llm_timeout
 */
const ERROR_VIEWS: Record<string, { message: string; action: ErrorAction }> = {
  // 1. 可重试的工具/系统错误
  tool_internal_error: { message: '工具执行时发生内部错误，可以重试', action: 'retry' },
  lock_timeout: { message: '目标正被其他流程推进，稍后重试即可', action: 'retry' },
  agent_runtime_failed: { message: 'Agent 执行异常终止，可以重试', action: 'retry' },
  approval_submit_failed: { message: '审批提交失败，可以重试', action: 'retry' },
  verification_failed: { message: '结果校验未通过，可以重试', action: 'retry' },
  artifact_verification_failed: { message: '产物校验未通过，可以重试', action: 'retry' },
  search_failed: { message: '检索失败，可以重试', action: 'retry' },
  llm_error: { message: '模型调用失败，可以重试', action: 'retry' },
  llm_invalid_output: { message: '模型输出无法解析，可以重试', action: 'retry' },
  llm_unreachable: { message: '模型服务不可达，可以重试', action: 'retry' },
  llm_timeout: { message: '模型调用超时，可以重试', action: 'retry' },

  // 2. 瞬态错误（RETRYABLE_ERRORS）
  TimeoutError: { message: '操作超时，可以重试', action: 'retry' },
  ConnectionError: { message: '连接中断，可以重试', action: 'retry' },
  OperationalError: { message: '数据库或依赖暂时不可用，可以重试', action: 'retry' },
  ConnectionResetError: { message: '连接被重置，可以重试', action: 'retry' },
  BrokenPipeError: { message: '连接被中断，可以重试', action: 'retry' },
  ResourceBusy: { message: '资源正忙，稍后可以重试', action: 'retry' },
  TemporaryUnavailable: { message: '依赖服务暂时不可用，可以重试', action: 'retry' },

  // 3. 等待类（不是错误，需要等外部事件）
  JobStillRunning: { message: '生成任务仍在运行，请等待完成', action: 'none' },
  AwaitingApproval: { message: '等待你审批后继续', action: 'none' },
  WaitingUserInput: { message: '等待你补充信息后继续', action: 'none' },
  JobQueued: { message: '生成任务已排队，请等待开始', action: 'none' },
  approval_required: { message: '该步骤需要你审批后才能执行', action: 'none' },

  // 4. 需要用户决策（不可自动重试）
  tool_invalid_args: { message: '工具参数不正确，重试也会同样失败，需要调整目标', action: 'none' },
  tool_not_found: { message: '找不到该步骤需要的工具，当前目标无法自动完成', action: 'none' },
  policy_denied: { message: '该操作被策略拦截，无法继续', action: 'none' },
  job_cancelled: { message: '生成任务已被取消', action: 'keep_or_regenerate' },
  job_failed: { message: '生成任务失败，可以保留现有结果或重新生成', action: 'keep_or_regenerate' },
  approval_rejected: { message: '该操作已被驳回，需要你决定下一步', action: 'keep_or_regenerate' },
  empty_results: { message: '没有返回可用结果，可以重新生成', action: 'keep_or_regenerate' },
  no_valid_results: { message: '结果均不可用，可以重新生成', action: 'keep_or_regenerate' },
  budget_exceeded: { message: '已达到该目标的预算上限，提高上限后可继续', action: 'raise_budget' },
  precondition_failed: { message: '前置条件缺失（如剧本、解析或资产未就绪），请先补齐后重试', action: 'go_script' },

  // 5. 审核门禁
  review_gate_blocked: { message: '生成被审核门禁拦截，请先完成审核', action: 'review' },
  'job_failed:review_gate_blocked': { message: '生成被审核门禁拦截，请先完成审核', action: 'review' },
  pipeline_gate_blocked: { message: '流水线门禁未通过，请先完成审核或补齐前置产物', action: 'review' },
  asset_pending_review: { message: '存在待审核的资产，请先在资产库完成审核', action: 'review' },
  asset_review_rejected: { message: '资产审核未通过，请重新生成或替换后再次审核', action: 'review' },
  keyframe_pending_review: { message: '存在待审核的分镜图，请先在分镜看板完成审核', action: 'review' },
  keyframe_review_rejected: { message: '分镜图审核未通过，请重新生成或重新审核', action: 'review' },
  keyframe_review_stale: { message: '参考资产已更新，请重新审核该分镜图', action: 'review' },
  shot_keyframe_pending_review: { message: '该镜头分镜图待审核，请先在分镜看板完成审核', action: 'review' },
  shot_keyframe_review_stale: { message: '参考资产已更新，请重新审核该镜头分镜图', action: 'review' },
}

/** 错误建议操作的按钮文案 */
const ACTION_LABELS: Record<ErrorAction, string> = {
  retry: '重试',
  go_script: '去补剧本',
  raise_budget: '提高预算',
  review: '去审核',
  keep_or_regenerate: '重新生成',
  none: '',
}

/**
 * 错误码展示映射。
 *
 * - 复合错误码（如 job_failed:oom）先按完整串查表，再按冒号前缀查表，最后整体兜底；
 * - 未知错误码不吞掉：显示「执行失败（错误码 xxx）」，避免现场证据丢失。
 */
export function errorView(errorCode?: string | null, result?: Record<string, unknown> | null): ErrorView {
  const code = (errorCode ?? '').trim()
  if (!code) {
    const fallbackMessage =
      typeof result?.message === 'string' && result.message.trim()
        ? result.message.trim()
        : '执行未成功，后端未返回错误码'
    return { message: fallbackMessage, action: 'none', actionLabel: '', code: '' }
  }
  const exact = ERROR_VIEWS[code]
  const mapped = exact ?? ERROR_VIEWS[code.split(':', 1)[0]]
  if (mapped) {
    return {
      message: mapped.message,
      action: mapped.action,
      actionLabel: ACTION_LABELS[mapped.action],
      code,
    }
  }
  return {
    message: `执行失败（错误码 ${code}）`,
    action: 'none',
    actionLabel: '',
    code,
  }
}

/** 供单测与文档核对：已登记的错误码集合 */
export const KNOWN_ERROR_CODES: string[] = Object.keys(ERROR_VIEWS)

/* ------------------------------------------------------------------ */
/* 控制按钮可见性（E2 验收：按 lifecycle 决定显示哪些按钮，纯函数可单测） */
/* ------------------------------------------------------------------ */

/** 目标卡片控制按钮可见性 */
export interface GoalActions {
  /** 显示「暂停」 */
  canPause: boolean
  /** 显示「继续」 */
  canResume: boolean
  /** 显示「取消」 */
  canCancel: boolean
  /** 显示「调整目标」 */
  canAdjustSpec: boolean
}

/** 终态生命周期：不显示任何控制按钮 */
const TERMINAL_LIFECYCLES: ReadonlySet<string> = new Set([
  'completed',
  'failed',
  'cancelled',
])

/**
 * 按 lifecycle_state 与 goal.status 决定控制按钮可见性。
 * - 终态（completed / failed / cancelled）与 status=superseded：全部隐藏
 * - paused：显示「继续」而非「暂停」
 * - 其他进行中状态：显示「暂停」
 */
export function goalActions(
  lifecycle: LifecycleState | string | null | undefined,
  goalStatus?: string | null,
): GoalActions {
  const state = lifecycle ?? ''
  if (TERMINAL_LIFECYCLES.has(state) || goalStatus === 'superseded') {
    return { canPause: false, canResume: false, canCancel: false, canAdjustSpec: false }
  }
  if (state === 'paused') {
    return { canPause: false, canResume: true, canCancel: true, canAdjustSpec: true }
  }
  return { canPause: true, canResume: false, canCancel: true, canAdjustSpec: true }
}
