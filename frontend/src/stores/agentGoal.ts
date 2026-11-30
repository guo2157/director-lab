import { defineStore } from 'pinia'
import { computed, reactive, ref, watch } from 'vue'
import {
  cancelGoal as apiCancelGoal,
  getActiveGoal,
  getGoal,
  listGoals,
  pauseGoal as apiPauseGoal,
  resumeGoal as apiResumeGoal,
  updateGoalBudget as apiUpdateGoalBudget,
} from '@/api/agentGoal'
import type {
  GoalBudgetUpdate,
  GoalHistoryResponse,
  GoalStatusResponse,
} from '@/api/agentGoal'
import type { WorkspaceEvent } from '@/api/workspace'
import { onWorkspaceEvent, useWorkspaceEvents } from '@/composables/useWorkspaceEvents'

/**
 * Agent 目标全局状态（Agent Runtime Phase E · E0）
 *
 * 职责边界：
 * - 只持有 Goal 状态（全部来自后端接口），不持有会话/消息/审批（仍由 stores/agent.ts 负责）
 * - 目标相关状态只放在这里：DirectorConsoleView 与 DirectorAgentPanel 共用同一份
 * - 不执行路由跳转，不修改任务进度（任务进度仍由 useTaskEvents 单例管理）
 *
 * 硬性约束：
 * 1. 页面上的目标/计划/步骤状态只来自后端接口；事件只是「需要刷新」的信号，
 *    绝不用事件 payload 拼装或推算状态；
 * 2. 只刷新当前已加载过的会话或目标，不主动拉取无关数据；
 * 3. 终态目标不再因事件重复请求。
 */

/** 终态生命周期：不再自动推进，事件到达时不需要刷新 */
const TERMINAL_STATES = new Set(['completed', 'failed', 'cancelled'])

/** 同一目标两次刷新之间的最小间隔（合并突发事件） */
export const REFRESH_THROTTLE_MS = 300

/** 从任意异常中取可展示的错误文案 */
function messageOf(err: unknown): string {
  if (err instanceof Error && err.message) return err.message
  if (typeof err === 'string' && err) return err
  return '请求失败，请稍后重试'
}

/** 目标是否已进入终态（终态不再刷新） */
export function isTerminalStatus(status: GoalStatusResponse | null | undefined): boolean {
  const goal = status?.goal
  if (!goal) return false
  // superseded：被新目标替代，同样不再推进
  if (goal.status === 'superseded') return true
  // 非 active 说明状态机已结束（paused 仍是 active，不算终态）
  if (goal.status !== 'active') return true
  return TERMINAL_STATES.has(goal.lifecycle_state ?? '')
}

/** 事件桥只安装一次：回调里动态取当前 store 实例，避免持有过期实例 */
let bridgeInstalled = false

function installAgentGoalEventBridge(): void {
  if (bridgeInstalled) return
  bridgeInstalled = true
  onWorkspaceEvent((ev) => {
    try {
      useAgentGoalStore().handleWorkspaceEvent(ev)
    } catch {
      // 没有 active pinia 时（如极早期启动）静默忽略，不阻断其他监听者
    }
  })
}

export const useAgentGoalStore = defineStore('agentGoal', () => {
  // ── 状态 ──
  /** 会话 → 当前目标状态（null 表示该会话没有目标） */
  const bySession = ref<Record<string, GoalStatusResponse | null>>({})
  /** goal_id → 目标状态（同一份载荷，供按 id 读取与 review 事件匹配） */
  const byId = ref<Record<string, GoalStatusResponse>>({})
  /** 会话 → 历史目标分页结果 */
  const historyBySession = ref<Record<string, GoalHistoryResponse>>({})
  /** 请求中的键（session:<id> / goal:<id> / history:<id>） */
  const loadingByKey = reactive<Record<string, boolean>>({})
  /** 错误文案（同上键口径） */
  const errorByKey = reactive<Record<string, string | null>>({})
  /** 每次完成刷新自增，供调试与测试观察 */
  const refreshTick = ref(0)

  // ── 节流刷新 ──
  const pendingKeys = new Set<string>()
  let flushTimer: ReturnType<typeof setTimeout> | null = null

  function setLoading(key: string, value: boolean): void {
    loadingByKey[key] = value
  }

  function setError(key: string, message: string | null): void {
    errorByKey[key] = message
  }

  /** 把一份完整载荷写回两个索引（byId 为权威，bySession 指向同一对象） */
  function remember(status: GoalStatusResponse | null | undefined): void {
    if (!status?.goal) return
    const goal = status.goal
    byId.value = { ...byId.value, [goal.goal_id]: status }
    if (goal.session_id) {
      bySession.value = { ...bySession.value, [goal.session_id]: status }
    }
  }

  // ── 查询动作 ──
  /** 刷新会话当前目标（没有目标时 bySession 置 null） */
  async function refreshActive(sessionId: string): Promise<GoalStatusResponse | null> {
    const key = `session:${sessionId}`
    setLoading(key, true)
    setError(key, null)
    try {
      const res = await getActiveGoal(sessionId)
      const hasGoal = Boolean(res?.goal)
      bySession.value = { ...bySession.value, [sessionId]: hasGoal ? res : null }
      if (hasGoal && res.goal) {
        byId.value = { ...byId.value, [res.goal.goal_id]: res }
      }
      return res
    } catch (err) {
      setError(key, messageOf(err))
      return null
    } finally {
      setLoading(key, false)
      refreshTick.value += 1
    }
  }

  /** 按 goal_id 刷新（同时更新其所属会话的索引） */
  async function refreshGoal(goalId: string): Promise<GoalStatusResponse | null> {
    const key = `goal:${goalId}`
    setLoading(key, true)
    setError(key, null)
    try {
      const res = await getGoal(goalId)
      remember(res)
      return res
    } catch (err) {
      setError(key, messageOf(err))
      return null
    } finally {
      setLoading(key, false)
      refreshTick.value += 1
    }
  }

  /** 加载该会话的历史目标（分页） */
  async function loadHistory(
    sessionId: string,
    page = 1,
    pageSize = 20,
  ): Promise<GoalHistoryResponse | null> {
    const key = `history:${sessionId}`
    setLoading(key, true)
    setError(key, null)
    try {
      const res = await listGoals(sessionId, page, pageSize)
      historyBySession.value = { ...historyBySession.value, [sessionId]: res }
      return res
    } catch (err) {
      setError(key, messageOf(err))
      return null
    } finally {
      setLoading(key, false)
    }
  }

  // ── 控制动作 ──
  /**
   * 控制类动作统一走这里：后端 pause/resume/cancel/budget 返回的就是
   * get_goal_status_by_id 的完整载荷，因此直接写回索引即可，无需再发一次查询。
   */
  async function applyControl(
    goalId: string,
    runner: () => Promise<GoalStatusResponse>,
  ): Promise<GoalStatusResponse | null> {
    const key = `goal:${goalId}`
    setLoading(key, true)
    setError(key, null)
    try {
      const res = await runner()
      if (res?.goal) {
        remember(res)
      } else {
        // 极少数情况下未带 goal 载荷，退回一次显式刷新
        await refreshGoal(goalId)
      }
      return res
    } catch (err) {
      setError(key, messageOf(err))
      return null
    } finally {
      setLoading(key, false)
      refreshTick.value += 1
    }
  }

  /** 暂停目标（在跑的 Job 不取消） */
  function pause(goalId: string) {
    return applyControl(goalId, () => apiPauseGoal(goalId))
  }

  /** 恢复目标并立即推进一次 */
  function resume(goalId: string) {
    return applyControl(goalId, () => apiResumeGoal(goalId))
  }

  /** 取消目标（在途 Job 与 pending 审批一并取消，执行记录保留） */
  function cancel(goalId: string, reason?: string) {
    return applyControl(goalId, () => apiCancelGoal(goalId, reason))
  }

  /** 调整目标预算（提高上限后后端会自动继续推进一次） */
  function updateBudget(goalId: string, body: GoalBudgetUpdate) {
    return applyControl(goalId, () => apiUpdateGoalBudget(goalId, body))
  }

  // ── 事件联动：只作为刷新信号 ──
  /** 该目标是否应跳过刷新（未加载或已终态） */
  function shouldSkipGoal(goalId: string): boolean {
    const status = byId.value[goalId]
    if (!status) return true
    return isTerminalStatus(status)
  }

  async function flushKey(key: string): Promise<void> {
    const sep = key.indexOf(':')
    const kind = key.slice(0, sep)
    const id = key.slice(sep + 1)
    if (kind === 'session') {
      // 只刷新已加载过的会话（值为 null 也算已加载：可能刚产生新目标）
      if (!(id in bySession.value)) return
      await refreshActive(id)
      return
    }
    if (kind === 'goal') {
      if (shouldSkipGoal(id)) return
      await refreshGoal(id)
    }
  }

  /** 加入待刷新集合，300ms 内合并为一次实际请求 */
  function scheduleRefresh(key: string): void {
    if (pendingKeys.has(key)) return
    pendingKeys.add(key)
    if (flushTimer !== null) return
    flushTimer = setTimeout(() => {
      flushTimer = null
      const keys = Array.from(pendingKeys)
      pendingKeys.clear()
      for (const k of keys) void flushKey(k)
    }, REFRESH_THROTTLE_MS)
  }

  /** 供测试清空未决刷新（不触发请求） */
  function cancelPendingRefresh(): void {
    pendingKeys.clear()
    if (flushTimer !== null) {
      clearTimeout(flushTimer)
      flushTimer = null
    }
  }

  /**
   * 事件入口：
   * - agent.*：按事件里的 goal_id / session_id 找到已加载目标做节流刷新；
   * - review.*：刷新该项目下等待审核的目标（审核结果会解锁这些目标）。
   * 不使用 payload 里的状态值，只用 id 定位。
   */
  function handleWorkspaceEvent(ev: WorkspaceEvent): void {
    const type = typeof ev.event_type === 'string' ? ev.event_type : ''
    if (!type) return
    const goalId = typeof ev.goal_id === 'string' ? ev.goal_id : null
    const sessionId = typeof ev.session_id === 'string' ? ev.session_id : null
    const projectId = typeof ev.project_id === 'string' ? ev.project_id : null

    if (type.startsWith('agent.')) {
      if (goalId) {
        if (goalId in byId.value) {
          if (!shouldSkipGoal(goalId)) scheduleRefresh(`goal:${goalId}`)
          return
        }
        // goal_id 不在已加载集合：退回会话维度（该会话可能刚产生第一个目标）
      }
      if (sessionId && sessionId in bySession.value) {
        scheduleRefresh(`session:${sessionId}`)
      }
      return
    }

    if (type.startsWith('review.')) {
      for (const [id, status] of Object.entries(byId.value)) {
        const goal = status?.goal
        if (!goal) continue
        if (projectId && goal.project_id !== projectId) continue
        if (goal.lifecycle_state !== 'waiting_approval') continue
        scheduleRefresh(`goal:${id}`)
      }
    }
  }

  // ── 断线恢复与页面可见性 ──
  /** 刷新所有已加载且非终态的目标（补齐期间可能错过的事件） */
  async function refreshAllLoaded(): Promise<void> {
    const goalIds = Object.keys(byId.value).filter((id) => !shouldSkipGoal(id))
    for (const id of goalIds) {
      await refreshGoal(id)
    }
    for (const sessionId of Object.keys(bySession.value)) {
      // 已有目标载荷的会话已在上面刷新过，避免重复请求
      if (bySession.value[sessionId]) continue
      await refreshActive(sessionId)
    }
  }

  const { connected } = useWorkspaceEvents()
  watch(connected, (now, before) => {
    if (now && !before) void refreshAllLoaded()
  })

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') void refreshAllLoaded()
    })
  }

  installAgentGoalEventBridge()

  // ── 派生 ──
  /** 已加载的目标 id 列表 */
  const loadedGoalIds = computed(() => Object.keys(byId.value))
  /** 当前有非终态目标的会话 id 列表 */
  const activeSessionIds = computed(() =>
    Object.entries(bySession.value)
      .filter(([, status]) => status?.goal && !isTerminalStatus(status))
      .map(([sessionId]) => sessionId),
  )

  function goalStatusForSession(sessionId: string): GoalStatusResponse | null {
    return bySession.value[sessionId] ?? null
  }

  function goalStatusForId(goalId: string): GoalStatusResponse | null {
    return byId.value[goalId] ?? null
  }

  function isLoading(key: string): boolean {
    return Boolean(loadingByKey[key])
  }

  function errorOf(key: string): string | null {
    return errorByKey[key] ?? null
  }

  return {
    // 状态
    bySession,
    byId,
    historyBySession,
    loadingByKey,
    errorByKey,
    refreshTick,
    // 派生
    loadedGoalIds,
    activeSessionIds,
    // 查询
    refreshActive,
    refreshGoal,
    loadHistory,
    goalStatusForSession,
    goalStatusForId,
    isLoading,
    errorOf,
    // 控制
    pause,
    resume,
    cancel,
    updateBudget,
    // 事件与补齐
    handleWorkspaceEvent,
    refreshAllLoaded,
    cancelPendingRefresh,
  }
})
