<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { NIcon } from 'naive-ui'
import { Checkmark, LockClosedOutline } from '@vicons/ionicons5'

/**
 * 系列前置层流程栏：01 导入与章节 / 02 剧本 / 03 公共资产出图 / 04 分析与制作。
 * 每步显示计数；锁定步骤用真 disabled 并在 aria-label 写明原因。
 */
export interface FlowStep {
  key: string
  no: string
  label: string
  routeName: string
  count?: string | number
  hint?: string
}

const props = defineProps<{
  seriesId: string
  active: string
  steps: FlowStep[]
  locks?: Record<string, string>
  done?: Record<string, boolean>
}>()

const router = useRouter()

const normalized = computed(() =>
  props.steps.map((s) => ({
    ...s,
    locked: Boolean(props.locks?.[s.key]),
    lockReason: props.locks?.[s.key] ?? '',
    isDone: Boolean(props.done?.[s.key]),
  })),
)

function ariaLabel(step: (typeof normalized.value)[number]) {
  if (step.locked) {
    return `第 ${step.no} 步 ${step.label}（已锁定：${step.lockReason || '前置条件未完成'}）`
  }
  const count = step.count !== undefined ? `，${step.count}` : ''
  return `第 ${step.no} 步 ${step.label}${count}${step.isDone ? '，已完成' : ''}`
}

function go(step: (typeof normalized.value)[number]) {
  if (step.locked) return
  if (router.currentRoute.value.name === step.routeName) return
  void router.push({ name: step.routeName, params: { id: props.seriesId } })
}
</script>

<template>
  <nav class="series-rail" aria-label="连续集制作流程">
    <div class="rail-head">制作流程</div>
    <ol class="rail-list">
      <li v-for="step in normalized" :key="step.key">
        <button
          type="button"
          class="rail-step"
          :class="{ 'is-active': active === step.key, 'is-done': step.isDone }"
          :disabled="step.locked"
          :aria-disabled="step.locked || undefined"
          :aria-label="ariaLabel(step)"
          :title="step.locked ? step.lockReason : undefined"
          :aria-current="active === step.key ? 'page' : undefined"
          @click="go(step)"
        >
          <span class="step-no">{{ step.no }}</span>
          <span class="step-label">{{ step.label }}</span>
          <span v-if="step.count !== undefined" class="step-count">{{ step.count }}</span>
          <n-icon v-if="step.locked" class="step-lock" :component="LockClosedOutline" :size="12" />
          <n-icon
            v-else-if="step.isDone"
            class="step-done"
            :component="Checkmark"
            :size="13"
          />
          <span v-if="step.locked && step.lockReason" class="lock-hint">{{ step.lockReason }}</span>
        </button>
      </li>
    </ol>
  </nav>
</template>

<style scoped>
.series-rail {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--sp-5) var(--sp-3);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  align-self: start;
  position: sticky;
  top: var(--sp-4);
}
.rail-head {
  padding: 0 var(--sp-2) var(--sp-2);
  font-size: 13px;
  font-weight: 600;
  color: var(--text-tertiary);
  letter-spacing: 0.04em;
}
.rail-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.rail-step {
  position: relative;
  width: 100%;
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid transparent;
  border-radius: var(--radius);
  background: transparent;
  color: var(--text-secondary);
  font: inherit;
  font-size: 14px;
  text-align: left;
  cursor: pointer;
  transition:
    background var(--transition-fast),
    color var(--transition-fast),
    border-color var(--transition-fast);
}
.rail-step:hover:not(:disabled) {
  background: var(--overlay-hover);
  color: var(--text-primary);
}
.rail-step.is-active {
  background: var(--brand-soft);
  border-color: var(--brand-line);
  color: var(--brand-hover);
}
.rail-step.is-active::before {
  content: '';
  position: absolute;
  left: 0;
  top: var(--sp-2);
  bottom: var(--sp-2);
  width: 2px;
  border-radius: var(--radius-pill);
  background: var(--brand-gradient);
}
.rail-step:disabled {
  color: var(--text-disabled);
  cursor: not-allowed;
  background: var(--muted-soft);
}
.step-no {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-tertiary);
}
.step-label {
  flex: 1 1 auto;
  min-width: 0;
}
.step-count {
  min-width: 20px;
  padding: 0 6px;
  line-height: 17px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border-subtle);
  background: var(--bg-panel);
  font-family: var(--font-mono);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  text-align: center;
  color: var(--text-tertiary);
}
.rail-step.is-active .step-count {
  border-color: var(--brand-line);
  color: var(--brand-hover);
}
.rail-step:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.step-done {
  color: var(--state-success);
}
.step-lock {
  color: var(--text-disabled);
}
.lock-hint {
  flex-basis: 100%;
  font-size: 12px;
  color: var(--text-tertiary);
  padding-left: 26px;
}
@media (max-width: 1100px) {
  .series-rail {
    position: static;
    flex-direction: row;
    align-items: center;
    overflow-x: auto;
    padding: var(--sp-3);
  }
  .rail-head {
    display: none;
  }
  .rail-list {
    flex-direction: row;
    flex-wrap: nowrap;
  }
  .rail-step {
    white-space: nowrap;
    width: auto;
  }
  .rail-step.is-active::before {
    display: none;
  }
  .lock-hint {
    display: none;
  }
}
@media (max-width: 768px) {
  .series-rail {
    padding: var(--sp-2);
  }
  .rail-step {
    padding: var(--sp-2) var(--sp-3);
    min-height: 32px;
  }
}
@media (max-width: 480px) {
  .rail-step {
    min-height: 28px;
    font-size: 12px;
  }
  .step-no {
    display: none;
  }
}
</style>
