<script setup lang="ts">
/**
 * 提高预算上限表单（Agent Runtime Phase E · E2/E4 共享）
 *
 * 由 GoalCard 的「预算超限」入口与 GoalWaitingPanel 的「提高上限」建议共用，
 * 避免两处各写一份表单。数据只来自后端 budget 载荷（用量 / 上限）。
 */
import { computed, ref } from 'vue'
import { NButton, NInputNumber } from 'naive-ui'
import { useAgentGoalStore } from '@/stores/agentGoal'

const props = defineProps<{
  goalId: string
}>()

const store = useAgentGoalStore()
const status = computed(() => store.goalStatusForId(props.goalId) ?? null)
const budget = computed(() => status.value?.budget ?? null)

const show = ref(false)
const maxJobs = ref<number | null>(null)
const maxSteps = ref<number | null>(null)
const maxLlm = ref<number | null>(null)
const submitting = ref(false)
const errorText = computed(() => store.errorOf(`goal:${props.goalId}`) ?? null)

/** 默认在当前上限基础上小幅提高，用户可改 */
function open(): void {
  const b = budget.value
  maxJobs.value = b ? b.limits.max_jobs + 20 : null
  maxSteps.value = b ? b.limits.max_steps + 20 : null
  maxLlm.value = b ? b.limits.max_llm_calls + 40 : null
  show.value = true
}

function close(): void {
  show.value = false
}

async function submit(): Promise<void> {
  const body: Record<string, number> = {}
  if (maxJobs.value != null) body.max_jobs = maxJobs.value
  if (maxSteps.value != null) body.max_steps = maxSteps.value
  if (maxLlm.value != null) body.max_llm_calls = maxLlm.value
  if (Object.keys(body).length === 0) return
  submitting.value = true
  const ok = await store.updateBudget(props.goalId, body)
  submitting.value = false
  if (ok) show.value = false
}

defineExpose({ open, close })
</script>

<template>
  <div v-if="show" class="budget-form">
    <p class="budget-form-title">提高预算上限</p>
    <div class="budget-form-row">
      <label class="budget-form-label" for="budget-jobs">生成任务上限</label>
      <NInputNumber id="budget-jobs" v-model:value="maxJobs" :min="1" size="small" />
    </div>
    <div class="budget-form-row">
      <label class="budget-form-label" for="budget-steps">步骤上限</label>
      <NInputNumber id="budget-steps" v-model:value="maxSteps" :min="1" size="small" />
    </div>
    <div class="budget-form-row">
      <label class="budget-form-label" for="budget-llm">模型调用上限</label>
      <NInputNumber id="budget-llm" v-model:value="maxLlm" :min="1" size="small" />
    </div>
    <p class="budget-form-note">提高上限后目标会自动继续推进。</p>
    <div class="budget-form-actions">
      <NButton size="small" type="primary" :loading="submitting" @click="submit">确认提高</NButton>
      <NButton size="small" quaternary @click="close">取消</NButton>
    </div>
    <p v-if="errorText" class="budget-form-error">{{ errorText }}</p>
  </div>
</template>

<style scoped>
.budget-form {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.budget-form-title {
  margin: 0;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.budget-form-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.budget-form-label {
  flex: 1;
  font-size: 11px;
  color: var(--text-secondary);
}
.budget-form-note {
  margin: 0;
  font-size: 11px;
  color: var(--text-tertiary);
}
.budget-form-actions {
  display: flex;
  gap: 8px;
}
.budget-form-error {
  margin: 0;
  font-size: 11px;
  color: var(--state-danger);
}
</style>
