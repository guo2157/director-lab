<script setup lang="ts">
import { computed } from 'vue'
import { NButton } from 'naive-ui'
import { useAgentGoalStore } from '@/stores/agentGoal'
import { lifecycleView } from './agentStatus'

const props = defineProps<{ goalId: string; sessionId: string | null }>()
const emit = defineEmits<{ (e: 'focus', goalId: string): void }>()
const store = useAgentGoalStore()
const status = computed(() => store.goalStatusForId(props.goalId) ?? null)
const goal = computed(() => status.value?.goal ?? null)
const view = computed(() => lifecycleView(goal.value?.lifecycle_state))
const superseded = computed(() => goal.value?.status === 'superseded')
const currentGoalId = computed(() => {
  if (!props.sessionId) return null
  const id = store.sessionGoal[props.sessionId]
  return id && id !== props.goalId ? id : null
})
const waitingCount = computed(() => {
  const w = status.value?.waiting
  if (!w) return 0
  return w.approvals.length + w.jobs.length + w.user.length + w.reviews.length
})
function focusCurrent() { if (currentGoalId.value) emit('focus', currentGoalId.value) }
</script>

<template>
  <div v-if="status" class="gpc" aria-label="目标进度">
    <div class="gpc-head">
      <span class="status-tag" :class="view.tagClass">{{ view.label }}</span>
      <span class="gpc-title" :title="goal?.description">{{ goal?.description || '目标进行中' }}</span>
    </div>
    <div class="gpc-meta">
      <span v-if="waitingCount > 0" class="gpc-wait">待处理 {{ waitingCount }} 项</span>
      <span v-else class="gpc-meta-item">暂无等待项</span>
    </div>
    <p v-if="superseded" class="gpc-old">该目标已袨新的目标替代。</p>
    <div v-if="superseded && currentGoalId"><NButton size="tiny" secondary @click="focusCurrent">查看直前目标</NButton></div>
  </div>
</template>

<style scoped>
.gpc { display:flex;flex-direction:column;gap:4px;margin-top:6px;padding:8px;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--bg-sunken) }
.gpc-head { display:flex;align-items:center;gap:8px;flex-wrap:wrap }
.gpc-title { flex:1;min-width:100px;font-size:12px;color:var(--text-primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap }
.gpc-meta { display:flex;gap:8px;flex-wrap:wrap }
.gpc-meta-item { font-size:11px;color:var(--text-tertiary) }
.gpc-wait { font-size:11px;color:var(--state-warning) }
.gpc-old { margin:0;font-size:11px;color:var(--text-secondary) }
</style>
