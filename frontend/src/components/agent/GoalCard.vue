<script setup lang="ts">
/**
 * 目标卡片（Agent Runtime Phase E · E2）
 *
 * 数据只来自 agentGoal store（后端 get_goal_status_by_id 载荷），
 * 事件仅作为刷新信号，本组件不推断任何进度。
 *
 * 展示约束：
 * - 状态文案始终带中文，不只靠颜色区分
 * - 终态不显示控制按钮
 * - 预算按「用量 / 上限」如实展示，接近上限（≥80%）加警示文案
 * - 颜色只用 global.css 令牌，禁止硬编码
 */
import { computed, ref } from 'vue'
import { NButton, NIcon, NInputNumber, NTooltip } from 'naive-ui'
import {
  OptionsOutline,
  PauseOutline,
  PlayOutline,
  StopOutline,
} from '@vicons/ionicons5'
import { useAgentGoalStore } from '@/stores/agentGoal'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useRouter } from 'vue-router'
import { navigateWorkspace } from '@/services/workspaceNavigation'
import { goalActions, lifecycleView } from './agentStatus'

const props = defineProps<{
  /** 目标 ID：所有数据从 store 按 goal_id 读取 */
  goalId: string
  /** 紧凑模式（侧边面板使用） */
  compact?: boolean
  /** 跨项目时展示所属项目名 */
  projectLabel?: string | null
}>()

const store = useAgentGoalStore()

const status = computed(() => store.goalStatusForId(props.goalId) ?? null)
const goal = computed(() => status.value?.goal ?? null)
const view = computed(() => lifecycleView(goal.value?.lifecycle_state))
const router = useRouter()
/** 项目名可点击：经 workspaceNavigation 统一白名单跳转（与 Agent 导航同一套校验） */
async function openProject() {
  const projectId = goal.value?.project_id
  if (!projectId) return
  await navigateWorkspace(router, { page: 'script', projectId, reason: '从目标卡片进入项目' })
}
const loopStatus = computed(() => status.value?.loop_status ?? 'unknown')
/** 控制按钮可见性：按 lifecycle 决定，判断逻辑抽到 agentStatus.goalActions（可单测） */
const actions = computed(() => goalActions(goal.value?.lifecycle_state, goal.value?.status ?? null))
const isTerminal = computed(() => view.value.isTerminal || goal.value?.status === 'superseded')

/** 等待项计数（approvals/jobs/user/reviews） */
const waiting = computed(
  () => status.value?.waiting ?? { approvals: [], jobs: [], user: [], reviews: [] },
)
const waitingCount = computed(
  () =>
    waiting.value.approvals.length +
    waiting.value.jobs.length +
    waiting.value.user.length +
    waiting.value.reviews.length,
)

/** 预算项展示：用量 / 上限，如实计数，不算百分比 */
interface BudgetLine {
  key: string
  label: string
  used: number
  limit: number
  warn: boolean
}

const budgetLines = computed<BudgetLine[]>(() => {
  const budget = status.value?.budget
  if (!budget) return []
  const defs: Array<{ key: string; label: string; usedKey: keyof typeof budget.usage; limitKey: keyof typeof budget.limits }> = [
    { key: 'jobs', label: '生成任务', usedKey: 'jobs_created', limitKey: 'max_jobs' },
    { key: 'steps', label: '计划步骤', usedKey: 'steps_executed', limitKey: 'max_steps' },
    { key: 'llm', label: '模型调用', usedKey: 'llm_calls', limitKey: 'max_llm_calls' },
  ]
  return defs.map((d) => {
    const used = Number(budget.usage[d.usedKey] ?? 0)
    const limit = Number(budget.limits[d.limitKey] ?? 0)
    const warn = limit > 0 && used / limit >= 0.8
    return { key: d.key, label: d.label, used, limit, warn }
  })
})

/** 预算等待态：waiting_user 且 error_code=budget_exceeded，可在此直接提高上限 */
const budgetBlocked = computed(() =>
  waiting.value.user.some((u) => u.error_code === 'budget_exceeded'),
)

/** 首个等待项的错误提示（用于说明为什么停下） */
const waitingHint = computed(() => {
  const first = waiting.value.user[0]
  if (!first) return null
  return first.message || null
})

const showBudgetForm = ref(false)
const budgetMaxJobs = ref<number | null>(null)
const budgetMaxSteps = ref<number | null>(null)
const budgetMaxLlm = ref<number | null>(null)
const actionError = computed(() => store.errorOf(`goal:${props.goalId}`) ?? null)

function openBudgetForm() {
  const budget = status.value?.budget
  budgetMaxJobs.value = budget ? budget.limits.max_jobs + 20 : null
  budgetMaxSteps.value = budget ? budget.limits.max_steps + 20 : null
  budgetMaxLlm.value = budget ? budget.limits.max_llm_calls + 40 : null
  showBudgetForm.value = true
}

async function submitBudget() {
  const body: Record<string, number> = {}
  if (budgetMaxJobs.value != null) body.max_jobs = budgetMaxJobs.value
  if (budgetMaxSteps.value != null) body.max_steps = budgetMaxSteps.value
  if (budgetMaxLlm.value != null) body.max_llm_calls = budgetMaxLlm.value
  if (Object.keys(body).length === 0) return
  const ok = await store.updateBudget(props.goalId, body)
  if (ok) {
    showBudgetForm.value = false
  }
}

async function onPause() {
  await store.pause(props.goalId)
}

async function onResume() {
  await store.resume(props.goalId)
}

/**
 * 取消目标：先填原因（可选），再用全局确认框二次确认。
 * 确认框如实说明影响：在途生成任务会被取消，已完成的结果保留。
 */
const confirmDialog = useConfirmDialog()
const showCancelForm = ref(false)
const cancelReason = ref('')
function openCancelForm() {
  cancelReason.value = ''
  showCancelForm.value = true
}
function submitCancel() {
  const reason = cancelReason.value.trim()
  confirmDialog({
    title: '取消当前目标',
    message: '正在生成的任务会被取消，已完成的结果会保留。',
    impact: ['在途生成任务会被取消', '待审批的请求会一并作废', '已完成的结果与执行记录保留'],
    confirmText: '取消目标',
    cancelText: '再想想',
    danger: true,
    onConfirm: async () => {
      const ok = await store.cancel(props.goalId, reason || undefined)
      if (ok) showCancelForm.value = false
    },
  })
}

/* 调整目标：只允许调整 stage / scope / stop_before（后端 GoalSpec 校验） */
const STAGE_OPTIONS = [
  { key: 'parse', label: '剧本解析' },
  { key: 'parse_confirm', label: '确认解析' },
  { key: 'assets', label: '资产' },
  { key: 'keyframes', label: '分镜图' },
  { key: 'clips', label: '分镜视频' },
  { key: 'compose', label: '合成' },
  { key: 'export', label: '导出' },
]

const showSpecForm = ref(false)
const specStage = ref<string | null>(null)
const specScope = ref('')

function openSpecForm() {
  specStage.value = null
  specScope.value = ''
  showSpecForm.value = true
}

async function submitSpec() {
  const body: { target_stage?: string; scope?: string } = {}
  if (specStage.value) body.target_stage = specStage.value
  if (specScope.value.trim()) body.scope = specScope.value.trim()
  if (Object.keys(body).length === 0) return
  const ok = await store.updateSpec(props.goalId, body)
  if (ok) {
    showSpecForm.value = false
  }
}
</script>

<template>
  <section class="goal-card" :class="{ 'is-compact': compact }" aria-label="当前目标" :aria-busy="!status">
    <header class="goal-card-head">
      <div class="goal-card-title-row">
        <span class="goal-card-title" :title="goal?.description">
          {{ goal?.description || '暂无目标描述' }}
        </span>
        <!-- 只播报生命周期变化：状态文案始终带中文，不依赖颜色 -->
        <span role="status" aria-live="polite" class="status-tag" :class="view.tagClass">{{ view.label }}</span>
      </div>
      <div class="goal-card-meta">
        <NButton
          v-if="projectLabel && goal?.project_id"
          size="tiny"
          quaternary
          @click="openProject"
        >
          项目：{{ projectLabel }}
        </NButton>
        <span v-else-if="projectLabel" class="goal-card-meta-item">项目：{{ projectLabel }}</span>
        <span class="goal-card-meta-item">进度状态：{{ loopStatus }}</span>
        <span v-if="waitingCount > 0" class="goal-card-meta-item is-waiting">
          待处理 {{ waitingCount }} 项
        </span>
      </div>
    </header>

    <p v-if="waitingHint" class="goal-card-hint">{{ waitingHint }}</p>

    <!-- 预算用量：如实展示 用量 / 上限 -->
    <div v-if="budgetLines.length" class="goal-card-budget">
      <div
        v-for="line in budgetLines"
        :key="line.key"
        class="goal-budget-line"
        :class="{ 'is-warn': line.warn }"
      >
        <span class="goal-budget-label">{{ line.label }}</span>
        <span class="goal-budget-value">{{ line.used }} / {{ line.limit }}</span>
        <span v-if="line.warn" class="goal-budget-warn">接近上限</span>
      </div>
    </div>

    <!-- 等待项摘要 -->
    <div v-if="waitingCount > 0" class="goal-card-waiting">
      <span v-if="waiting.approvals.length" class="goal-waiting-item">
        待审批 {{ waiting.approvals.length }}
      </span>
      <span v-if="waiting.jobs.length" class="goal-waiting-item">
        进行中任务 {{ waiting.jobs.length }}
      </span>
      <span v-if="waiting.user.length" class="goal-waiting-item">
        需要你处理 {{ waiting.user.length }}
      </span>
      <span v-if="waiting.reviews.length" class="goal-waiting-item">
        待审核阶段 {{ waiting.reviews.length }}
      </span>
    </div>

    <!-- 预算等待：直接提高上限 -->
    <div v-if="budgetBlocked" class="goal-card-budget-form">
      <NButton v-if="!showBudgetForm" size="small" secondary @click="openBudgetForm">
        提高预算上限
      </NButton>
      <template v-else>
        <div class="goal-form-row">
          <label class="goal-form-label" for="budget-jobs">生成任务上限</label>
          <NInputNumber id="budget-jobs" v-model:value="budgetMaxJobs" :min="1" size="small" />
        </div>
        <div class="goal-form-row">
          <label class="goal-form-label" for="budget-steps">计划步骤上限</label>
          <NInputNumber id="budget-steps" v-model:value="budgetMaxSteps" :min="1" size="small" />
        </div>
        <div class="goal-form-row">
          <label class="goal-form-label" for="budget-llm">模型调用上限</label>
          <NInputNumber id="budget-llm" v-model:value="budgetMaxLlm" :min="1" size="small" />
        </div>
        <div class="goal-form-actions">
          <NButton size="small" type="primary" @click="submitBudget">确认提高</NButton>
          <NButton size="small" quaternary @click="showBudgetForm = false">取消</NButton>
        </div>
      </template>
    </div>

    <!-- 控制按钮：终态不显示 -->
    <footer v-if="!isTerminal" class="goal-card-actions">
      <NButton v-if="actions.canResume" size="small" secondary @click="onResume">
        <template #icon><n-icon :component="PlayOutline" /></template>
        继续
      </NButton>
      <NButton v-else-if="actions.canPause" size="small" secondary @click="onPause">
        <template #icon><n-icon :component="PauseOutline" /></template>
        暂停
      </NButton>
      <NButton v-if="actions.canCancel" size="small" secondary @click="openCancelForm">
        <template #icon><n-icon :component="StopOutline" /></template>
        取消
      </NButton>
      <NTooltip v-if="actions.canAdjustSpec" trigger="hover">
        <template #trigger>
          <NButton size="small" secondary @click="openSpecForm">
            <template #icon><n-icon :component="OptionsOutline" /></template>
            调整目标
          </NButton>
        </template>
        计划步骤由系统按状态生成，这里只调整目标阶段与范围
      </NTooltip>
    </footer>
    <!-- 取消目标：先填原因，再二次确认 -->
    <div v-if="showCancelForm" class="goal-card-spec-form">
      <div class="goal-form-row">
        <label class="goal-form-label" for="cancel-reason">取消原因（可选）</label>
        <input
          id="cancel-reason"
          v-model="cancelReason"
          class="goal-input"
          type="text"
          maxlength="200"
          placeholder="例如：先去做别的项目"
        />
      </div>
      <p class="goal-form-note">正在生成的任务会被取消，已完成的结果会保留。</p>
      <div class="goal-form-actions">
        <NButton size="small" type="error" secondary @click="submitCancel">确认取消目标</NButton>
        <NButton size="small" quaternary @click="showCancelForm = false">返回</NButton>
      </div>
    </div>

    <!-- 调整目标表单 -->
    <div v-if="showSpecForm" class="goal-card-spec-form">
      <div class="goal-form-row">
        <label class="goal-form-label" for="spec-stage">目标阶段</label>
        <select id="spec-stage" v-model="specStage" class="goal-select">
          <option :value="null">不修改</option>
          <option v-for="opt in STAGE_OPTIONS" :key="opt.key" :value="opt.key">{{ opt.label }}</option>
        </select>
      </div>
      <div class="goal-form-row">
        <label class="goal-form-label" for="spec-scope">阶段范围</label>
        <input
          id="spec-scope"
          v-model="specScope"
          class="goal-input"
          type="text"
          placeholder="例如 第二集（留空表示不修改）"
        />
      </div>
      <div class="goal-form-actions">
        <NButton size="small" type="primary" @click="submitSpec">提交调整</NButton>
        <NButton size="small" quaternary @click="showSpecForm = false">取消</NButton>
      </div>
      <p class="goal-form-note">调整可能导致旧目标被替代，历史计划仍可查看。</p>
    </div>

    <p v-if="actionError" class="goal-card-error">{{ actionError }}</p>
  </section>
</template>

<style scoped>
.goal-card {
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-panel);
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  font-size: 13px;
  color: var(--text-primary);
  min-width: 0;
}
.goal-card.is-compact {
  padding: 8px;
  gap: 6px;
  font-size: 12px;
}
.goal-card-head {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.goal-card-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.goal-card-title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
  color: var(--text-primary);
}
.goal-card-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  color: var(--text-tertiary);
  font-size: 12px;
}
.goal-card-meta-item.is-waiting {
  color: var(--state-warning);
}
.goal-card-hint {
  margin: 0;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  color: var(--text-secondary);
  font-size: 12px;
  word-break: break-all;
}
.goal-card-budget {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.goal-budget-line {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--text-secondary);
}
.goal-budget-label {
  min-width: 72px;
  color: var(--text-tertiary);
}
.goal-budget-value {
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
}
.goal-budget-warn {
  color: var(--state-warning);
}
.goal-budget-line.is-warn .goal-budget-value {
  color: var(--state-warning);
}
.goal-card-waiting {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.goal-waiting-item {
  padding: 2px 8px;
  border-radius: var(--radius-pill);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  font-size: 12px;
}
.goal-card-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.goal-card-actions :deep(.n-button) {
  min-height: 28px;
  min-width: 28px;
}
.goal-card-budget-form,
.goal-card-spec-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.goal-form-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.goal-form-label {
  min-width: 96px;
  color: var(--text-tertiary);
  font-size: 12px;
}
.goal-form-actions {
  display: flex;
  gap: 8px;
}
.goal-form-actions :deep(.n-button) {
  min-height: 28px;
}
.goal-form-note {
  margin: 0;
  color: var(--text-tertiary);
  font-size: 12px;
}
.goal-select,
.goal-input {
  min-height: 28px;
  padding: 4px 8px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-size: 12px;
}
.goal-select:focus-visible,
.goal-input:focus-visible {
  outline: 2px solid var(--brand-primary);
  outline-offset: 1px;
}
.goal-card-error {
  margin: 0;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--danger-soft);
  color: var(--state-danger);
  font-size: 12px;
}

@media (max-width: 768px) {
  .goal-card {
    padding: 10px;
  }
  .goal-card-meta {
    gap: 6px;
  }
  .goal-budget-label,
  .goal-form-label {
    min-width: 0;
  }
}

@media (max-width: 480px) {
  .goal-card-actions {
    flex-direction: column;
    align-items: stretch;
  }
  .goal-form-row {
    flex-direction: column;
    align-items: stretch;
  }
}
</style>
