<script setup lang="ts">
/**
 * 等待入口面板（Agent Runtime Phase E · E4）
 *
 * 数据来源：目标状态接口的 waiting 字段（approvals / jobs / user / reviews）。
 * 只有存在等待项时才渲染，放在 GoalCard 下方。
 *
 * 硬性约束：
 * - 审批复用现有接口（resolveApproval），Runtime 绑定的审批只给「批准 / 拒绝」，
 *   批准后由 Runtime 自动执行，不提供「执行」。
 * - 所有操作完成后只调用 store 刷新目标状态，不在前端自行修改步骤状态。
 * - 文案如实：不自造进度，错误说明取自 errorView 数据表。
 */
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { NButton } from 'naive-ui'
import { resolveApproval } from '@/api/agent'
import type { WaitingUser } from '@/api/agentGoal'
import { useAgentGoalStore } from '@/stores/agentGoal'
import { navigateWorkspace } from '@/services/workspaceNavigation'
import { errorView } from './agentStatus'
import GoalBudgetForm from './GoalBudgetForm.vue'

const props = defineProps<{
  goalId: string
}>()

const router = useRouter()
const store = useAgentGoalStore()

const status = computed(() => store.goalStatusForId(props.goalId) ?? null)
const goal = computed(() => status.value?.goal ?? null)
const waiting = computed(
  () => status.value?.waiting ?? { approvals: [], jobs: [], user: [], reviews: [] },
)
const sessionId = computed(() => goal.value?.session_id ?? '')
const projectId = computed(() => goal.value?.project_id ?? null)

const hasWaiting = computed(
  () =>
    waiting.value.approvals.length +
      waiting.value.jobs.length +
      waiting.value.user.length +
      waiting.value.reviews.length >
    0,
)

/* ── 审批 ── */
const busyConfirmationId = ref<string | null>(null)
const batchBusy = ref(false)
const batchDone = ref(0)
const batchTotal = ref(0)
const batchFailed = ref<string[]>([])
const actionError = ref('')

async function decide(confirmationId: string, approve: boolean): Promise<void> {
  if (!sessionId.value) {
    actionError.value = '缺少会话信息，无法提交审批'
    return
  }
  busyConfirmationId.value = confirmationId
  actionError.value = ''
  try {
    await resolveApproval(sessionId.value, confirmationId, { approve })
  } catch (e) {
    actionError.value = e instanceof Error ? e.message : '审批提交失败'
  } finally {
    busyConfirmationId.value = null
    // 无论成功与否都以服务端状态为准
    await store.refreshGoal(props.goalId)
  }
}

/** 全部批准：逐条调用现有接口，如实显示进度与失败项（不新增批量接口） */
async function approveAll(): Promise<void> {
  const ids = waiting.value.approvals.map((a) => a.confirmation_id)
  if (!ids.length || !sessionId.value) return
  batchBusy.value = true
  actionError.value = ''
  batchDone.value = 0
  batchTotal.value = ids.length
  batchFailed.value = []
  for (const id of ids) {
    try {
      await resolveApproval(sessionId.value, id, { approve: true })
      batchDone.value += 1
    } catch (e) {
      const reason = e instanceof Error ? e.message : '提交失败'
      batchFailed.value.push(`${id.slice(0, 8)}…：${reason}`)
    }
  }
  batchBusy.value = false
  await store.refreshGoal(props.goalId)
}

/* ── 需要你处理 ── */
const budgetFormRef = ref<{ open: () => void; close: () => void } | null>(null)

function actionOf(entry: WaitingUser): string {
  return errorView(entry.error_code, null).action
}

function textOf(entry: WaitingUser): string {
  return entry.message || errorView(entry.error_code, null).message
}

function goPage(page: string, reason: string): void {
  if (!projectId.value) return
  void navigateWorkspace(router, { page, projectId: projectId.value, reason })
}

/** 审核类错误码指向分镜图页，其余指向资产库 */
function goReviewByCode(errorCode: string): void {
  const isKeyframe = errorCode.includes('keyframe')
  goPage(isKeyframe ? 'storyboard-images' : 'assets', '从等待项进入审核')
}

/* ── 待审核 ── */
interface ReviewStageGroup {
  stage: string
  label: string
  count: number
  page: string
}

const reviewGroups = computed<ReviewStageGroup[]>(() => {
  const counts = new Map<string, number>()
  for (const r of waiting.value.reviews) {
    counts.set(r.stage, (counts.get(r.stage) ?? 0) + 1)
  }
  const groups: ReviewStageGroup[] = []
  for (const [stage, count] of counts) {
    const isKeyframe = stage === 'keyframes' || stage.includes('keyframe')
    groups.push({
      stage,
      label: isKeyframe ? '分镜图' : '资产',
      count,
      page: isKeyframe ? 'storyboard-images' : 'assets',
    })
  }
  return groups
})
</script>

<template>
  <section v-if="hasWaiting" class="goal-waiting" aria-label="当前等待项">
    <h3 class="goal-waiting-title">现在需要你做什么</h3>

    <!-- 1. 审批 -->
    <div v-if="waiting.approvals.length" class="waiting-block">
      <div class="waiting-block-head">
        <span class="waiting-block-name">待审批 {{ waiting.approvals.length }} 项</span>
        <NButton
          v-if="waiting.approvals.length > 1"
          size="tiny"
          secondary
          :loading="batchBusy"
          @click="approveAll"
        >
          全部批准
        </NButton>
      </div>
      <p v-if="batchTotal > 0" class="waiting-note">
        已批准 {{ batchDone }} / {{ batchTotal }}
        <span v-if="batchFailed.length">，失败 {{ batchFailed.length }} 项</span>
      </p>
      <ul v-if="batchFailed.length" class="waiting-failed">
        <li v-for="item in batchFailed" :key="item">{{ item }}</li>
      </ul>
      <div v-for="a in waiting.approvals" :key="a.confirmation_id" class="waiting-item">
        <span class="waiting-item-name">{{ a.title || a.tool_name }}</span>
        <span class="waiting-hint">批准后 Agent 会自动执行</span>
        <div class="waiting-actions">
          <NButton
            size="tiny"
            type="primary"
            :loading="busyConfirmationId === a.confirmation_id"
            @click="decide(a.confirmation_id, true)"
          >
            批准
          </NButton>
          <NButton
            size="tiny"
            :loading="busyConfirmationId === a.confirmation_id"
            @click="decide(a.confirmation_id, false)"
          >
            拒绝
          </NButton>
        </div>
      </div>
    </div>

    <!-- 2. 生成任务 -->
    <div v-if="waiting.jobs.length" class="waiting-block">
      <span class="waiting-block-name">进行中的生成任务 {{ waiting.jobs.length }} 个</span>
      <p class="waiting-note">任务进度在产出它的页面内展示，可前往查看</p>
      <div class="waiting-actions">
        <NButton size="tiny" secondary @click="goPage('storyboard-images', '查看生成任务进度')">
          去分镜图页
        </NButton>
        <NButton size="tiny" secondary @click="goPage('assets', '查看生成任务进度')">
          去资产库
        </NButton>
      </div>
    </div>

    <!-- 3. 需要你处理 -->
    <div v-if="waiting.user.length" class="waiting-block">
      <span class="waiting-block-name">需要你处理 {{ waiting.user.length }} 项</span>
      <div v-for="u in waiting.user" :key="u.step_id" class="waiting-item is-column">
        <p class="waiting-item-name">{{ textOf(u) }}</p>
        <div class="waiting-actions">
          <template v-if="actionOf(u) === 'keep_or_regenerate'">
            <NButton size="tiny" secondary @click="goReviewByCode(u.error_code)">
              保留并重新审核
            </NButton>
            <span class="waiting-hint">如需重新生成，请在对话中告诉 Agent 具体镜头</span>
          </template>
          <NButton
            v-else-if="actionOf(u) === 'go_script'"
            size="tiny"
            secondary
            @click="goPage('script', '补齐前置内容')"
          >
            去剧本页补齐
          </NButton>
          <NButton
            v-else-if="actionOf(u) === 'raise_budget'"
            size="tiny"
            secondary
            @click="budgetFormRef?.open()"
          >
            提高预算上限
          </NButton>
          <NButton
            v-else-if="actionOf(u) === 'review'"
            size="tiny"
            secondary
            @click="goReviewByCode(u.error_code)"
          >
            去完成审核
          </NButton>
          <span v-else-if="actionOf(u) === 'retry'" class="waiting-hint">
            可在计划步骤中重试该步骤
          </span>
          <span v-else class="waiting-hint">在对话中告诉 Agent 怎么处理</span>
        </div>
      </div>
      <GoalBudgetForm ref="budgetFormRef" :goal-id="goalId" />
    </div>

    <!-- 4. 待审核 -->
    <div v-if="waiting.reviews.length" class="waiting-block">
      <span class="waiting-block-name">待审核 {{ waiting.reviews.length }} 项</span>
      <div v-for="g in reviewGroups" :key="g.stage" class="waiting-item">
        <span class="waiting-item-name">
          {{ g.label }} {{ g.count }} {{ g.page === 'assets' ? '项' : '张' }}
        </span>
        <div class="waiting-actions">
          <NButton size="tiny" secondary @click="goPage(g.page, '去完成审核')">
            去{{ g.label }}审核
          </NButton>
        </div>
      </div>
    </div>

    <p v-if="actionError" class="waiting-error">{{ actionError }}</p>
  </section>
</template>

<style scoped>
.goal-waiting {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-panel);
}
.goal-waiting-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.waiting-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.waiting-block-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.waiting-block-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.waiting-note {
  margin: 0;
  font-size: 11px;
  color: var(--text-secondary);
}
.waiting-failed {
  margin: 0;
  padding-left: 16px;
  font-size: 11px;
  color: var(--state-danger);
}
.waiting-item {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 6px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.waiting-item.is-column {
  flex-direction: column;
  align-items: flex-start;
}
.waiting-item-name {
  margin: 0;
  flex: 1;
  min-width: 120px;
  font-size: 12px;
  color: var(--text-primary);
  word-break: break-word;
}
.waiting-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.waiting-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.waiting-error {
  margin: 0;
  font-size: 11px;
  color: var(--state-danger);
}
@media (max-width: 480px) {
  .goal-waiting {
    padding: 10px;
  }
  .waiting-item {
    align-items: flex-start;
  }
}
</style>
