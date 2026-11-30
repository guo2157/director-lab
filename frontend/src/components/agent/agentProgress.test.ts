import { describe, expect, it } from "vitest"
import type { AgentPlanStep, StageProgressEntry } from "@/api/agentGoal"
import {
  planProgress,
  planProgressText,
  jobProgress,
  jobProgressText,
  artifactProgressSummary,
  artifactProgressText,
  terminalSummary,
} from "./agentProgress"
import type { TaskStageSummary } from "./agentProgress"

function s(overrides: Partial<AgentPlanStep> = {}): AgentPlanStep {
  return {
    id: "step-1",
    step_index: 0,
    step_key: null,
    tool_name: "test",
    status: "succeeded",
    requires_approval: null,
    job_id: null,
    confirmation_id: null,
    error_code: null,
    error_message: "",
    ...overrides,
  }
}

function stage(overrides: Partial<StageProgressEntry> = {}): StageProgressEntry {
  return { stage: "assets", label: "资产", total: 30, done: 20, generating: 3, failed: 2, reviewed: 15, complete_as_target: false, satisfied_for_downstream: false, ...overrides }
}

describe("planProgress", () => {
  it("null or empty → zero", () => {
    expect(planProgress(null)).toEqual({ done: 0, total: 0, placeholderCount: 0, hasPendingStage: false })
    expect(planProgress([])).toEqual({ done: 0, total: 0, placeholderCount: 0, hasPendingStage: false })
  })
  it("counts succeeded and skipped as done", () => {
    const steps: AgentPlanStep[] = [
      s({ status: "succeeded" }),
      s({ status: "skipped" }),
      s({ status: "running" }),
      s({ status: "failed" }),
      s({ status: "pending" }),
    ]
    const r = planProgress(steps)
    expect(r.done).toBe(2)
    expect(r.total).toBe(5)
  })
  it("excludes stage_expand from total", () => {
    const steps: AgentPlanStep[] = [
      s({ status: "succeeded", step_type: "tool_call" }),
      s({ status: "succeeded", step_type: "tool_call" }),
      s({ status: "pending", step_type: "stage_expand" }),
      s({ status: "pending", step_type: "stage_expand" }),
    ]
    const r = planProgress(steps)
    expect(r.done).toBe(2)
    expect(r.total).toBe(2)
    expect(r.placeholderCount).toBe(2)
    expect(r.hasPendingStage).toBe(true)
  })
  it("all stage_expand → no real steps", () => {
    const steps: AgentPlanStep[] = [
      s({ status: "pending", step_type: "stage_expand" }),
    ]
    const r = planProgress(steps)
    expect(r.total).toBe(0)
    expect(r.hasPendingStage).toBe(true)
  })
})

describe("planProgressText", () => {
  it("no steps", () => {
    expect(planProgressText({ done: 0, total: 0, placeholderCount: 0, hasPendingStage: false })).toBe("暂无步骤")
  })
  it("normal", () => {
    expect(planProgressText({ done: 12, total: 30, placeholderCount: 0, hasPendingStage: false })).toBe("计划步骤 12 / 30")
  })
  it("with pending stage", () => {
    expect(planProgressText({ done: 5, total: 5, placeholderCount: 3, hasPendingStage: true })).toBe("计划步骤 5 / 5（后续阶段待展开）")
  })
})

describe("jobProgress", () => {
  it("null → noData", () => {
    expect(jobProgress(null).noData).toBe(true)
  })
  it("zero total → noData", () => {
    expect(jobProgress({ total: 0, queued: 0, running: 0, succeeded: 0, failed: 0 }).noData).toBe(true)
  })
  it("normal", () => {
    const r = jobProgress({ total: 10, queued: 2, running: 3, succeeded: 4, failed: 1 })
    expect(r).toEqual({ total: 10, queued: 2, running: 3, succeeded: 4, failed: 1, noData: false })
  })
})

describe("jobProgressText", () => {
  it("noData", () => expect(jobProgressText({ noData: true, total: 0, queued: 0, running: 0, succeeded: 0, failed: 0 })).toBe("暂无生成任务"))
  it("all done", () => expect(jobProgressText({ noData: false, total: 5, queued: 0, running: 0, succeeded: 5, failed: 0 })).toBe("已完成 5 个"))
  it("mixed", () => expect(jobProgressText({ noData: false, total: 10, queued: 2, running: 3, succeeded: 4, failed: 1 })).toBe("生成任务：排队 2 / 生成中 3 / 成功 4 / 失败 1"))
})

describe("artifactProgressSummary", () => {
  it("null → noData", () => {
    expect(artifactProgressSummary(null).noData).toBe(true)
    expect(artifactProgressSummary([]).noData).toBe(true)
  })
  it("filters zero-total", () => {
    const entries = [
      stage({ stage: "script", label: "剧本", total: 0, done: 0 }),
      stage({ stage: "assets", label: "资产", total: 30, done: 20 }),
      stage({ stage: "keyframes", label: "分镜图", total: 26, done: 18, reviewed: 10 }),
    ]
    const r = artifactProgressSummary(entries)
    expect(r.stages.length).toBe(2)
    expect(r.stages[1].reviewed).toBe(10)
  })
})

describe("artifactProgressText", () => {
  it("noData", () => expect(artifactProgressText({ stages: [], noData: true })).toBe("暂无产物进度"))
  it("with reviewed", () => {
    const r = artifactProgressSummary([
      stage({ label: "资产", total: 30, done: 20, reviewed: 15 }),
      stage({ label: "分镜图", total: 26, done: 18, reviewed: 10 }),
    ])
    expect(artifactProgressText(r)).toBe("资产 20/30（已审 15） · 分镜图 18/26（已审 10）")
  })
})

describe("terminalSummary", () => {
  it("completed", () => {
    const artifacts = artifactProgressSummary([stage({ label: "资产", total: 30, done: 30, reviewed: 30 })])
    const plan = planProgress([s({ status: "succeeded" }), s({ status: "succeeded" })])
    const ts = terminalSummary("completed", artifacts, plan, null)
    expect(ts.lifecycle).toBe("completed")
    expect(ts.artifactText).toBe("资产 30/30（已审 30）")
    expect(ts.failedStepCount).toBe(0)
  })
  it("failed with error", () => {
    const steps: AgentPlanStep[] = [
      s({ status: "succeeded" }),
      s({ status: "failed", error_message: "工具内部错误" }),
      s({ status: "failed", error_message: "" }),
    ]
    const plan = planProgress(steps)
    const ts = terminalSummary("failed", { stages: [], noData: true }, plan, steps)
    expect(ts.failedStepCount).toBe(2)
    expect(ts.firstErrorMessage).toBe("工具内部错误")
  })
})
