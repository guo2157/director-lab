import { describe, expect, it } from 'vitest'
import type { AgentPlanStep } from '@/api/agentGoal'
import {
  GROUP_FOLD_THRESHOLD,
  groupStepsByStage,
  isStepFinished,
  planReasonLabel,
  stageOfStep,
  stepDisplayName,
  visibleStepsOfGroup,
} from './planSteps'

/** 构造最小可用步骤 */
function step(
  index: number,
  overrides: Partial<AgentPlanStep> = {},
): AgentPlanStep {
  return {
    id: `s${index}`,
    step_index: index,
    step_key: null,
    tool_name: 'request_generate',
    status: 'pending',
    requires_approval: null,
    job_id: null,
    confirmation_id: null,
    error_code: null,
    error_message: '',
    ...overrides,
  }
}

/** 计划步骤分组与命名纯函数单测（Phase E · E3） */
describe('stageOfStep', () => {
  it('优先使用 args.stage', () => {
    expect(stageOfStep(step(0, { args: { stage: 'keyframes' }, step_key: 'clips:shot:x' }))).toBe(
      'keyframes',
    )
  })
  it('args.stage 非法时回退 step_key 前缀', () => {
    expect(stageOfStep(step(0, { args: { stage: 'not_a_stage' }, step_key: 'assets:asset:a1' }))).toBe(
      'assets',
    )
  })
  it('无法判定阶段时返回 null，不凭空猜测', () => {
    expect(stageOfStep(step(0, { step_key: 'project_overview' }))).toBeNull()
    expect(stageOfStep(step(0, { step_key: null }))).toBeNull()
  })
})

describe('groupStepsByStage', () => {
  it('按 STAGE_ORDER 顺序输出，与步骤输入顺序无关', () => {
    const groups = groupStepsByStage([
      step(1, { step_key: 'clips:shot:s1' }),
      step(2, { step_key: 'parse:parse:all' }),
      step(3, { step_key: 'assets:asset:a1' }),
    ])
    expect(groups.map((g) => g.stage)).toEqual(['parse', 'assets', 'clips'])
    expect(groups.map((g) => g.label)).toEqual(['解析', '资产', '分镜视频'])
  })
  it('无法归组的步骤进入「其他步骤」并排最后', () => {
    const groups = groupStepsByStage([
      step(1, { step_key: 'project_overview' }),
      step(2, { step_key: 'parse:parse:all' }),
    ])
    expect(groups.map((g) => g.stage)).toEqual(['parse', ''])
    expect(groups[1].label).toBe('其他步骤')
  })
  it('统计已完成与未完成条数', () => {
    const groups = groupStepsByStage([
      step(1, { step_key: 'parse:parse:all', status: 'succeeded' }),
      step(2, { step_key: 'parse:parse:all', status: 'failed' }),
      step(3, { step_key: 'parse:parse:all', status: 'skipped' }),
    ])
    expect(groups[0].total).toBe(3)
    expect(groups[0].finished).toBe(2)
    expect(groups[0].unfinished).toBe(1)
  })
  it('空列表返回空分组', () => {
    expect(groupStepsByStage([])).toEqual([])
  })
})

describe('visibleStepsOfGroup', () => {
  it('未超过阈值时全部展示', () => {
    const steps = Array.from({ length: GROUP_FOLD_THRESHOLD }, (_, i) =>
      step(i, { step_key: 'assets:asset:a', status: 'succeeded' }),
    )
    const [group] = groupStepsByStage(steps)
    expect(visibleStepsOfGroup(group, false)).toHaveLength(GROUP_FOLD_THRESHOLD)
  })
  it('超过阈值且未展开时只保留未完成步骤', () => {
    const steps = [
      ...Array.from({ length: GROUP_FOLD_THRESHOLD }, (_, i) =>
        step(i, { step_key: 'assets:asset:a', status: 'succeeded' }),
      ),
      step(99, { step_key: 'assets:asset:a', status: 'failed' }),
    ]
    const [group] = groupStepsByStage(steps)
    const visible = visibleStepsOfGroup(group, false)
    expect(visible).toHaveLength(1)
    expect(visible[0].status).toBe('failed')
  })
  it('展开后展示全部步骤', () => {
    const steps = Array.from({ length: GROUP_FOLD_THRESHOLD + 2 }, (_, i) =>
      step(i, { step_key: 'assets:asset:a', status: 'succeeded' }),
    )
    const [group] = groupStepsByStage(steps)
    expect(visibleStepsOfGroup(group, true)).toHaveLength(GROUP_FOLD_THRESHOLD + 2)
  })
})

describe('isStepFinished', () => {
  it('只有 succeeded / skipped / cancelled 视为收敛', () => {
    expect(isStepFinished('succeeded')).toBe(true)
    expect(isStepFinished('skipped')).toBe(true)
    expect(isStepFinished('cancelled')).toBe(true)
    expect(isStepFinished('failed')).toBe(false)
    expect(isStepFinished('waiting_user')).toBe(false)
    expect(isStepFinished(null)).toBe(false)
  })
})

describe('stepDisplayName', () => {
  it('优先使用后端 description', () => {
    expect(
      stepDisplayName(step(0, { description: '生成分镜图 第1集第1镜', args: { shot_id: 'x' } })),
    ).toBe('生成分镜图 第1集第1镜')
  })
  it('无 description 时按 args 目标回退，不编造名称', () => {
    expect(stepDisplayName(step(0, { args: { shot_id: 'sh_1' } }))).toBe('镜头 sh_1')
    expect(stepDisplayName(step(0, { args: { entity_id: 'en_1' } }))).toBe('资产 en_1')
  })
  it('全部缺失时回退 step_key，再回退工具名', () => {
    expect(stepDisplayName(step(0, { step_key: 'parse:parse:all' }))).toBe('parse:parse:all')
    expect(stepDisplayName(step(0, { step_key: null, tool_name: 'compose_video' }))).toBe(
      'compose_video',
    )
    expect(stepDisplayName(step(0, { step_key: null, tool_name: '' }))).toBe('未命名步骤')
  })
})

describe('planReasonLabel', () => {
  it('已知原因映射为中文', () => {
    expect(planReasonLabel('failure')).toBe('因失败重新规划')
    expect(planReasonLabel('expansion')).toBe('阶段展开')
    expect(planReasonLabel('upstream_version_changed')).toBe('上游版本变化')
    expect(planReasonLabel('user_goal_changed')).toBe('目标调整')
  })
  it('未知原因原样展示，不吞掉', () => {
    expect(planReasonLabel('something_new')).toBe('something_new')
  })
  it('空值返回空字符串', () => {
    expect(planReasonLabel(null)).toBe('')
    expect(planReasonLabel(undefined)).toBe('')
  })
})
