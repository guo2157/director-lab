<script setup lang="ts">
/**
 * 导演台制作全流程操作条：保存剧本 → 分析剧本 → 确认解析结果 → 资产图 → 分镜图 → 分镜视频 → 合成 → 导出。
 *
 * 前半段是对话指令（保存/分析剧本）：点击即发送（emit phrase），
 * 由父组件走聊天发送链路；后半段复用项目既有 API，生成结果由后端回写到当前会话气泡。
 * 组件不判断业务门禁（门禁错误按后端返回原样提示）。
 */
import { computed, ref } from 'vue'
import { NButton, useMessage } from 'naive-ui'
import { generateFromPlans, type PlanType } from '@/api/assetPlans'
import { composeProject, exportProject, listCompositions } from '@/api/compose'
import type { NextStepButton } from './helpers'

const props = defineProps<{ projectId: string; sessionId?: string | null; nextStep?: NextStepButton | null }>()
const emit = defineEmits<{
  (e: 'started'): void
  (e: 'refresh'): void
  (e: 'phrase', text: string): void
  (e: 'next-step', button: NextStepButton): void
}>()

const message = useMessage()
type ActionKey = 'asset' | 'keyframe' | 'clip' | 'compose' | 'export'
const busy = ref<ActionKey | ''>('')

type FlowStep = {
  key: ActionKey | 'save' | 'analyze' | 'confirm_parse'
  label: string
  /** phrase：填入输入框；action：直接调用接口 */
  kind: 'phrase' | 'action'
  phrase?: string
}

/** 从剧本保存到成片导出的完整制作链路（顺序即流程顺序） */
const flowSteps: FlowStep[] = [
  { key: 'save', label: '保存剧本', kind: 'phrase', phrase: '保存剧本：' },
  { key: 'analyze', label: '分析剧本', kind: 'phrase', phrase: '分析剧本' },
  // 解析产出是候选版本：确认后角色/场景/道具/镜头才落库
  { key: 'confirm_parse', label: '确认解析结果', kind: 'phrase', phrase: '确认解析结果' },
  { key: 'asset', label: '资产图', kind: 'action' },
  { key: 'keyframe', label: '分镜图', kind: 'action' },
  { key: 'clip', label: '分镜视频', kind: 'action' },
  { key: 'compose', label: '合成', kind: 'action' },
  { key: 'export', label: '导出', kind: 'action' },
]

function onStep(step: FlowStep): void {
  if (step.kind === 'phrase') {
    emit('phrase', step.phrase ?? step.label)
    return
  }
  const handlers: Record<ActionKey, () => Promise<void>> = {
    asset: generateAssets,
    keyframe: generateKeyframes,
    clip: generateClips,
    compose,
    export: exportLatest,
  }
  void handlers[step.key as ActionKey]()
}

function errorText(e: unknown): string {
  const err = e as { message?: string; detail?: unknown }
  if (typeof err?.detail === 'string' && err.detail) return err.detail
  return err?.message || '提交失败，请稍后重试'
}

async function run(key: ActionKey, task: () => Promise<number>): Promise<void> {
  if (busy.value) return
  busy.value = key
  try {
    const count = await task()
    if (count > 0) {
      message.success(`已提交 ${count} 个任务，进度见对话任务卡片`)
      emit('started')
    }
  } catch (e) {
    // 已全部生成时后端返回 409 no_pending_plans：这是幂等的正常状态，不是错误
    if ((e as { code?: string })?.code === 'no_pending_plans') {
      message.info('相关内容已全部生成，无需重复提交')
    } else {
      message.error(errorText(e))
    }
  } finally {
    busy.value = ''
  }
}

/** 资产图：角色 / 场景 / 道具三类定义分别触发生成（单类无待生成定义时跳过） */
function generateAssets(): Promise<void> {
  return run('asset', async () => {
    const types: PlanType[] = ['character', 'scene', 'prop']
    const results = await Promise.allSettled(
      types.map((t) =>
        generateFromPlans(props.projectId, {
          plan_type: t,
          session_id: props.sessionId ?? undefined,
        }),
      ),
    )
    const jobs = results.reduce(
      (n, r) => n + (r.status === 'fulfilled' ? r.value.jobs.length : 0),
      0,
    )
    if (jobs === 0) {
      // 三类都没活可干：有真实错误就抛出错误，否则明确提示无需生成
      const failed = results.find((r) => r.status === 'rejected') as
        | PromiseRejectedResult
        | undefined
      throw failed?.reason ?? new Error('没有待生成的定义')
    }
    return jobs
  })
}

function generateKeyframes(): Promise<void> {
  return run('keyframe', async () => {
    const r = await generateFromPlans(props.projectId, {
      plan_type: 'keyframe',
      session_id: props.sessionId ?? undefined,
    })
    return r.jobs.length
  })
}

function generateClips(): Promise<void> {
  return run('clip', async () => {
    const r = await generateFromPlans(props.projectId, {
      plan_type: 'clip',
      session_id: props.sessionId ?? undefined,
    })
    return r.jobs.length
  })
}

function compose(): Promise<void> {
  return run('compose', async () => {
    await composeProject(props.projectId, { session_id: props.sessionId ?? undefined })
    return 1
  })
}

/** 导出最新一版有效合成（无成片时提示先合成） */
function exportLatest(): Promise<void> {
  return run('export', async () => {
    const items = await listCompositions(props.projectId)
    const latest = items.find((c) => c.status === 'done' && !c.stale)
    if (!latest) {
      message.warning('还没有可导出的成片，请先合成')
      return 0
    }
    await exportProject(props.projectId, {
      composition_id: latest.composition_id,
      delivery_profile: 'standard',
      session_id: props.sessionId ?? undefined,
    })
    return 1
  })
}
const STAGE_STEP: Record<string, FlowStep['key']> = {
  estimate: 'save',
  select_range: 'analyze',
  parse: 'confirm_parse',
  characters: 'asset',
  scenes: 'asset',
  keyframes: 'keyframe',
  clips: 'clip',
  compose: 'compose',
  export: 'export',
}

const nextKey = computed<FlowStep['key'] | null>(() => {
  const stage = props.nextStep?.stage
  return stage ? (STAGE_STEP[stage] ?? null) : null
})

const nextSuffix = computed(() => {
  const b = props.nextStep
  if (b == null) return ''
  const parts: string[] = []
  if (typeof b.count === 'number' && b.count > 0) parts.push(String(b.count) + ' 项')
  if (typeof b.eta_minutes === 'number' && b.eta_minutes > 0) parts.push('约 ' + String(b.eta_minutes) + ' 分钟')
  return parts.join(' · ')
})

function onStepClick(step: FlowStep): void {
  if (nextKey.value === step.key && props.nextStep?.executable) {
    emit('next-step', props.nextStep)
    return
  }
  onStep(step)
}

</script>

<template>
  <div class="producer-bar">
    <span class="producer-title">制作流程</span>
    <div class="producer-steps">
      <template v-for="(step, i) in flowSteps" :key="step.key">
        <button
          type="button"
          class="flow-step"
          :class="{ 'is-busy': busy === step.key, 'is-next': nextKey === step.key }"
          :disabled="
            (step.kind === 'action' && !!busy) || (step.kind === 'phrase' && !sessionId)
          "
          :title="step.kind === 'phrase' ? '点击直接发送到对话' : undefined"
          @click="onStepClick(step)"
        >
          <span class="flow-index">{{ String(i + 1).padStart(2, '0') }}</span>
          <span class="flow-label">{{ step.label }}</span>
          <span v-if="nextKey === step.key && nextSuffix" class="flow-next-hint">{{ nextSuffix }}</span>
          <span v-if="busy === step.key" class="flow-dot" aria-hidden="true" />
        </button>
        <span v-if="i < flowSteps.length - 1" class="flow-arrow" aria-hidden="true">›</span>
      </template>
    </div>
    <NButton size="tiny" quaternary :disabled="!!busy" @click="emit('refresh')">刷新</NButton>
  </div>
</template>

<style scoped>
.producer-bar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-4);
  border-top: 1px solid var(--border-subtle);
  background: var(--bg-panel);
  overflow-x: auto;
}

.producer-title {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--text-tertiary);
}

.producer-steps {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-wrap: nowrap;
}

.flow-step {
  appearance: none;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-height: 28px;
  padding: 3px 6px;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: none;
  font-family: inherit;
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
  white-space: nowrap;
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast),
    border-color var(--transition-fast);
}

.flow-step:hover:not(:disabled) {
  color: var(--text-primary);
  background: var(--overlay-hover);
  border-color: var(--border-subtle);
}

.flow-step:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.flow-step.is-next {
  color: var(--brand-primary);
  border-color: var(--border-strong);
}
.flow-next-hint {
  font-size: 10px;
  color: var(--text-tertiary);
}
.flow-step:disabled {
  cursor: not-allowed;
  color: var(--text-disabled);
}

.flow-index {
  font-family: var(--font-mono);
  font-size: 10px;
  color: var(--text-tertiary);
}

.flow-step:hover:not(:disabled) .flow-index {
  color: var(--brand-primary);
}

.flow-label {
  letter-spacing: 0.01em;
}

.flow-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--brand-primary);
  animation: flow-pulse 1.6s ease-in-out infinite;
}

@keyframes flow-pulse {
  0%,
  100% {
    box-shadow: 0 0 0 0 var(--brand-line);
  }
  50% {
    box-shadow: 0 0 0 3px var(--brand-soft);
  }
}

@media (prefers-reduced-motion: reduce) {
  .flow-dot {
    animation: none;
  }
}

.flow-arrow {
  flex-shrink: 0;
  font-size: 12px;
  color: var(--text-disabled);
  user-select: none;
}
</style>
