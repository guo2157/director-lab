<script setup lang="ts">
/**
 * 历史目标抽屉（Agent Runtime Phase E · E6）
 *
 * 数据来源：
 * - 列表：GET /agent/{session_id}/goals（分页，随会话隔离）
 * - 明细：GET /agent/goals/{goal_id}（写入 store 后由 PlanSteps 只读渲染）
 *
 * 展示约束：
 * - 状态文案始终带中文，不只靠颜色
 * - superseded / cancelled 只读；paused 等可恢复状态提供「继续」
 * - 不推断任何进度，全部来自接口
 */
import { computed, ref, watch } from 'vue'
import { NButton, NDrawer, NDrawerContent, NIcon, NSpin, NTag } from 'naive-ui'
import { RefreshOutline, TimeOutline } from '@vicons/ionicons5'
import { useAgentGoalStore } from '@/stores/agentGoal'
import type { GoalHistoryItem } from '@/api/agentGoal'
import { fmtTime } from '@/components/director/helpers'
import { lifecycleView } from './agentStatus'
import PlanSteps from './PlanSteps.vue'

const props = defineProps<{
  show: boolean
  sessionId: string | null
}>()
const emit = defineEmits<{
  (e: 'update:show', v: boolean): void
  (e: 'continue', goalId: string): void
}>()

const store = useAgentGoalStore()
const items = ref<GoalHistoryItem[]>([])
const total = ref(0)
const page = ref(1)
const PAGE_SIZE = 20
const loading = ref(false)
const error = ref('')
const selectedId = ref<string | null>(null)
const detailLoading = ref(false)

const selected = computed(() => items.value.find((i) => i.goal_id === selectedId.value) ?? null)
const hasMore = computed(() => items.value.length < total.value)

async function load(p = 1): Promise<void> {
  if (!props.sessionId) return
  loading.value = true
  error.value = ''
  try {
    const res = await store.refreshHistory(props.sessionId, p, PAGE_SIZE)
    items.value = p === 1 ? res.items : [...items.value, ...res.items]
    total.value = res.total
    page.value = res.page
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

async function selectGoal(gid: string): Promise<void> {
  selectedId.value = gid
  detailLoading.value = true
  try {
    await store.refreshGoal(gid)
  } catch {
    // 明细失败不阻断列表，由 PlanSteps 空态兜底
  } finally {
    detailLoading.value = false
  }
}

/** 可恢复条件：goal.status 仍为 active 且 lifecycle 属可恢复集合 */
function canContinue(i: GoalHistoryItem): boolean {
  if (i.status !== 'active') return false
  return ['paused', 'waiting_user', 'partially_completed', 'failed'].includes(
    i.lifecycle_state ?? '',
  )
}

/** superseded 记在 goal.status 上而非 lifecycle，单独标注 */
function statusOf(i: GoalHistoryItem): { label: string; tagClass: string } {
  if (i.status === 'superseded') return { label: '已被替代', tagClass: 'is-stale' }
  const v = lifecycleView(i.lifecycle_state)
  return { label: v.label, tagClass: v.tagClass }
}

const detailStatus = computed(() =>
  selectedId.value ? (store.goalStatusForId(selectedId.value) ?? null) : null,
)
const logSummary = computed(() => (detailStatus.value?.execution_logs ?? []).slice(0, 5))

watch(
  () => props.show,
  (v) => {
    if (!v) return
    items.value = []
    selectedId.value = null
    total.value = 0
    void load(1)
  },
)
</script>

<template>
  <NDrawer
    :show="show"
    :width="'min(560px, 100vw)'"
    placement="right"
    @update:show="(v: boolean) => emit('update:show', v)"
  >
    <NDrawerContent title="历史目标" closable>
      <div v-if="!sessionId" class="gh-empty">先选择一个会话</div>
      <template v-else>
        <div v-if="error" class="gh-error">
          <span>加载失败：{{ error }}</span>
          <NButton size="tiny" secondary @click="load(1)">重试</NButton>
        </div>
        <div v-else-if="loading && !items.length" class="gh-loading">
          <NSpin size="small" /><span>正在加载历史目标…</span>
        </div>
        <div v-else-if="!items.length" class="gh-empty">该会话还没有历史目标</div>
        <template v-else>
          <ul class="gh-list">
            <li
              v-for="i in items"
              :key="i.goal_id"
              class="gh-item"
              :class="{ active: i.goal_id === selectedId }"
            >
              <button type="button" class="gh-item-main" @click="selectGoal(i.goal_id)">
                <span class="gh-desc" :title="i.description">{{ i.description }}</span>
                <span class="gh-meta">
                  <span class="status-tag" :class="statusOf(i).tagClass">{{ statusOf(i).label }}</span>
                  <span v-if="i.plan_count" class="gh-plans">计划 {{ i.plan_count }} 版</span>
                  <span class="gh-time">
                    <NIcon :component="TimeOutline" :size="12" />
                    {{ fmtTime(i.created_at) }}
                    <template v-if="i.updated_at && i.updated_at !== i.created_at">
                      → {{ fmtTime(i.updated_at) }}
                    </template>
                  </span>
                </span>
              </button>
              <NButton
                v-if="canContinue(i)"
                size="tiny"
                secondary
                type="primary"
                @click="emit('continue', i.goal_id)"
              >
                继续
              </NButton>
              <NTag v-else-if="i.status !== 'active'" size="small" :bordered="false">只读</NTag>
            </li>
          </ul>
          <div v-if="hasMore" class="gh-more">
            <NButton size="small" secondary :loading="loading" @click="load(page + 1)">
              <template #icon><NIcon :component="RefreshOutline" /></template>
              加载更多（{{ items.length }} / {{ total }}）
            </NButton>
          </div>
          <!-- 选中目标的最终计划（只读）与执行日志摘要 -->
          <section v-if="selected" class="gh-detail">
            <h4 class="gh-detail-title">最终计划</h4>
            <NSpin v-if="detailLoading" size="small" />
            <PlanSteps v-else :goal-id="selected.goal_id" />
            <h4 class="gh-detail-title">执行日志摘要</h4>
            <p v-if="!logSummary.length" class="gh-empty-inline">暂无执行日志</p>
            <ul v-else class="gh-logs">
              <li v-for="log in logSummary" :key="log.id" class="gh-log">
                <span class="gh-log-tool">{{ log.tool_name || '未知工具' }}</span>
                <span class="gh-log-status">{{ log.status || '状态未知' }}</span>
                <span v-if="log.error_message" class="gh-log-error">{{ log.error_message }}</span>
                <span class="gh-log-time">{{ fmtTime(log.created_at) }}</span>
              </li>
            </ul>
          </section>
        </template>
      </template>
    </NDrawerContent>
  </NDrawer>
</template>

<style scoped>
.gh-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.gh-item {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
}
.gh-item.active {
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.gh-item-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
  background: none;
  border: none;
  padding: 0;
  text-align: left;
  cursor: pointer;
  color: inherit;
  font: inherit;
}
.gh-item-main:focus-visible {
  outline: 2px solid var(--brand-line);
  outline-offset: 2px;
}
.gh-desc {
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.gh-meta {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-tertiary);
}
.gh-time {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.gh-detail {
  margin-top: var(--sp-3);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
.gh-detail-title {
  margin: var(--sp-2) 0;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.gh-logs {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.gh-log {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-tertiary);
}
.gh-log-error {
  color: var(--danger-text);
}
.gh-loading {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 12px;
  color: var(--text-tertiary);
}
.gh-error {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 12px;
  color: var(--danger-text);
}
.gh-empty,
.gh-empty-inline {
  font-size: 12px;
  color: var(--text-tertiary);
  margin: var(--sp-2) 0;
}
.gh-more {
  margin-top: var(--sp-2);
  display: flex;
  justify-content: center;
}
</style>
