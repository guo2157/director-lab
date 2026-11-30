<script setup lang="ts">
/**
 * 计划步骤单行（Agent Runtime Phase E · E3）
 *
 * 只展示后端返回的事实（status / step_type / error_code / result），
 * 不推断进度、不伪造百分比。状态文案始终带中文，不只靠颜色。
 */
import { computed } from 'vue'
import { NButton } from 'naive-ui'
import type { AgentPlanStep } from '@/api/agentGoal'
import { errorView, stepView } from './agentStatus'
import { stepDisplayName } from './planSteps'

const props = defineProps<{
  step: AgentPlanStep
  /** 该步骤正在重试（按钮 loading） */
  retrying?: boolean
}>()

const emit = defineEmits<{
  (e: 'retry', step: AgentPlanStep): void
}>()

const view = computed(() => stepView(props.step))
const err = computed(() => errorView(props.step.error_code, props.step.result ?? null))
const name = computed(() => stepDisplayName(props.step))

/** 仅 failed / waiting_user 且建议动作为 retry 时提供重试（与后端校验口径一致） */
const canRetry = computed(
  () =>
    err.value.action === 'retry' &&
    (props.step.status === 'failed' || props.step.status === 'waiting_user'),
)

/** 类型说明：只在尚未有真实状态时解释它在等什么 */
const typeHint = computed(() => {
  const s = props.step.status
  if (s !== 'pending' && s !== 'ready') return ''
  if (props.step.step_type === 'stage_expand') return '待前面的阶段完成后展开'
  if (props.step.step_type === 'track_job') return '跟踪已有任务'
  return ''
})

/** 沿用上一版计划的结果（result.carried_over_from） */
const carriedHint = computed(() => {
  const from = props.step.result?.carried_over_from
  return from ? '沿用上一版计划的结果' : ''
})

const retriedTimes = computed(() => props.step.retry_count ?? 0)

/** 错误码已包含在说明里时不再重复展示 */
const showErrorCode = computed(() => {
  const code = props.step.error_code
  if (!code) return false
  return !err.value.message.includes(code)
})
</script>

<template>
  <div class="plan-step">
    <div class="plan-step-main">
      <span class="status-tag" :class="view.tagClass">{{ view.label }}</span>
      <span class="plan-step-name">{{ name }}</span>
    </div>
    <div v-if="step.job_id || step.confirmation_id || retriedTimes > 0" class="plan-step-meta">
      <span v-if="step.job_id" class="plan-step-meta-item">关联任务 {{ step.job_id }}</span>
      <span v-if="step.confirmation_id" class="plan-step-meta-item">关联审批 {{ step.confirmation_id }}</span>
      <span v-if="retriedTimes > 0" class="plan-step-meta-item">已重试 {{ retriedTimes }} 次</span>
    </div>
    <p v-if="typeHint" class="plan-step-hint">{{ typeHint }}</p>
    <p v-if="carriedHint" class="plan-step-hint">{{ carriedHint }}</p>
    <p v-if="step.error_code || step.status === 'failed'" class="plan-step-error">
      {{ err.message }}
      <span v-if="showErrorCode" class="plan-step-error-code">（错误码 {{ step.error_code }}）</span>
    </p>
    <div v-if="canRetry" class="plan-step-actions">
      <NButton size="tiny" secondary :loading="retrying" @click="emit('retry', step)">重试</NButton>
      <span class="plan-step-actions-hint">{{ err.actionLabel }}</span>
    </div>
  </div>
</template>

<style scoped>
.plan-step {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.plan-step-main {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.plan-step-name {
  font-size: 12px;
  color: var(--text-primary);
  word-break: break-word;
}
.plan-step-meta {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.plan-step-meta-item {
  font-size: 11px;
  color: var(--text-tertiary);
  font-family: var(--font-mono);
}
.plan-step-hint {
  margin: 0;
  font-size: 11px;
  color: var(--text-secondary);
}
.plan-step-error {
  margin: 0;
  font-size: 11px;
  color: var(--state-danger);
}
.plan-step-error-code {
  color: var(--text-tertiary);
  font-family: var(--font-mono);
}
.plan-step-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.plan-step-actions-hint {
  font-size: 11px;
  color: var(--text-secondary);
}
@media (max-width: 480px) {
  .plan-step-main {
    align-items: flex-start;
  }
}
</style>
