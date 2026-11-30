/**
 * Agent Goal Pinia Store（Agent Runtime Phase E · E0）
 *
 * 职责：
 * - 按 goal_id 缓存多份 GoalStatusResponse（单会话可能有多轮目标）
 * - 管理当前会话的活跃目标映射（session_id → goal_id）
 * - 封装控制操作（暂停/恢复/取消/预算/规格调整/单步重试）
 * - 事件驱动的节流刷新：workspace_event 只作为「需要刷新」的信号
 *
 * 硬性约束：
 * - 展示的目标/计划/步骤状态只来自后端查询接口，事件不携带状态。
 * - 终态目标收到事件永远不刷新。
 * - 未加载的 goal_id 不盲目查询。
 */

import { defineStore } from 'pinia'
import { reactive, ref } from 'vue'
import * as api from '@/api/agentGoal'
import type { GoalStatusResponse, LifecycleState } from '@/api/agentGoal'
import type { WorkspaceEvent } from '@/api/workspace'

/** 事件驱动的节流窗口（毫秒），同一目标在窗口内的重复事件只触发一次刷新 */
export const REFRESH_THROTTLE_MS = 300

/** 终态生命周期（lifecycle_state）。partially_completed 非终态——仍可能随后续事件恢复推进。 */
const TERMINAL_LIFECYCLES: ReadonlySet<LifecycleState> = new Set([
  'completed',
  'failed',
  'cancelled',
])

/** 终态目标 status */
const TERMINAL_STATUSES: ReadonlySet<string> = new Set(['superseded'])

/**
 * 判断目标是否已终态：不再响应事件刷新。
 * null 返回 false（未加载的目标不算终态，但也不会被事件推动刷新——
 * 未加载的 goal_id 需配合会话映射决定是否查 active）。
 */
export function isTerminalStatus(status: GoalStatusResponse | null): boolean {
  if (!status) return false
  const lifecycle = status.goal?.lifecycle_state
  const goalStatus = status.goal?.status
  if (lifecycle && TERMINAL_LIFECYCLES.has(lifecycle)) return true
  if (goalStatus && TERMINAL_STATUSES.has(goalStatus)) return true
  return false
}

export const useAgentGoalStore = defineStore('agentGoal', () => {
  /* ------------------------------------------------------------------ */
  /* 状态                                                               */
  /* ------------------------------------------------------------------ */

  /** goal_id → GoalStatusResponse */
  const goals = reactive<Record<string, GoalStatusResponse>>({})

  /** session_id → goal_id（当前活跃目标映射，refreshActive 时更新） */
  const sessionGoal = reactive<Record<string, string | null>>({})

  /** 加载中标志 */
  const loading = ref(false)

  /** 操作错误（key → 错误文案） */
  const errors = reactive<Record<string, string>>({})

  /* ------------------------------------------------------------------ */
  /* 节流状态（非响应式即可）                                          */
  /* ------------------------------------------------------------------ */

  const _throttleTimers: Record<string, ReturnType<typeof setTimeout>> = {}

  function _scheduleRefresh(goalId: string) {
    if (_throttleTimers[goalId]) return
    _throttleTimers[goalId] = setTimeout(() => {
      delete _throttleTimers[goalId]
      refreshGoal(goalId)
    }, REFRESH_THROTTLE_MS)
  }

  /* ------------------------------------------------------------------ */
  /* 查询                                                               */
  /* ------------------------------------------------------------------ */

  /** 按 goal_id 加载并缓存完整状态 */
  async function refreshGoal(goalId: string): Promise<void> {
    try {
      goals[goalId] = await api.getGoal(goalId)
    } catch {
      // 查询失败不覆盖已有缓存
    }
  }

  /** 按会话加载活跃目标 */
  async function refreshActive(sessionId: string): Promise<void> {
    loading.value = true
    try {
      const status = await api.getActiveGoal(sessionId)
      if (status.goal_id) {
        goals[status.goal_id] = status
        sessionGoal[sessionId] = status.goal_id
      } else {
        sessionGoal[sessionId] = null
      }
    } catch {
      // 加载失败不覆盖
    } finally {
      loading.value = false
    }
  }

  /** 加载历史目标列表（按 session_id 分页） */
  async function refreshHistory(sessionId: string, page = 1, pageSize = 20) {
    loading.value = true
    try {
      return await api.listGoals(sessionId, page, pageSize)
    } finally {
      loading.value = false
    }
  }

  /** 加载计划版本摘要 */
  async function refreshPlanSummaries(goalId: string) {
    return await api.listGoalPlans(goalId)
  }

  /** 加载计划版本明细 */
  async function refreshPlanDetail(goalId: string, planId: string) {
    return await api.getGoalPlan(goalId, planId)
  }

  /**
   * 刷新所有已加载的非终态目标，并补齐无载荷会话。
   * 适用于 SSE 断线重连后补回窗口内的状态变化。
   */
  async function refreshAllLoaded(): Promise<void> {
    // 已加载的非终态目标
    for (const goalId of Object.keys(goals)) {
      if (!isTerminalStatus(goals[goalId])) {
        refreshGoal(goalId)
      }
    }
    // 已加载但无当前目标的会话（可能刚生成了新目标）
    for (const sid of Object.keys(sessionGoal)) {
      if (sessionGoal[sid] === null) {
        refreshActive(sid)
      }
    }
  }

  /* ------------------------------------------------------------------ */
  /* 控制                                                               */
  /* ------------------------------------------------------------------ */

  /** 暂停目标，成功后直接用返回载荷更新缓存 */
  async function pause(goalId: string): Promise<GoalStatusResponse | null> {
    return _controlOp(goalId, () => api.pauseGoal(goalId))
  }

  /** 恢复目标 */
  async function resume(goalId: string): Promise<GoalStatusResponse | null> {
    return _controlOp(goalId, () => api.resumeGoal(goalId))
  }

  /** 取消目标 */
  async function cancel(goalId: string, reason?: string): Promise<GoalStatusResponse | null> {
    return _controlOp(goalId, () => api.cancelGoal(goalId, reason))
  }

  /** 调整预算 */
  async function updateBudget(goalId: string, body: api.GoalBudgetUpdate): Promise<GoalStatusResponse | null> {
    return _controlOp(goalId, () => api.updateGoalBudget(goalId, body))
  }

  /** 调整目标规格 */
  async function updateSpec(goalId: string, body: api.GoalSpecPatch): Promise<GoalStatusResponse | null> {
    return _controlOp(goalId, () => api.updateGoalSpec(goalId, body))
  }

  /** 单步重试 */
  async function retryStep(goalId: string, stepId: string): Promise<GoalStatusResponse | null> {
    return _controlOp(goalId, () => api.retryGoalStep(goalId, stepId))
  }

  async function _controlOp(
    goalId: string,
    fn: () => Promise<GoalStatusResponse>,
  ): Promise<GoalStatusResponse | null> {
    loading.value = true
    const errorKey = `goal:${goalId}`
    delete errors[errorKey]
    try {
      const status = await fn()
      goals[goalId] = status
      return status
    } catch (e) {
      errors[errorKey] = e instanceof Error ? e.message : '操作失败'
      return null
    } finally {
      loading.value = false
    }
  }

  /* ------------------------------------------------------------------ */
  /* 事件处理                                                           */
  /* ------------------------------------------------------------------ */

  /**
   * 处理工作台事件，将 agent.* / review.* 映射为目标刷新信号。
   * 同一目标的连续事件在 REFRESH_THROTTLE_MS 内只触发一次刷新。
   */
  function handleWorkspaceEvent(event: WorkspaceEvent): void {
    const payload = event as Record<string, unknown>
    const goalId = typeof payload.goal_id === 'string' ? payload.goal_id : undefined
    const sessionId = typeof payload.session_id === 'string' ? payload.session_id : undefined
    const projectId = typeof payload.project_id === 'string' ? payload.project_id : undefined
    const eventType = event.event_type

    // agent.* 事件：按 goal_id 或 session 刷新
    if (eventType.startsWith('agent.')) {
      // 已加载的目标：终态不刷新，否则节流刷新
      if (goalId && goals[goalId] !== undefined) {
        if (!isTerminalStatus(goals[goalId])) {
          _scheduleRefresh(goalId)
        }
        return
      }
      // 未缓存的目标但有会话映射：goal_id 在事件中存在但未加载时，
      // 若 session 已加载（包括无目标的情况），按会话刷新 active——新目标可能刚被创建。
      if (goalId && sessionId && sessionGoal[sessionId] !== undefined) {
        _debouncedRefreshActive(sessionId)
        return
      }
      // 仅 session_id 且该会话已加载（无 goal_id 的事件）
      if (!goalId && sessionId && sessionGoal[sessionId] !== undefined) {
        _debouncedRefreshActive(sessionId)
        return
      }
      // 其他情况不盲目查
      return
    }

    // review.* 事件：只刷新同项目且等待审核的目标
    if (eventType.startsWith('review.') && projectId) {
      for (const [gid, status] of Object.entries(goals)) {
        if (isTerminalStatus(status)) continue
        if (status.goal?.project_id !== projectId) continue
        if (status.goal?.lifecycle_state !== 'waiting_approval') continue
        _scheduleRefresh(gid)
      }
    }
  }

  /* 按会话查活跃目标的节流（简单去重，不考虑间隔合并——直接发请求即可） */
  function _debouncedRefreshActive(sessionId: string) {
    refreshActive(sessionId)
  }

  /* ------------------------------------------------------------------ */
  /* 访问器                                                             */
  /* ------------------------------------------------------------------ */

  /** 按 goal_id 获取缓存状态 */
  function goalStatusForId(goalId: string): GoalStatusResponse | undefined {
    return goals[goalId]
  }

  /** 获取指定 key 的错误文案 */
  function errorOf(key: string): string | undefined {
    return errors[key]
  }

  /**
   * 该审批是否由 Runtime 步骤绑定（Phase E · E4）。
   * 判断依据：其 confirmation_id 出现在任一已加载目标的 waiting.approvals 中。
   * 这类审批批准后由 Runtime 自动执行，界面不得再提供「执行」按钮。
   */
  function isRuntimeApproval(confirmationId: string): boolean {
    if (!confirmationId) return false
    for (const status of Object.values(goals)) {
      const approvals = status.waiting?.approvals ?? []
      if (approvals.some((a) => a.confirmation_id === confirmationId)) return true
    }
    return false
  }

  /** 清空所有状态 */
  function reset() {
    for (const k of Object.keys(goals)) delete goals[k]
    for (const k of Object.keys(sessionGoal)) delete sessionGoal[k]
    for (const k of Object.keys(errors)) delete errors[k]
    for (const k of Object.keys(_throttleTimers)) {
      clearTimeout(_throttleTimers[k])
      delete _throttleTimers[k]
    }
    loading.value = false
  }

  return {
    // 状态
    goals,
    sessionGoal,
    loading,
    errors,
    // 查询
    refreshGoal,
    refreshActive,
    refreshHistory,
    refreshPlanSummaries,
    refreshPlanDetail,
    refreshAllLoaded,
    // 控制
    pause,
    resume,
    cancel,
    updateBudget,
    updateSpec,
    retryStep,
    // 事件
    handleWorkspaceEvent,
    // 访问器
    goalStatusForId,
    errorOf,
    isRuntimeApproval,
    // 工具
    reset,
  }
})
