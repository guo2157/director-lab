/**
 * 计划步骤分组、折叠与命名（Agent Runtime Phase E · E3）
 *
 * 纯函数集合：无 Vue 依赖、无副作用，可在 node 环境直接单测。
 *
 * 阶段来源（只来自后端事实，不自行推断）：
 * - 单元步骤：step_key = {unit.stage}:{unit.kind}:{target}（planner._unit_signature_key）
 * - 说明 / 审核步骤：args.stage（planner._clarification_step 与审核步骤显式写入）
 * - 阶段键与顺序对齐 production_dag.STAGE_ORDER；audio（配音）未在 E3 原文列举，
 *   但后端存在该阶段，同样展示以免步骤丢失。
 */
import type { AgentPlanStep } from '@/api/agentGoal'

/** 阶段顺序与中文标题（顺序即 STAGE_ORDER） */
export const PLAN_STAGE_DEFS: readonly { key: string; label: string }[] = [
  { key: 'script', label: '剧本' },
  { key: 'script_review', label: '剧本审核' },
  { key: 'parse', label: '解析' },
  { key: 'parse_confirm', label: '确认解析' },
  { key: 'assets', label: '资产' },
  { key: 'keyframes', label: '分镜图' },
  { key: 'clips', label: '分镜视频' },
  { key: 'audio', label: '配音' },
  { key: 'compose', label: '合成' },
  { key: 'export', label: '导出' },
] as const

const STAGE_LABELS = new Map(PLAN_STAGE_DEFS.map((d) => [d.key, d.label]))

/** 阶段内步骤超过该数量时默认折叠，只显示未完成项 */
export const GROUP_FOLD_THRESHOLD = 8

/** 步骤是否已收敛（不再有动作入口） */
export function isStepFinished(status: string | null | undefined): boolean {
  return status === 'succeeded' || status === 'skipped' || status === 'cancelled'
}

/** 从步骤中取阶段键：args.stage 优先，其次 step_key 前缀；无法判定返回 null */
export function stageOfStep(
  step: Pick<AgentPlanStep, 'step_key' | 'args'>,
): string | null {
  const args = step.args
  if (args && typeof args === 'object') {
    const stage = (args as Record<string, unknown>).stage
    if (typeof stage === 'string' && STAGE_LABELS.has(stage)) return stage
  }
  const key = step.step_key ?? ''
  const prefix = key.split(':')[0] ?? ''
  if (prefix && STAGE_LABELS.has(prefix)) return prefix
  return null
}

/** 阶段分组 */
export interface PlanStepGroup {
  /** 阶段键；空字符串表示无法归组的步骤 */
  stage: string
  label: string
  steps: AgentPlanStep[]
  total: number
  /** 已收敛（succeeded / skipped / cancelled）条数 */
  finished: number
  /** 未完成条数 */
  unfinished: number
}

function makeGroup(stage: string, label: string, steps: AgentPlanStep[]): PlanStepGroup {
  const finished = steps.filter((s) => isStepFinished(s.status)).length
  return {
    stage,
    label,
    steps,
    total: steps.length,
    finished,
    unfinished: steps.length - finished,
  }
}

/** 按阶段分组：已知阶段按 STAGE_ORDER 排序，无法归组的步骤放最后（按 step_index 排） */
export function groupStepsByStage(steps: AgentPlanStep[]): PlanStepGroup[] {
  const buckets = new Map<string, AgentPlanStep[]>()
  for (const step of steps) {
    const stage = stageOfStep(step) ?? ''
    const list = buckets.get(stage)
    if (list) list.push(step)
    else buckets.set(stage, [step])
  }

  const groups: PlanStepGroup[] = []
  for (const def of PLAN_STAGE_DEFS) {
    const list = buckets.get(def.key)
    if (!list || list.length === 0) continue
    groups.push(makeGroup(def.key, def.label, list))
    buckets.delete(def.key)
  }

  const rest: AgentPlanStep[] = []
  for (const list of buckets.values()) rest.push(...list)
  if (rest.length > 0) {
    rest.sort((a, b) => a.step_index - b.step_index)
    groups.push(makeGroup('', '其他步骤', rest))
  }
  return groups
}

/**
 * 折叠视图：未展开且组内超过阈值时，只返回未完成步骤。
 * 全部完成时返回空数组（由组件显示「全部已完成」提示）。
 */
export function visibleStepsOfGroup(
  group: PlanStepGroup,
  expanded: boolean,
): AgentPlanStep[] {
  if (expanded || group.total <= GROUP_FOLD_THRESHOLD) return group.steps
  return group.steps.filter((s) => !isStepFinished(s.status))
}

/** 步骤可读名称：优先后端 description，其次按 args 中的目标 ID 组名，最后回退 key / 工具名 */
export function stepDisplayName(
  step: Pick<AgentPlanStep, 'description' | 'args' | 'step_key' | 'tool_name'>,
): string {
  const desc = (step.description ?? '').trim()
  if (desc) return desc
  const args = (step.args ?? {}) as Record<string, unknown>
  const shotId = args.shot_id
  if (typeof shotId === 'string' && shotId) return `镜头 ${shotId}`
  const entityId = args.entity_id
  if (typeof entityId === 'string' && entityId) return `资产 ${entityId}`
  const target = args.target
  if (typeof target === 'string' && target) return target
  const key = (step.step_key ?? '').trim()
  if (key) return key
  return step.tool_name || '未命名步骤'
}

/** 计划版本触发原因 → 中文（未知原因原样展示，不吞掉） */
const REASON_LABELS: Record<string, string> = {
  failure: '因失败重新规划',
  expansion: '阶段展开',
  upstream_version_changed: '上游版本变化',
  user_goal_changed: '目标调整',
  initial: '初始计划',
}

/** 计划版本原因的展示文案；空值返回空字符串 */
export function planReasonLabel(reason?: string | null): string {
  if (!reason) return ''
  return REASON_LABELS[reason] ?? reason
}
