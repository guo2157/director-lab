/**
 * Agent 进度展示纯函数（Agent Runtime Phase E · E8）
 *
 * 三类进度分开计算，不合并成一个百分比。
 * - 计划进度：已结束步骤 / 步骤总数（stage_expand 不计入总数）
 * - 生成任务进度：来自 TaskStage 的排队/生成中/成功/失败数量
 * - 产物进度：stage_progress 的 done/total/reviewed 文案
 *
 * 本文件为纯函数集合（无 Vue 依赖、无副作用），可在 node 环境下直接单测。
 */
import type { AgentPlanStep, StageProgressEntry, WaitingSummary } from "@/api/agentGoal"

/** TaskStage 摘要（最小必需字段，与 useTaskEvents 返回的 taskSnapshots 兼容） */
export interface TaskStageSummary {
  total: number
  queued: number
  running: number
  succeeded: number
  failed: number
}

/** 计划进度（步骤计数，不是工作量百分比） */
export interface PlanProgress {
  done: number
  total: number
  /**: stage_expand 占位步骤数（不计入 total） */
  placeholderCount: number
  /**: 是否存在待展开的阶段 */
  hasPendingStage: boolean
}

/** 生成任务进度（来自统一任务 TaskStage） */
export interface JobProgress {
  queued: number
  running: number
  succeeded: number
  failed: number
  total: number
  /**: 没有可用数据时为 true */
  noData: boolean
}

/** 产物进度（从 stage_progress 派生的单阶段摘要） */
export interface ArtifactProgress {
  stage: string
  label: string
  done: number
  total: number
  generating: number
  failed: number
  reviewed: number
  /**: 该阶段无产物数据时隐藏 */
  hidden: boolean
}

/** 产物进度汇总（所有有效阶段的列表） */
export interface ArtifactProgressSummary {
  stages: ArtifactProgress[]
  /**: 无 stage_progress 或全部 hidden 时为 true */
  noData: boolean
}

/**
 * 计划进度：已结束步骤（succeeded/skipped）与步骤总数的计数。
 * stage_expand 占位步骤不计入总数；存在待展开阶段时 hasPendingStage=true。
 */
export function planProgress(steps: AgentPlanStep[] | null | undefined): PlanProgress {
  if (!steps || steps.length === 0) return { done: 0, total: 0, placeholderCount: 0, hasPendingStage: false }
  let hasPendingStage = false
  const realSteps = steps.filter((s) => {
    if (s.step_type === "stage_expand") { hasPendingStage = true; return false }
    return true
  })
  const done = steps.filter((s) => s.status === "succeeded" || s.status === "skipped").length
  return {
    done,
    total: realSteps.length,
    placeholderCount: steps.findIndex((s) => s.step_type === "stage_expand") >= 0 ? Math.max(0, steps.length - realSteps.length) : 0,
    hasPendingStage,
  }
}

/** 计划进度文案：如「计划步骤 12 / 30」或「计划步骤 12 / 30（后续阶段待展开）」 */
export function planProgressText(p: PlanProgress): string {
  if (p.total <= 0) return "暂无步骤"
  const base = `计划步骤 ${p.done} / ${p.total}`
  return p.hasPendingStage ? `${base}（后续阶段待展开）` : base
}

/**
 * 生成任务进度：从 TaskStage 提取排队/运行中/成功/失败计数。
 * 没有可用数据时返回 noData=true。
 */
export function jobProgress(stage: TaskStageSummary | null | undefined): JobProgress {
  if (!stage || stage.total <= 0) return { queued: 0, running: 0, succeeded: 0, failed: 0, total: 0, noData: true }
  return {
    queued: stage.queued ?? 0,
    running: stage.running ?? 0,
    succeeded: stage.succeeded ?? 0,
    failed: stage.failed ?? 0,
    total: stage.total,
    noData: false,
  }
}

/** 生成任务进度文案：如「生成任务：排队 2 / 生成中 3 / 成功 8 / 失败 1」 */
export function jobProgressText(p: JobProgress): string {
  if (p.noData) return "暂无生成任务"
  const parts: string[] = []
  if (p.queued > 0) parts.push(`排队 ${p.queued}`)
  if (p.running > 0) parts.push(`生成中 ${p.running}`)
  if (p.succeeded > 0 && p.succeeded === p.total) return `已完成 ${p.total} 个`
  parts.push(`成功 ${p.succeeded}`, `失败 ${p.failed}`)
  return `生成任务：${parts.join(" / ")}`
}

/**
 * 产物进度：从 stage_progress 提取所有有效阶段。
 * 仅 total>0 的阶段才显示；无数据时返回 noData=true。
 */
export function artifactProgressSummary(entries: StageProgressEntry[] | null | undefined): ArtifactProgressSummary {
  if (!entries || entries.length === 0) return { stages: [], noData: true }
  const stages = entries
    .filter((e) => (e.total ?? 0) > 0)
    .map((e) => ({
      stage: e.stage,
      label: e.label || e.stage,
      done: e.done ?? 0,
      total: e.total ?? 0,
      generating: e.generating ?? 0,
      failed: e.failed ?? 0,
      reviewed: e.reviewed ?? 0,
      hidden: false,
    }))
  return { stages, noData: stages.length === 0 }
}

/** 产物进度文案：如「角色 3/3 · 场景 5/5 · 分镜图 18/26（已审 10）」 */
export function artifactProgressText(s: ArtifactProgressSummary): string {
  if (s.noData || s.stages.length === 0) return "暂无产物进度"
  return s.stages
    .map((st) => {
      const base = `${st.label} ${st.done}/${st.total}`
      return st.reviewed > 0 ? `${base}（已审 ${st.reviewed}）` : base
    })
    .join(" · ")
}

/** 终态文案辅助（E8 第 3 条）：completed/failed/partially_completed 的差异化展示 */
export interface TerminalSummary {
  lifecycle: string
  artifactText: string
  planText: string
  failedStepCount: number
  firstErrorMessage: string | null
}

/**
 * 终态目标展示摘要：completed 显示产物最终数量，partially_completed 列出未完成项，
 * failed 显示失败步骤数与首个失败原因。
 */
export function terminalSummary(
  lifecycle: string | null | undefined,
  artifacts: ArtifactProgressSummary,
  plan: PlanProgress,
  steps: AgentPlanStep[] | null | undefined,
): TerminalSummary {
  const failedSteps = (steps || []).filter((s) => s.status === "failed")
  const firstError = failedSteps.find((s) => s.error_message)?.error_message || null
  return {
    lifecycle: lifecycle || "unknown",
    artifactText: artifactProgressText(artifacts),
    planText: planProgressText(plan),
    failedStepCount: failedSteps.length,
    firstErrorMessage: firstError,
  }
}
