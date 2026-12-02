<script setup lang="ts">
/**
 * 待审批生成列表：批准（只放行）与执行（才建任务）分离。
 * 面板只展示关键参数（目标类型 + 镜头），避免把整段入参铺满侧栏。
 */
import { computed } from 'vue'
import { NButton, NTag } from 'naive-ui'
import type { AgentApproval } from '@/api/agent'
import { useAgentGoalStore } from '@/stores/agentGoal'
import SkeletonList from '@/components/ui/SkeletonList.vue'

/** Runtime 步骤绑定的审批：批准后由 Runtime 自动执行，不再提供「执行」 */
const goalStore = useAgentGoalStore()

const props = defineProps<{
  approvals: AgentApproval[]
  loading: boolean
  approvingId: string | null
}>()

/** 待处理排前面：多条审批时不让已批准的项把待办挤出可视区 */
const ordered = computed(() =>
  [...props.approvals].sort(
    (a, b) => Number(a.status !== 'pending') - Number(b.status !== 'pending'),
  ),
)

const emit = defineEmits<{
  decide: [approval: AgentApproval, approve: boolean]
  run: [approval: AgentApproval]
}>()

function summary(a: AgentApproval): string {
  const args = (a.args ?? {}) as Record<string, unknown>
  const target = String(args.target ?? '')
  const shot = String(args.shot_id ?? '')
  return [target || '生成', shot].filter(Boolean).join(' · ')
}

function isBusy(a: AgentApproval): boolean {
  return props.approvingId === a.confirmation_id
}
</script>

<template>
  <SkeletonList v-if="loading && !approvals.length" variant="row" :rows="2" />
  <p v-else-if="!approvals.length" class="approval-empty">暂无待审批申请</p>
  <div v-else class="approval-list">
    <div v-for="a in ordered" :key="a.confirmation_id" class="approval-item">
      <span class="approval-title" :title="a.tool_name">{{ summary(a) }}</span>
      <div class="approval-actions">
        <template v-if="a.status === 'pending'">
          <NButton size="tiny" type="primary" :loading="isBusy(a)" @click="emit('decide', a, true)">
            批准
          </NButton>
          <NButton size="tiny" :loading="isBusy(a)" @click="emit('decide', a, false)">拒绝</NButton>
        </template>
        <template v-else-if="a.status === 'approved'">
          <NTag size="tiny" type="success">已批准</NTag>
          <span v-if="goalStore.isRuntimeApproval(a.confirmation_id)" class="approval-hint">
            批准后 Agent 会自动执行
          </span>
          <NButton v-else size="tiny" type="primary" :loading="isBusy(a)" @click="emit('run', a)">
            执行
          </NButton>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
.approval-empty {
  margin: 0;
  padding: var(--sp-2) 0;
  font-size: 12px;
  color: var(--text-tertiary);
}

.approval-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  /* 多条审批时侧栏整体可能超出一屏：列表自身可滚动，保证每一条都能点到 */
  max-height: 240px;
  overflow-y: auto;
  padding-right: 2px;
}

.approval-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: var(--sp-1) var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
}

.approval-title {
  font-size: 12px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.approval-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  flex-shrink: 0;
}

.approval-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
</style>
