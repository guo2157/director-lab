<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import {
  NAlert,
  NButton,
  NIcon,
  NInput,
  NInputNumber,
  NModal,
  NProgress,
  NSpin,
  NSwitch,
  useMessage,
} from 'naive-ui'
import {
  CreateOutline,
  DownloadOutline,
  ListOutline,
  PlayOutline,
  RefreshOutline,
  TrashOutline,
} from '@vicons/ionicons5'
import {
  alignCaptions,
  getRenderJob,
  getStoryboard,
  patchCaption,
  replaceCaptions,
  startRenderJob,
} from '@/api/digitalStoryboard'
import type {
  Caption,
  CaptionInput,
  CaptionPatch,
  RenderJob,
  RenderTimelineResult,
  StoryboardPlan,
} from '@/api/digitalStoryboard'
import { mvMediaUrl } from '@/api/mv'

const props = defineProps<{
  taskId: string
  /** 旧版分镜关口遗留字段；口播只保留字幕，不再使用确认分镜入口 */
  canConfirm?: boolean
}>()

const message = useMessage()

const plan = ref<StoryboardPlan | null>(null)
const loading = ref(false)
const loadError = ref('')
const aligning = ref(false)
const rendering = ref(false)
const renderResult = ref<RenderTimelineResult | null>(null)
const renderJob = ref<RenderJob | null>(null)
const renderPolledAt = ref(0)
const countdownNow = ref(Date.now())
let renderCountdownTimer: ReturnType<typeof setInterval> | null = null
let renderRequestId = 0
let disposed = false

const captionEditOpen = ref(false)
const captionSaving = ref(false)
const captionError = ref('')
const captionEditTarget = ref<Caption | null>(null)
const captionDeletingId = ref<string | null>(null)
const captionTogglingId = ref<string | null>(null)
const captionForm = reactive({
  start_ms: 0,
  end_ms: 0,
  text: '',
})

const shots = computed(() => plan.value?.shots ?? [])
const captions = computed(() => plan.value?.captions ?? [])
const captionMutating = computed(
  () =>
    captionSaving.value ||
    captionDeletingId.value !== null ||
    captionTogglingId.value !== null,
)
const enabledCaptionCount = computed(() => captions.value.filter((cap) => cap.enabled).length)
const captionTimingHint = computed(() =>
  captions.value.some((cap) => cap.source === 'estimated')
    ? '时间为估算值，可逐条校准'
    : '已按口播语音停顿对齐，可逐条校准',
)

const totalDurationMs = computed(() => {
  const maxShot = shots.value.reduce((max, shot) => Math.max(max, shot.end_ms), 0)
  const maxCaption = captions.value.reduce((max, cap) => Math.max(max, cap.end_ms), 0)
  return Math.max(maxShot, maxCaption)
})

const renderVideoUrl = computed(() =>
  renderResult.value ? mvMediaUrl(renderResult.value.output_url) : '',
)
const renderDownloadUrl = computed(() =>
  renderResult.value ? `${mvMediaUrl(renderResult.value.output_url)}?download=1` : '',
)
const renderPercent = computed(() => {
  if (!rendering.value) return renderResult.value ? 100 : 0
  const job = renderJob.value
  if (!job) return 0
  if (job.status === 'succeeded') return 100
  return Math.max(0, Math.min(99, Math.round(job.percent || 0)))
})
const renderStage = computed(() => renderJob.value?.stage || '准备合成')
const renderCountdown = computed<number | null>(() => {
  if (!rendering.value) return null
  const job = renderJob.value
  if (!job || job.status !== 'running' || job.eta_seconds === null || job.eta_seconds === undefined) {
    return null
  }
  const elapsedSincePoll = Math.max(0, (countdownNow.value - renderPolledAt.value) / 1000)
  return Math.max(0, Math.ceil(job.eta_seconds - elapsedSincePoll))
})

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : '操作失败，请稍后重试'
}

function formatClock(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000))
  const minutes = Math.floor(total / 60)
  const seconds = total % 60
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`
}

function formatSpan(startMs: number, endMs: number): string {
  return `${formatClock(startMs)}–${formatClock(endMs)}`
}

function formatSeconds(ms: number): string {
  const total = Math.round(ms / 1000)
  const minutes = Math.floor(total / 60)
  const seconds = total % 60
  return minutes > 0 ? `${minutes} 分 ${seconds} 秒` : `${seconds} 秒`
}

function timelinePosition(ms: number): number {
  if (totalDurationMs.value <= 0) return 0
  return Math.min(100, Math.max(0, (ms / totalDurationMs.value) * 100))
}

function captionBarStyle(cap: Caption): Record<string, string> {
  const left = timelinePosition(cap.start_ms)
  const right = timelinePosition(cap.end_ms)
  return { left: `${left}%`, width: `${Math.max(1.5, right - left)}%` }
}

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    plan.value = await getStoryboard(props.taskId)
    renderResult.value = null
  } catch (e) {
    loadError.value = errMsg(e)
  } finally {
    loading.value = false
  }
}

async function realignCaptions(): Promise<void> {
  if (aligning.value) return
  aligning.value = true
  try {
    plan.value = await alignCaptions(props.taskId)
    renderResult.value = null
    message.success(`已按口播重新对齐 ${plan.value.captions.length} 条字幕`)
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    aligning.value = false
  }
}

function startRenderClock(): void {
  stopRenderClock()
  countdownNow.value = Date.now()
  renderCountdownTimer = setInterval(() => {
    countdownNow.value = Date.now()
  }, 1000)
}

function stopRenderClock(): void {
  if (renderCountdownTimer !== null) {
    clearInterval(renderCountdownTimer)
    renderCountdownTimer = null
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function render(): Promise<void> {
  if (rendering.value) return
  const taskId = props.taskId
  const requestId = ++renderRequestId
  rendering.value = true
  renderJob.value = null
  renderPolledAt.value = 0
  startRenderClock()
  try {
    const { job_id } = await startRenderJob(taskId, true, true)
    const deadline = Date.now() + 30 * 60 * 1000
    while (!disposed && requestId === renderRequestId && props.taskId === taskId) {
      if (Date.now() >= deadline) throw new Error('成片合成超时，请稍后重试')
      const job = await getRenderJob(taskId, job_id)
      if (disposed || requestId !== renderRequestId || props.taskId !== taskId) return
      renderJob.value = job
      renderPolledAt.value = Date.now()
      countdownNow.value = renderPolledAt.value
      if (job.status === 'failed') throw new Error(job.error || '成片合成失败')
      if (job.status === 'succeeded') {
        if (!job.result) throw new Error('成片合成结果缺失，请重新合成')
        renderResult.value = job.result
        try {
          plan.value = await getStoryboard(taskId)
        } catch {
          // 刷新失败不影响成片结果展示
        }
        message.success('成片已合成')
        return
      }
      await sleep(1000)
    }
  } catch (e) {
    if (disposed || requestId !== renderRequestId || props.taskId !== taskId) return
    message.error(errMsg(e))
  } finally {
    if (requestId === renderRequestId) {
      rendering.value = false
      stopRenderClock()
    }
  }
}

function toCaptionInput(cap: Caption): CaptionInput {
  return {
    start_ms: cap.start_ms,
    end_ms: cap.end_ms,
    text: cap.text,
    enabled: cap.enabled,
    source: cap.source,
  }
}

function openAddCaption(): void {
  const lastEnd = captions.value.reduce((max, cap) => Math.max(max, cap.end_ms), 0)
  captionEditTarget.value = null
  captionError.value = ''
  captionForm.start_ms = lastEnd
  captionForm.end_ms = lastEnd + 3000
  captionForm.text = ''
  captionEditOpen.value = true
}

function openEditCaption(cap: Caption): void {
  captionEditTarget.value = cap
  captionError.value = ''
  captionForm.start_ms = cap.start_ms
  captionForm.end_ms = cap.end_ms
  captionForm.text = cap.text
  captionEditOpen.value = true
}

/** 字幕编辑弹窗内的即时校验：与后端 validate_captions 同口径 */
function captionValidation(): string {
  if (!captionForm.text.trim()) return '字幕文本不能为空'
  const { start_ms: start, end_ms: end } = captionForm
  if (!Number.isFinite(start) || !Number.isFinite(end)) return '时间必须是整数毫秒'
  if (start < 0) return '开始时间不能小于 0'
  if (end <= start) return '结束时间必须大于开始时间'
  const target = captionEditTarget.value
  const overlap = captions.value.find(
    (item) => item.id !== target?.id && start < item.end_ms && end > item.start_ms,
  )
  if (overlap) {
    return `与 ${formatSpan(overlap.start_ms, overlap.end_ms)} 的字幕时间重叠`
  }
  return ''
}

function buildCaptionPatch(cap: Caption): CaptionPatch {
  const diff: CaptionPatch = {}
  if (captionForm.text !== cap.text) diff.text = captionForm.text
  if (captionForm.start_ms !== cap.start_ms) diff.start_ms = captionForm.start_ms
  if (captionForm.end_ms !== cap.end_ms) diff.end_ms = captionForm.end_ms
  return diff
}

async function saveCaption(): Promise<void> {
  if (captionSaving.value) return
  const invalid = captionValidation()
  if (invalid) {
    captionError.value = invalid
    return
  }
  captionError.value = ''
  const target = captionEditTarget.value
  if (target) {
    const diff = buildCaptionPatch(target)
    if (!Object.keys(diff).length) {
      captionEditOpen.value = false
      return
    }
    captionSaving.value = true
    try {
      plan.value = await patchCaption(props.taskId, target.id, diff)
      captionEditOpen.value = false
      message.success('字幕已更新')
    } catch (e) {
      captionError.value = errMsg(e)
    } finally {
      captionSaving.value = false
    }
    return
  }
  captionSaving.value = true
  try {
    const next: CaptionInput[] = [
      ...captions.value.map(toCaptionInput),
      { start_ms: captionForm.start_ms, end_ms: captionForm.end_ms, text: captionForm.text.trim() },
    ]
    plan.value = await replaceCaptions(props.taskId, next)
    captionEditOpen.value = false
    message.success('字幕已添加')
  } catch (e) {
    captionError.value = errMsg(e)
  } finally {
    captionSaving.value = false
  }
}

async function deleteCaption(cap: Caption): Promise<void> {
  if (captionMutating.value) return
  captionDeletingId.value = cap.id
  try {
    const remaining = captions.value
      .filter((item) => item.id !== cap.id)
      .map(toCaptionInput)
    plan.value = await replaceCaptions(props.taskId, remaining)
    message.success('字幕已删除')
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    captionDeletingId.value = null
  }
}

async function toggleCaption(cap: Caption, enabled: boolean): Promise<void> {
  if (captionMutating.value || enabled === cap.enabled) return
  captionTogglingId.value = cap.id
  try {
    plan.value = await patchCaption(props.taskId, cap.id, { enabled })
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    captionTogglingId.value = null
  }
}

watch(
  () => props.taskId,
  () => {
    renderRequestId += 1
    rendering.value = false
    renderJob.value = null
    stopRenderClock()
    captionEditOpen.value = false
    void load()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  disposed = true
  renderRequestId += 1
  stopRenderClock()
})
</script>

<template>
  <section class="storyboard-panel" aria-label="口播字幕">
    <header class="sb-head">
      <div class="sb-head-main">
        <span class="sb-head-mark" aria-hidden="true">
          <NIcon :component="ListOutline" :size="15" />
        </span>
        <h3 class="sb-title">字幕</h3>
        <span v-if="captions.length" class="sb-count">
          {{ enabledCaptionCount }}/{{ captions.length }} 条字幕
        </span>
      </div>
      <div class="sb-head-actions">
        <NButton
          size="tiny"
          secondary
          :loading="aligning"
          :disabled="loading"
          @click="realignCaptions"
        >
          <template #icon><NIcon :component="RefreshOutline" :size="13" /></template>
          重新对齐字幕
        </NButton>
      </div>
    </header>

    <NSpin :show="loading">
      <NAlert v-if="loadError" type="error" :show-icon="false" class="sb-alert">
        {{ loadError }}
        <NButton size="tiny" text @click="load">重试</NButton>
      </NAlert>

      <template v-else>
        <div v-if="!captions.length && !loading" class="sb-empty">
          <span class="sb-empty-icon" aria-hidden="true">
            <NIcon :component="ListOutline" :size="19" />
          </span>
          <p class="sb-empty-title">还没有字幕</p>
          <p class="sb-empty-hint">
            字幕只按口播原文逐句切分并对齐到语音停顿，保证与口播声音一致。
          </p>
          <div style="display: flex; gap: 8px">
            <NButton
              size="small"
              type="primary"
              class="btn-brand"
              :loading="aligning"
              @click="realignCaptions"
            >
              重新对齐字幕
            </NButton>
            <NButton size="small" secondary @click="openAddCaption">添加字幕</NButton>
          </div>
        </div>

        <template v-else>
          <div v-if="captions.length" class="sb-timeline" aria-label="字幕时间线">
            <div class="sb-tl-head">
              <span class="sb-tl-label">时间线</span>
              <span class="sb-tl-meta">总长 {{ formatSeconds(totalDurationMs) }}</span>
            </div>
            <div class="sb-tl-track sb-tl-track-captions">
              <span class="sb-tl-rail-label">字幕</span>
              <div class="sb-tl-rail">
                <span
                  v-for="cap in captions"
                  :key="cap.id"
                  class="sb-tl-caption"
                  :class="{ 'is-off': !cap.enabled }"
                  :style="captionBarStyle(cap)"
                  :title="`${formatSpan(cap.start_ms, cap.end_ms)} ${cap.text}`"
                />
                <span v-if="!captions.length" class="sb-tl-rail-empty">暂无字幕</span>
              </div>
            </div>
          </div>

          <div id="sb-panel-captions" class="sb-panel">
            <div class="sb-captions-head">
              <div class="sb-captions-head-main">
                <span class="sb-captions-title">字幕轨</span>
                <span class="sb-captions-hint">{{ captionTimingHint }}</span>
              </div>
              <NButton
                size="tiny"
                type="primary"
                class="btn-brand"
                :disabled="captionMutating"
                @click="openAddCaption"
              >
                添加字幕
              </NButton>
            </div>
            <ul v-if="captions.length" class="sb-caption-list">
              <li
                v-for="cap in captions"
                :key="cap.id"
                class="sb-caption"
                :class="{ 'is-disabled': !cap.enabled }"
              >
                <span class="sb-caption-range">{{ formatSpan(cap.start_ms, cap.end_ms) }}</span>
                <span class="sb-caption-text" :title="cap.text">{{ cap.text }}</span>
                <div class="sb-caption-actions">
                  <NSwitch
                    :value="cap.enabled"
                    size="small"
                    :loading="captionTogglingId === cap.id"
                    :disabled="captionMutating && captionTogglingId !== cap.id"
                    @update:value="toggleCaption(cap, $event)"
                  />
                  <NButton
                    size="tiny"
                    quaternary
                    :disabled="captionMutating"
                    aria-label="编辑字幕"
                    title="编辑字幕"
                    @click="openEditCaption(cap)"
                  >
                    <template #icon><NIcon :component="CreateOutline" :size="13" /></template>
                  </NButton>
                  <NButton
                    size="tiny"
                    quaternary
                    type="error"
                    :loading="captionDeletingId === cap.id"
                    :disabled="captionMutating && captionDeletingId !== cap.id"
                    aria-label="删除字幕"
                    title="删除字幕"
                    @click="deleteCaption(cap)"
                  >
                    <template #icon><NIcon :component="TrashOutline" :size="13" /></template>
                  </NButton>
                </div>
              </li>
            </ul>
            <p v-else class="sb-captions-empty">暂无字幕，点击「重新对齐字幕」按口播生成。</p>
          </div>
        </template>

        <div v-if="renderResult" class="sb-output">
          <div class="sb-output-info">
            <span class="sb-output-title">
              <NIcon :component="PlayOutline" :size="13" />
              成片已合成
            </span>
            <span class="sb-output-meta">
              {{ formatSeconds(renderResult.duration_ms) }} · {{ renderResult.caption_count }} 条字幕
            </span>
            <NButton
              tag="a"
              size="tiny"
              secondary
              class="sb-output-download"
              :href="renderDownloadUrl"
              target="_blank"
            >
              <template #icon><NIcon :component="DownloadOutline" :size="13" /></template>
              下载
            </NButton>
          </div>
          <video
            v-if="renderVideoUrl"
            class="sb-output-video"
            controls
            preload="metadata"
            :src="renderVideoUrl"
          />
        </div>

        <div class="sb-foot">
          <div class="sb-foot-main">
            <span class="sb-foot-hint">
              <template v-if="renderResult">已合成，可按新字幕重新合成</template>
              <template v-else-if="!captions.length">暂无字幕，合成时不会烧录字幕</template>
              <template v-else>字幕与口播声音已对齐，可直接合成成片</template>
            </span>
            <div v-if="rendering" class="sb-render-progress" aria-live="polite">
              <div class="sb-render-progress-head">
                <span class="sb-render-stage">{{ renderStage }}</span>
                <span class="sb-render-meta">
                  {{ renderPercent }}%
                  <template v-if="renderCountdown !== null">
                    · {{ renderCountdown > 0 ? `预计还需 ${renderCountdown} 秒` : '即将完成' }}
                  </template>
                </span>
              </div>
              <NProgress
                type="line"
                :percentage="renderPercent"
                :height="4"
                :show-indicator="false"
              />
            </div>
          </div>
          <NButton
            size="small"
            type="primary"
            class="btn-brand"
            :loading="rendering"
            @click="render"
          >
            {{ rendering ? '合成中…' : '合成成片' }}
          </NButton>
        </div>
      </template>
    </NSpin>

    <NModal
      v-model:show="captionEditOpen"
      preset="card"
      :title="captionEditTarget ? '编辑字幕' : '添加字幕'"
      class="sb-caption-modal"
      style="max-width: 460px"
      :mask-closable="false"
    >
      <form class="sb-form" @submit.prevent="saveCaption">
        <div class="sb-field-row">
          <label class="sb-field">
            <span>开始（毫秒）</span>
            <NInputNumber v-model:value="captionForm.start_ms" size="small" :min="0" :step="500" />
          </label>
          <label class="sb-field">
            <span>结束（毫秒）</span>
            <NInputNumber v-model:value="captionForm.end_ms" size="small" :min="0" :step="1200" />
          </label>
        </div>
        <label class="sb-field">
          <span>字幕文本</span>
          <NInput
            v-model:value="captionForm.text"
            size="small"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 4 }"
            placeholder="请输入字幕文本，按口播断句"
          />
        </label>
        <p v-if="captionError" class="sb-form-error">{{ captionError }}</p>
        <div class="sb-form-actions">
          <NButton size="small" secondary @click="captionEditOpen = false">取消</NButton>
          <NButton
            size="small"
            type="primary"
            class="btn-brand"
            attr-type="submit"
            :loading="captionSaving"
          >
            保存
          </NButton>
        </div>
      </form>
    </NModal>
  </section>
</template>

<style scoped>
.storyboard-panel {
  min-width: 0;
  margin-top: var(--sp-5);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}

/* ---------- 头部 ---------- */

.sb-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2) var(--sp-3);
  flex-wrap: wrap;
  margin-bottom: var(--sp-3);
}

.sb-head-main {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}

.sb-head-mark {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border: 1px solid var(--brand-line);
  border-radius: var(--radius);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.sb-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--text-primary);
}

.sb-count {
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
  white-space: nowrap;
}

.sb-missing-hint {
  padding: 1px 7px;
  border: 1px solid var(--warning-line);
  border-radius: var(--radius-sm);
  background: var(--warning-soft);
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-primary);
  white-space: nowrap;
}

.sb-head-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex: none;
}

.sb-alert {
  margin-bottom: var(--sp-3);
}

/* ---------- 空态 ---------- */

.sb-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-6) var(--sp-4);
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  text-align: center;
}

.sb-empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border: 1px solid var(--border-subtle);
  border-radius: 50%;
  background: var(--bg-elevated);
  color: var(--text-tertiary);
}

.sb-empty-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--text-primary);
}

.sb-empty-hint {
  max-width: 42ch;
  margin: 0 0 var(--sp-1);
  font-size: 12px;
  line-height: 1.65;
  color: var(--text-tertiary);
}

/* ---------- 时间线总览 ---------- */

.sb-timeline {
  margin-bottom: var(--sp-3);
  padding: var(--sp-2) var(--sp-3) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.sb-tl-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}

.sb-tl-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}

.sb-tl-meta {
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.sb-tl-track {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}

.sb-tl-track + .sb-tl-track {
  margin-top: 6px;
}

.sb-tl-rail-label {
  flex: none;
  width: 24px;
  font-size: 10px;
  color: var(--text-tertiary);
}

.sb-tl-rail {
  position: relative;
  flex: 1;
  min-width: 0;
  height: 14px;
  overflow: hidden;
  border-radius: var(--radius-sm);
  background: var(--bg-panel);
  box-shadow: inset 0 0 0 1px var(--border-subtle);
}

.sb-tl-track-captions .sb-tl-rail {
  height: 8px;
}

.sb-tl-shot {
  position: absolute;
  top: 0;
  bottom: 0;
  min-width: 2px;
  border-right: 1px solid var(--bg-sunken);
}

.sb-tl-shot.is-presenter {
  background: var(--brand-primary);
  opacity: 0.55;
}

.sb-tl-shot.is-broll_image {
  background: var(--state-success);
  opacity: 0.45;
}

.sb-tl-shot.is-title_card {
  background: var(--state-warning);
  opacity: 0.5;
}

.sb-tl-shot.is-broll_video {
  background: var(--text-tertiary);
  opacity: 0.5;
}

.sb-tl-caption {
  position: absolute;
  top: 0;
  bottom: 0;
  min-width: 2px;
  border-radius: var(--radius-sm);
  background: var(--brand-primary);
}

.sb-tl-caption.is-off {
  background: var(--muted-line);
}

.sb-tl-rail-empty {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 10px;
  color: var(--text-tertiary);
}

/* ---------- 轨道切换 ---------- */

.sb-tabs {
  display: flex;
  align-items: stretch;
  gap: var(--sp-1);
  margin-bottom: var(--sp-2);
  border-bottom: 1px solid var(--border-subtle);
}

.sb-tab {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 10px 9px;
  border: 0;
  border-bottom: 2px solid transparent;
  border-radius: var(--radius-sm) var(--radius-sm) 0 0;
  background: transparent;
  color: var(--text-secondary);
  font-family: var(--font-ui);
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.4;
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background var(--transition-fast),
    border-color var(--transition-fast);
}

.sb-tab:hover {
  color: var(--text-primary);
  background: var(--bg-sunken);
}

.sb-tab.is-active {
  border-bottom-color: var(--brand-primary);
  color: var(--brand-hover);
  font-weight: 600;
}

.sb-tab:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.sb-tab-count {
  min-width: 18px;
  padding: 0 5px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  background: var(--bg-sunken);
  font-family: var(--font-mono);
  font-size: 10px;
  font-variant-numeric: tabular-nums;
  line-height: 15px;
  text-align: center;
  color: var(--text-tertiary);
}

.sb-tab.is-active .sb-tab-count {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.sb-tab-flag {
  padding: 0 5px;
  border-radius: var(--radius-sm);
  background: var(--warning-soft);
  font-size: 10px;
  line-height: 15px;
  color: var(--text-secondary);
}

.sb-panel {
  min-width: 0;
}

.sb-shots {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.sb-shot {
  display: flex;
  align-items: stretch;
  gap: var(--sp-3);
  min-width: 0;
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-panel);
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast);
}

.sb-shot:hover {
  border-color: var(--border-strong);
  background: var(--bg-elevated);
}

.sb-shot:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.sb-shot.is-missing {
  border-color: var(--warning-line);
}

.sb-shot-index {
  display: flex;
  flex: none;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 1px;
  width: 30px;
  padding-right: var(--sp-2);
  border-right: 1px solid var(--border-subtle);
}

.sb-shot-seq {
  font-family: var(--font-mono);
  font-size: 13px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  line-height: 1.2;
  color: var(--text-secondary);
}

.sb-shot-span {
  font-family: var(--font-mono);
  font-size: 10px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.sb-shot-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  justify-content: center;
}

.sb-shot-top {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.sb-type {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 6px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  font-size: 10.5px;
  font-weight: 500;
  line-height: 1.6;
  color: var(--text-secondary);
  white-space: nowrap;
}

.sb-type.is-presenter {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.sb-type.is-broll_image {
  border-color: var(--success-line);
  background: var(--success-soft);
  color: var(--text-primary);
}

.sb-type.is-title_card {
  border-color: var(--warning-line);
  background: var(--warning-soft);
  color: var(--text-primary);
}

.sb-type.is-broll_video {
  border-color: var(--neutral-line);
  background: var(--neutral-soft);
  color: var(--text-primary);
}

.sb-time {
  font-family: var(--font-mono);
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.sb-missing-tag {
  padding: 0 6px;
  border-radius: var(--radius-sm);
  background: var(--warning-soft);
  font-size: 10.5px;
  line-height: 17px;
  color: var(--text-secondary);
}

.sb-summary {
  margin: 0;
  overflow: hidden;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sb-shot-media {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 68px;
}

.sb-thumb {
  display: block;
  width: 64px;
  height: 36px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  object-fit: cover;
  background: var(--bg-elevated);
}

.sb-thumb-fallback {
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 1px;
  border-style: dashed;
  font-size: 9px;
  line-height: 1.1;
  color: var(--text-tertiary);
}

.sb-shot-actions {
  display: flex;
  flex: none;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 4px;
  max-width: 132px;
}

.sb-file-input {
  display: none;
}

.sb-upload {
  display: inline-flex;
  align-items: center;
  min-height: 28px;
  padding: 0 8px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  font-size: 12px;
  line-height: 1;
  color: var(--text-secondary);
  cursor: pointer;
  white-space: nowrap;
  transition:
    border-color var(--transition-fast),
    color var(--transition-fast);
}

.sb-upload:hover {
  border-color: var(--brand-primary);
  color: var(--brand-hover);
}

.sb-upload.is-busy {
  opacity: 0.6;
  cursor: default;
}

/* ---------- 字幕轨 ---------- */

.sb-captions-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2) var(--sp-3);
  flex-wrap: wrap;
  margin-bottom: var(--sp-2);
}

.sb-captions-head-main {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
  min-width: 0;
}

.sb-captions-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}

.sb-captions-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}

.sb-captions-empty {
  margin: 0;
  padding: var(--sp-4) var(--sp-3);
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-md);
  font-size: 12px;
  line-height: 1.6;
  text-align: center;
  color: var(--text-tertiary);
}

.sb-caption-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 240px;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  list-style: none;
}

.sb-caption {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
  padding: 4px 4px 4px var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-panel);
  font-size: 12px;
  color: var(--text-secondary);
  transition: border-color var(--transition-fast);
}

.sb-caption:hover {
  border-color: var(--border-strong);
}

.sb-caption.is-disabled .sb-caption-text {
  text-decoration: line-through;
  color: var(--text-tertiary);
}

.sb-caption-range {
  flex: none;
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.sb-caption-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-primary);
}

.sb-caption-actions {
  display: flex;
  flex: none;
  align-items: center;
  gap: 2px;
}

/* ---------- 合成结果 ---------- */

.sb-output {
  margin-top: var(--sp-3);
  padding: var(--sp-3);
  border: 1px solid var(--brand-line);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.sb-output-info {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-bottom: var(--sp-2);
}

.sb-output-title {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}

.sb-output-meta {
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.sb-output-download {
  margin-left: auto;
}

.sb-output-placeholder {
  margin: 0 0 var(--sp-2);
  padding: 5px 8px;
  border: 1px solid var(--warning-line);
  border-radius: var(--radius-sm);
  background: var(--warning-soft);
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--text-secondary);
}

.sb-output-video {
  display: block;
  width: 100%;
  max-height: 320px;
  aspect-ratio: 16 / 9;
  border-radius: var(--radius);
  background: var(--media-backdrop);
  object-fit: contain;
}

/* ---------- 底部操作条 ---------- */

.sb-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-top: var(--sp-3);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}

.sb-foot-hint {
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-tertiary);
}

.sb-foot-hint.is-warn {
  color: var(--text-secondary);
}

.sb-foot-main {
  display: flex;
  flex: 1 1 220px;
  min-width: 0;
  flex-direction: column;
  gap: var(--sp-2);
}

.sb-render-progress {
  display: flex;
  flex-direction: column;
  gap: 5px;
  max-width: 320px;
}

.sb-render-progress-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  font-size: 12px;
  line-height: 1.5;
}

.sb-render-stage {
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sb-render-meta {
  flex: none;
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
  white-space: nowrap;
}

/* ---------- 弹窗表单 ---------- */

.sb-form {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}

.sb-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.sb-field > span {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}

.sb-field-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--sp-2);
}

.sb-field-row-3 {
  grid-template-columns: 1.05fr 1fr 1fr;
}

.sb-select {
  width: 100%;
  height: 28px;
  padding: 0 8px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  outline: none;
  background: var(--bg-sunken);
  color: var(--text-primary);
  font-family: var(--font-ui);
  font-size: 13px;
  cursor: pointer;
}

.sb-select:hover {
  border-color: var(--text-tertiary);
}

.sb-select:focus-visible {
  border-color: var(--brand-primary);
  box-shadow: 0 0 0 2px var(--brand-soft);
}

.sb-form-error {
  margin: 0;
  padding: 6px 10px;
  border: 1px solid var(--danger-line);
  border-radius: var(--radius);
  background: var(--danger-soft);
  font-size: 12px;
  line-height: 1.55;
  color: var(--danger-text);
}

.sb-form-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
  margin-top: 2px;
}

/* ---------- 响应式 ---------- */

@media (max-width: 768px) {
  .sb-shot {
    flex-wrap: wrap;
  }

  .sb-shot-index {
    flex-direction: row;
    gap: 6px;
    width: auto;
    padding-right: 0;
    border-right: 0;
  }

  .sb-shot-body {
    flex: 1 1 calc(100% - 60px);
  }

  .sb-shot-media {
    order: 3;
    width: 64px;
  }

  .sb-shot-actions {
    order: 4;
    flex: 1;
    max-width: none;
    justify-content: flex-start;
  }

  .sb-output-video {
    max-height: 260px;
  }

  .sb-field-row-3 {
    grid-template-columns: 1fr 1fr;
  }

  .sb-field-row-3 .sb-field:first-child {
    grid-column: 1 / -1;
  }
}

@media (max-width: 480px) {
  .sb-shot-media {
    display: none;
  }

  .sb-shot-body {
    flex-basis: calc(100% - 60px);
  }

  .sb-field-row {
    grid-template-columns: 1fr;
  }
}

@media (prefers-reduced-motion: reduce) {
  .sb-tab,
  .sb-shot,
  .sb-caption,
  .sb-upload {
    transition: none;
  }
}
</style>
