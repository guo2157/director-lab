import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { GoalStatusResponse, LifecycleState } from '@/api/agentGoal'
import type { WorkspaceEvent } from '@/api/workspace'
import { REFRESH_THROTTLE_MS, isTerminalStatus, useAgentGoalStore } from './agentGoal'

/**
 * Agent 目标 store 单测（Phase E · E0）
 *
 * 只验证「什么时候发请求」这一个关键契约，不验证展示：
 * 事件是刷新信号，不是状态来源；终态与未加载对象一律不发请求。
 */

vi.mock('@/api/agentGoal', () => ({
  getActiveGoal: vi.fn(),
  getGoal: vi.fn(),
  listGoals: vi.fn(),
  pauseGoal: vi.fn(),
  resumeGoal: vi.fn(),
  cancelGoal: vi.fn(),
  updateGoalBudget: vi.fn(),
}))

const api = await import('@/api/agentGoal')
const mockedGetGoal = vi.mocked(api.getGoal)
const mockedGetActiveGoal = vi.mocked(api.getActiveGoal)

/** 造一份最小可用的目标状态载荷 */
function makeStatus(options: {
  goalId?: string
  sessionId?: string
  lifecycle?: LifecycleState | null
  goalStatus?: string
  projectId?: string | null
} = {}): GoalStatusResponse {
  const goalId = options.goalId ?? 'goal-1'
  return {
    has_active_goal: (options.goalStatus ?? 'active') === 'active',
    goal_id: goalId,
    goal: {
      goal_id: goalId,
      session_id: options.sessionId ?? 'sess-1',
      project_id: options.projectId ?? 'proj-1',
      description: '测试目标',
      goal_type: 'user_request',
      constraints: null,
      success_criteria: null,
      status: options.goalStatus ?? 'active',
      fingerprint: 'fp-1',
      created_at: null,
      updated_at: null,
      agent_task_id: null,
      task_id: null,
      lifecycle_state: options.lifecycle ?? 'running',
      last_tick_at: null,
      loop_status: options.lifecycle ?? 'running',
    },
    steps: [],
    loop_status: options.lifecycle ?? 'running',
  }
}

/** 造一条工作台事件（payload 由后端平铺到顶层） */
function makeEvent(eventType: string, extra: Record<string, unknown> = {}): WorkspaceEvent {
  return {
    seq: 1,
    event_type: eventType,
    session_id: null,
    project_id: null,
    route_name: null,
    created_at: null,
    ...extra,
  }
}

/** 推进到节流窗口结束，让合并后的刷新真正执行 */
async function flushThrottle(): Promise<void> {
  await vi.advanceTimersByTimeAsync(REFRESH_THROTTLE_MS + 1)
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.useFakeTimers()
  vi.clearAllMocks()
  mockedGetGoal.mockImplementation(async (goalId: string) => makeStatus({ goalId }))
  mockedGetActiveGoal.mockImplementation(async (sessionId: string) => makeStatus({ sessionId }))
})

afterEach(() => {
  vi.useRealTimers()
  vi.clearAllMocks()
})

describe('isTerminalStatus', () => {
  it('completed / failed / cancelled 与 superseded 视为终态', () => {
    expect(isTerminalStatus(makeStatus({ lifecycle: 'completed' }))).toBe(true)
    expect(isTerminalStatus(makeStatus({ lifecycle: 'failed' }))).toBe(true)
    expect(isTerminalStatus(makeStatus({ lifecycle: 'cancelled' }))).toBe(true)
    expect(isTerminalStatus(makeStatus({ goalStatus: 'superseded' }))).toBe(true)
  })

  it('进行中与暂停不算终态', () => {
    expect(isTerminalStatus(makeStatus({ lifecycle: 'running' }))).toBe(false)
    expect(isTerminalStatus(makeStatus({ lifecycle: 'paused' }))).toBe(false)
    expect(isTerminalStatus(makeStatus({ lifecycle: 'waiting_job' }))).toBe(false)
    expect(isTerminalStatus(makeStatus({ lifecycle: 'partially_completed' }))).toBe(false)
    expect(isTerminalStatus(null)).toBe(false)
  })
})

describe('事件联动节流', () => {
  it('同一目标的多个事件在 300ms 内只触发一次请求', async () => {
    const store = useAgentGoalStore()
    await store.refreshGoal('goal-1')
    mockedGetGoal.mockClear()

    // 连续 5 条同一目标的事件，全部落在同一个节流窗口
    for (let i = 0; i < 5; i += 1) {
      store.handleWorkspaceEvent(makeEvent('agent.step.updated', { goal_id: 'goal-1' }))
    }

    // 窗口未结束前不发请求
    expect(mockedGetGoal).not.toHaveBeenCalled()
    await flushThrottle()
    expect(mockedGetGoal).toHaveBeenCalledTimes(1)
    expect(mockedGetGoal).toHaveBeenCalledWith('goal-1')
  })

  it('不同目标各自刷新，互不合并', async () => {
    const store = useAgentGoalStore()
    await store.refreshGoal('goal-1')
    await store.refreshGoal('goal-2')
    mockedGetGoal.mockClear()

    store.handleWorkspaceEvent(makeEvent('agent.goal.updated', { goal_id: 'goal-1' }))
    store.handleWorkspaceEvent(makeEvent('agent.goal.updated', { goal_id: 'goal-2' }))
    await flushThrottle()

    expect(mockedGetGoal).toHaveBeenCalledTimes(2)
    expect(mockedGetGoal.mock.calls.map((c: [string]) => c[0]).sort()).toEqual(['goal-1', 'goal-2'])
  })

  it('终态目标收到事件不刷新', async () => {
    const store = useAgentGoalStore()
    mockedGetGoal.mockImplementation(async (goalId: string) =>
      makeStatus({ goalId, lifecycle: 'completed' }),
    )
    await store.refreshGoal('goal-1')
    mockedGetGoal.mockClear()

    store.handleWorkspaceEvent(makeEvent('agent.step.updated', { goal_id: 'goal-1' }))
    await flushThrottle()
    expect(mockedGetGoal).not.toHaveBeenCalled()
  })

  it('未加载的 goal_id 且会话未加载时不发任何请求', async () => {
    const store = useAgentGoalStore()
    store.handleWorkspaceEvent(
      makeEvent('agent.step.updated', { goal_id: 'goal-unknown', session_id: 'sess-unknown' }),
    )
    await flushThrottle()

    expect(mockedGetGoal).not.toHaveBeenCalled()
    expect(mockedGetActiveGoal).not.toHaveBeenCalled()
  })

  it('goal_id 未加载但会话已加载时，按会话刷新', async () => {
    const store = useAgentGoalStore()
    // 先把会话加载为「无目标」，模拟新目标刚产生
    mockedGetActiveGoal.mockImplementationOnce(async () => ({ has_active_goal: false, goal: null, loop_status: 'unknown' }))
    await store.refreshActive('sess-1')
    mockedGetActiveGoal.mockClear()
    mockedGetActiveGoal.mockImplementation(async (sessionId: string) => makeStatus({ sessionId }))

    store.handleWorkspaceEvent(
      makeEvent('agent.goal.created', { goal_id: 'goal-new', session_id: 'sess-1' }),
    )
    await flushThrottle()

    expect(mockedGetActiveGoal).toHaveBeenCalledTimes(1)
    expect(mockedGetActiveGoal).toHaveBeenCalledWith('sess-1')
  })
})

describe('review 事件联动', () => {
  it('只刷新同项目且等待审核的目标', async () => {
    const store = useAgentGoalStore()
    mockedGetGoal.mockImplementation(async (goalId: string) =>
      makeStatus({
        goalId,
        lifecycle: goalId === 'goal-wait' ? 'waiting_approval' : 'running',
        projectId: goalId === 'goal-other-project' ? 'proj-2' : 'proj-1',
      }),
    )
    await store.refreshGoal('goal-wait')
    await store.refreshGoal('goal-running')
    await store.refreshGoal('goal-other-project')
    mockedGetGoal.mockClear()

    store.handleWorkspaceEvent(
      makeEvent('review.asset_updated', { project_id: 'proj-1' }),
    )
    await flushThrottle()

    expect(mockedGetGoal).toHaveBeenCalledTimes(1)
    expect(mockedGetGoal).toHaveBeenCalledWith('goal-wait')
  })
})

describe('断线补齐刷新', () => {
  it('refreshAllLoaded 只刷新非终态目标，并补齐无载荷会话', async () => {
    const store = useAgentGoalStore()
    mockedGetGoal.mockImplementation(async (goalId: string) =>
      makeStatus({ goalId, lifecycle: goalId === 'goal-done' ? 'completed' : 'running' }),
    )
    await store.refreshGoal('goal-live')
    await store.refreshGoal('goal-done')

    // 构造一个「已加载但当前无目标」的会话
    mockedGetActiveGoal.mockImplementationOnce(async () => ({ has_active_goal: false, goal: null, loop_status: 'unknown' }))
    await store.refreshActive('sess-empty')

    mockedGetGoal.mockClear()
    mockedGetActiveGoal.mockClear()
    await store.refreshAllLoaded()

    expect(mockedGetGoal).toHaveBeenCalledTimes(1)
    expect(mockedGetGoal).toHaveBeenCalledWith('goal-live')
    expect(mockedGetActiveGoal).toHaveBeenCalledTimes(1)
    expect(mockedGetActiveGoal).toHaveBeenCalledWith('sess-empty')
  })
})

describe('控制动作', () => {
  it('pause 成功后直接用返回载荷更新状态，不再额外查询', async () => {
    const store = useAgentGoalStore()
    await store.refreshGoal('goal-1')
    mockedGetGoal.mockClear()
    vi.mocked(api.pauseGoal).mockImplementation(async (goalId: string) =>
      makeStatus({ goalId, lifecycle: 'paused' }),
    )

    await store.pause('goal-1')

    expect(api.pauseGoal).toHaveBeenCalledWith('goal-1')
    expect(mockedGetGoal).not.toHaveBeenCalled()
    expect(store.goalStatusForId('goal-1')?.goal?.lifecycle_state).toBe('paused')
  })

  it('控制动作失败时记录错误文案，不覆盖已有状态', async () => {
    const store = useAgentGoalStore()
    await store.refreshGoal('goal-1')
    vi.mocked(api.cancelGoal).mockRejectedValue(new Error('目标已结束'))

    const result = await store.cancel('goal-1', '测试取消')

    expect(result).toBeNull()
    expect(store.errorOf('goal:goal-1')).toBe('目标已结束')
    expect(store.goalStatusForId('goal-1')?.goal?.lifecycle_state).toBe('running')
  })
})
