import { describe, expect, it } from 'vitest'
import type { LifecycleState, StepStatus, StepType } from '@/api/agentGoal'
import { KNOWN_ERROR_CODES, errorView, goalActions, lifecycleView, stepView } from './agentStatus'

/** 状态映射纯函数单测（Phase E · E0） */

describe('lifecycleView', () => {
  const ALL_STATES: LifecycleState[] = [
    'planning',
    'running',
    'waiting_job',
    'waiting_approval',
    'waiting_user',
    'paused',
    'partially_completed',
    'completed',
    'failed',
    'cancelled',
  ]

  it('覆盖全部生命周期且 label 非空', () => {
    for (const state of ALL_STATES) {
      const view = lifecycleView(state)
      expect(view.label.length).toBeGreaterThan(0)
      expect(view.label).not.toContain('未知')
      expect(view.tagClass.startsWith('is-')).toBe(true)
    }
  })

  it('只有 completed 允许出现「已完成」', () => {
    for (const state of ALL_STATES) {
      const view = lifecycleView(state)
      if (state === 'completed') expect(view.label).toBe('已完成')
      else expect(view.label).not.toContain('已完成')
    }
  })

  it('waiting_job 不出现生成完成，只写生成中', () => {
    const view = lifecycleView('waiting_job')
    expect(view.label).toBe('生成中')
    expect(view.label).not.toContain('完成')
    expect(view.isWaiting).toBe(true)
  })

  it('等待态标记正确', () => {
    expect(lifecycleView('waiting_approval').isWaiting).toBe(true)
    expect(lifecycleView('waiting_user').isWaiting).toBe(true)
    expect(lifecycleView('waiting_job').isWaiting).toBe(true)
    expect(lifecycleView('running').isWaiting).toBe(false)
    expect(lifecycleView('paused').isWaiting).toBe(false)
  })

  it('终态判定正确（paused / partially_completed 不是终态）', () => {
    expect(lifecycleView('completed').isTerminal).toBe(true)
    expect(lifecycleView('failed').isTerminal).toBe(true)
    expect(lifecycleView('cancelled').isTerminal).toBe(true)
    expect(lifecycleView('paused').isTerminal).toBe(false)
    expect(lifecycleView('partially_completed').isTerminal).toBe(false)
    expect(lifecycleView('running').isTerminal).toBe(false)
  })

  it('只有进行中的状态启用 pulse 动效', () => {
    const pulsing = ALL_STATES.filter((s) => lifecycleView(s).pulse)
    expect(pulsing.sort()).toEqual(['planning', 'running', 'waiting_job'])
  })

  it('未知与空值如实展示，不猜成已知状态', () => {
    expect(lifecycleView('mystery_state').label).toContain('mystery_state')
    expect(lifecycleView(null).label).toBe('状态未知')
    expect(lifecycleView(undefined).label).toBe('状态未知')
  })
})

describe('stepView', () => {
  const ALL_STATUS: StepStatus[] = [
    'pending',
    'ready',
    'running',
    'waiting_job',
    'waiting_approval',
    'waiting_user',
    'succeeded',
    'failed',
    'skipped',
    'cancelled',
  ]

  it('覆盖全部步骤状态且 label 非空', () => {
    for (const status of ALL_STATUS) {
      const view = stepView({ status })
      expect(view.label.length).toBeGreaterThan(0)
      expect(view.label).not.toContain('未知')
      expect(view.icon.length).toBeGreaterThan(0)
    }
  })

  it('只有 completed 语义的状态写「已完成」', () => {
    expect(stepView({ status: 'succeeded' }).label).toBe('已完成')
    for (const status of ALL_STATUS.filter((s) => s !== 'succeeded')) {
      expect(stepView({ status }).label).not.toContain('已完成')
    }
  })

  it('需要用户操作的状态标记 actionable', () => {
    expect(stepView({ status: 'waiting_approval' }).actionable).toBe(true)
    expect(stepView({ status: 'waiting_user' }).actionable).toBe(true)
    expect(stepView({ status: 'failed' }).actionable).toBe(true)
    expect(stepView({ status: 'succeeded' }).actionable).toBe(false)
    expect(stepView({ status: 'running' }).actionable).toBe(false)
  })

  it('pending 步骤按 step_type 展示类型语义', () => {
    expect(stepView({ status: 'pending', step_type: 'stage_expand' }).label).toBe('待展开')
    expect(stepView({ status: 'pending', step_type: 'track_job' }).label).toBe('跟踪已有任务')
    expect(stepView({ status: 'pending', step_type: 'review_gate' }).label).toBe('等待审核')
    expect(stepView({ status: 'pending', step_type: 'clarification' }).label).toBe('需要你确认')
  })

  it('覆盖全部步骤类型', () => {
    const ALL_TYPES: StepType[] = [
      'tool_call',
      'track_job',
      'stage_expand',
      'clarification',
      'review_gate',
    ]
    for (const type of ALL_TYPES) {
      const view = stepView({ status: 'pending', step_type: type })
      expect(view.label.length).toBeGreaterThan(0)
      expect(view.label).not.toContain('未知')
    }
  })

  it('真实状态优先于步骤类型', () => {
    // 已进入 running 的 stage_expand 不能再显示「待展开」
    expect(stepView({ status: 'running', step_type: 'stage_expand' }).label).toBe('执行中')
    expect(stepView({ status: 'succeeded', step_type: 'review_gate' }).label).toBe('已完成')
    expect(stepView({ status: 'waiting_job', step_type: 'track_job' }).label).toBe('生成中')
  })

  it('未知步骤状态如实展示', () => {
    const view = stepView({ status: 'weird_status' })
    expect(view.label).toContain('weird_status')
    expect(view.tagClass).toBe('is-stale')
  })
})

describe('errorView', () => {
  it('至少登记 15 个错误码', () => {
    expect(KNOWN_ERROR_CODES.length).toBeGreaterThanOrEqual(15)
  })

  it('所有已登记错误码都能给出人话说明，且不落到兜底文案', () => {
    for (const code of KNOWN_ERROR_CODES) {
      const view = errorView(code)
      expect(view.message.length).toBeGreaterThan(0)
      expect(view.message).not.toBe(`执行失败（错误码 ${code}）`)
      expect(view.code).toBe(code)
    }
  })

  it('可重试类错误给出 retry 动作', () => {
    const retryCodes = [
      'tool_internal_error',
      'lock_timeout',
      'TimeoutError',
      'ConnectionError',
      'ResourceBusy',
      'llm_timeout',
    ]
    for (const code of retryCodes) {
      const view = errorView(code)
      expect(view.action).toBe('retry')
      expect(view.actionLabel.length).toBeGreaterThan(0)
    }
  })

  it('预算不足给 raise_budget，前置缺失给 go_script，审核门禁给 review', () => {
    expect(errorView('budget_exceeded').action).toBe('raise_budget')
    expect(errorView('precondition_failed').action).toBe('go_script')
    expect(errorView('review_gate_blocked').action).toBe('review')
    expect(errorView('asset_pending_review').action).toBe('review')
    expect(errorView('keyframe_review_stale').action).toBe('review')
  })

  it('生成失败类给 keep_or_regenerate（保留或重新生成）', () => {
    expect(errorView('job_failed').action).toBe('keep_or_regenerate')
    expect(errorView('job_cancelled').action).toBe('keep_or_regenerate')
    expect(errorView('approval_rejected').action).toBe('keep_or_regenerate')
  })

  it('等待类不给操作按钮（action=none）', () => {
    for (const code of ['JobStillRunning', 'AwaitingApproval', 'WaitingUserInput', 'JobQueued']) {
      const view = errorView(code)
      expect(view.action).toBe('none')
      expect(view.actionLabel).toBe('')
    }
  })

  it('复合错误码优先整串匹配，其次按冒号前缀匹配', () => {
    expect(errorView('job_failed:review_gate_blocked').action).toBe('review')
    // job_failed:oom 走前缀 job_failed
    const prefixed = errorView('job_failed:oom')
    expect(prefixed.action).toBe('keep_or_regenerate')
    expect(prefixed.code).toBe('job_failed:oom')
    expect(prefixed.message).not.toContain('oom')
  })

  it('未知错误码不吞掉，保留原始码', () => {
    const view = errorView('totally_new_code')
    expect(view.message).toBe('执行失败（错误码 totally_new_code）')
    expect(view.action).toBe('none')
    expect(view.code).toBe('totally_new_code')
  })

  it('无错误码时用 result.message 兜底', () => {
    expect(errorView(null, { message: '后端补充说明' }).message).toBe('后端补充说明')
    expect(errorView(undefined).message).toBe('执行未成功，后端未返回错误码')
    expect(errorView('   ').code).toBe('')
  })
})

/** 控制按钮可见性纯函数单测（Phase E · E2 验收） */
describe('goalActions', () => {
  it('终态不显示任何控制按钮', () => {
    for (const state of ['completed', 'failed', 'cancelled']) {
      const actions = goalActions(state)
      expect(actions.canPause).toBe(false)
      expect(actions.canResume).toBe(false)
      expect(actions.canCancel).toBe(false)
      expect(actions.canAdjustSpec).toBe(false)
    }
  })
  it('superseded 目标即使非终态也隐藏全部按钮', () => {
    const actions = goalActions('running', 'superseded')
    expect(actions.canPause).toBe(false)
    expect(actions.canCancel).toBe(false)
    expect(actions.canAdjustSpec).toBe(false)
  })
  it('paused 显示「继续」而非「暂停」', () => {
    const actions = goalActions('paused')
    expect(actions.canResume).toBe(true)
    expect(actions.canPause).toBe(false)
    expect(actions.canCancel).toBe(true)
    expect(actions.canAdjustSpec).toBe(true)
  })
  it('进行中状态显示「暂停」', () => {
    for (const state of ['planning', 'running', 'waiting_job', 'waiting_approval', 'waiting_user', 'partially_completed']) {
      const actions = goalActions(state)
      expect(actions.canPause).toBe(true)
      expect(actions.canResume).toBe(false)
      expect(actions.canCancel).toBe(true)
      expect(actions.canAdjustSpec).toBe(true)
    }
  })
  it('未加载目标（null / undefined）按进行中处理且不报错', () => {
    for (const state of [null, undefined]) {
      const actions = goalActions(state)
      expect(actions.canPause).toBe(true)
      expect(actions.canResume).toBe(false)
    }
  })
})
