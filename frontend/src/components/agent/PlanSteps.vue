<script setup lang="ts">
/**
 * 计划步骤列表（Agent Runtime Phase E · E3）
 *
 * 数据来源：
 * - 计划版本摘要 / 明细：E1 的 plans 接口（只读，按需加载，不进全局轮询）
 * - 步骤状态：与目标状态接口同一份数据，组件不自行修改任何步骤状态
 *
 * 展示约束：
 * - 状态文案始终带中文，不只靠颜色（复用 status-tag 与 stepView）
 * - 历史版本只读并标明「已被替换」
 * - 单组超过 100 条时使用虚拟列表
 */
import { computed, onMounted, ref, watch } from 'vue'
import { NSelect, NVirtualList } from 'naive-ui'
import type { AgentPlanStep, GoalPlanDetail, GoalPlanSummary } from '@/api/agentGoal'
import { useAgentGoalStore } from '@/stores/agentGoal'
import {
  GROUP_FOLD_THRESHOLD,
  groupStepsByStage,
  planReasonLabel,
  visibleStepsOfGroup,
} from './planSteps'
import PlanStepRow from './PlanStepRow.vue'

const props = defineProps<{
  goalId: string
  /** 紧凑模式（侧边面板使用） */
  compact?: boolean
}>()

const store = useAgentGoalStore()
const status = computed(() => store.goalStatusForId(props.goalId) ?? null)
const latestPlan = computed(() => status.value?.latest_plan ?? null)

/** 版本摘要列表 */
const summaries = ref<GoalPlanSummary[]>([])
/** 当前查看的版本明细 */
const detail = ref<GoalPlanDetail | null>(null)
const loading = ref(false)
const loadError = ref('')
/** 阶段展开状态（按阶段键记录，未记录即折叠） */
const expanded = ref<Record<string, boolean>>({})
/** 正在重试的步骤 */
const retryingStepId = ref<string | null>(null)
const retryError = ref('')

const steps = computed<AgentPlanStep[]>(() => detail.value?.steps ?? [])
const groups = computed(() => groupStepsByStage(steps.value))

/** 历史版本（被替换或不是最新一版）：只读，不显示重试 */
const isHistory = computed(() => {
  const d = detail.value
  if (!d) return false
  if (d.status === 'superseded') return true
  const latest = latestPlan.value
  return latest != null && d.plan_id !== latest.plan_id
})

/** 版本下拉：历史在前、最新在上的展示顺序由后端 revision 倒序保证 */
const planOptions = computed(() =>
  summaries.value.map((s) => ({
    label: `第 ${s.revision} 版${s.steps_count ? `（${s.steps_count} 步）` : ''}`,
    value: s.plan_id,
  })),
)

const selectedPlanId = computed({
  get: () => detail.value?.plan_id ?? null,
  set: (planId: string | null) => {
    if (planId) void loadDetail(planId)
  },
})

const revisionLabel = computed(() => {
  const d = detail.value
  if (!d) return ''
  const reason = planReasonLabel(d.reason)
  return reason ? `第 ${d.revision} 版计划 · ${reason}` : `第 ${d.revision} 版计划`
})

function isExpanded(stage: string): boolean {
  return expanded.value[stage] === true
}

function toggleStage(stage: string): void {
  expanded.value = { ...expanded.value, [stage]: !isExpanded(stage) }
}

async function loadSummaries(): Promise<void> {
  try {
    const res = await store.refreshPlanSummaries(props.goalId)
    summaries.value = res.items ?? []
  } catch {
    // 摘要失败不阻塞明细展示（下方有兜底提示）
    summaries.value = []
  }
}

async function loadDetail(planId: string): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    detail.value = await store.refreshPlanDetail(props.goalId, planId)
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : '计划明细加载失败'
  } finally {
    loading.value = false
  }
}

/** 默认查看最新一版；没有计划时不加载 */
async function loadInitial(): Promise<void> {
  await loadSummaries()
  const preferred = latestPlan.value?.plan_id ?? summaries.value[0]?.plan_id
  if (preferred) await loadDetail(preferred)
}

onMounted(() => {
  void loadInitial()
})

// 目标推进产生新版本时，摘要与明细同步更新到最新一版
watch(
  () => latestPlan.value?.plan_id,
  (planId, before) => {
    if (!planId || planId === before) return
    void loadSummaries()
    void loadDetail(planId)
  },
)

/** 重试：仅当前版本可用；后端 409 时展示其真实原因 */
async function onRetry(step: AgentPlanStep): Promise<void> {
  retryingStepId.value = step.id
  retryError.value = ''
  const ok = await store.retryStep(props.goalId, step.id)
  if (!ok) {
    retryError.value = store.errorOf(`goal:${props.goalId}`) ?? '重试失败，请稍后再试'
  } else if (detail.value) {
    await loadDetail(detail.value.plan_id)
  }
  retryingStepId.value = null
}
</script>

<template>
  <section class="plan-steps" :class="{ 'is-compact': compact }" aria-label="计划步骤">
    <header class="plan-steps-head">
      <div class="plan-steps-title-row">
        <span class="plan-steps-title">{{ revisionLabel || '计划步骤' }}</span>
        <span v-if="isHistory" class="history-badge">已被替换 · 只读</span>
      </div>
      <NSelect
        v-if="planOptions.length > 1"
        class="plan-steps-select"
        size="small"
        :value="selectedPlanId"
        :options="planOptions"
        placeholder="选择计划版本"
        @update:value="(v: string) => (selectedPlanId = v)"
      />
    </header>

    <p v-if="loading" class="plan-steps-note">正在加载计划明细…</p>
    <p v-else-if="loadError" class="plan-steps-error">{{ loadError }}</p>
    <p v-else-if="steps.length === 0" class="plan-steps-note">暂无计划步骤</p>

    <div v-else class="plan-steps-groups">
      <div v-for="group in groups" :key="group.stage || 'other'" class="plan-group">
        <button
          type="button"
          class="plan-group-head"
          :aria-expanded="isExpanded(group.stage)"
          @click="toggleStage(group.stage)"
        >
          <span class="plan-group-name">{{ group.label }}</span>
          <span class="plan-group-stats">已完成 {{ group.finished }} / {{ group.total }}</span>
          <span v-if="group.total > GROUP_FOLD_THRESHOLD" class="plan-group-toggle">
            {{ isExpanded(group.stage) ? '收起' : `展开全部（${group.total} 条）` }}
          </span>
        </button>

        <p
          v-if="!isExpanded(group.stage) && group.total > GROUP_FOLD_THRESHOLD && group.unfinished === 0"
          class="plan-group-note"
        >
          该阶段 {{ group.total }} 条已全部完成
        </p>

        <!-- 单组超过 100 条且已展开：使用虚拟列表，避免一次渲染上百个节点 -->
        <NVirtualList
          v-if="isExpanded(group.stage) && group.steps.length > 100"
          class="plan-group-virtual"
          :items="group.steps"
          :item-size="84"
          key-field="id"
        >
          <template #default="{ item }">
            <PlanStepRow
              :step="item as AgentPlanStep"
              :retrying="retryingStepId === (item as AgentPlanStep).id"
              @retry="onRetry"
            />
          </template>
        </NVirtualList>

        <div v-else class="plan-group-list">
          <PlanStepRow
            v-for="step in visibleStepsOfGroup(group, isExpanded(group.stage))"
            :key="step.id"
            :step="step"
            :retrying="retryingStepId === step.id"
            @retry="onRetry"
          />
        </div>
      </div>
    </div>

    <p v-if="retryError" class="plan-steps-error">{{ retryError }}</p>
    <p v-if="isHistory" class="plan-steps-note">
      历史版本仅供对照，重试与操作请在最新一版计划中进行。
    </p>
  </section>
</template>

<style scoped>
.plan-steps {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-panel);
}
.plan-steps-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.plan-steps-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.plan-steps-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.history-badge {
  font-size: 11px;
  padding: 2px 6px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border-strong);
  color: var(--text-tertiary);
}
.plan-steps-select {
  min-width: 160px;
}
.plan-steps-note {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
}
.plan-steps-error {
  margin: 0;
  font-size: 12px;
  color: var(--state-danger);
}
.plan-steps-groups {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.plan-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.plan-group-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  border: none;
  background: transparent;
  color: var(--text-primary);
  cursor: pointer;
  text-align: left;
  flex-wrap: wrap;
}
.plan-group-head:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
}
.plan-group-name {
  font-size: 12px;
  font-weight: 600;
}
.plan-group-stats {
  font-size: 11px;
  color: var(--text-tertiary);
}
.plan-group-toggle {
  font-size: 11px;
  color: var(--brand-primary);
}
.plan-group-note {
  margin: 0;
  font-size: 11px;
  color: var(--text-tertiary);
}
.plan-group-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.plan-group-virtual {
  height: 420px;
}
@media (max-width: 480px) {
  .plan-steps {
    padding: 10px;
  }
  .plan-steps-select {
    width: 100%;
  }
}
</style>
