<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  NAlert,
  NButton,
  NIcon,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NSpin,
  useMessage,
} from 'naive-ui'
import { DownloadOutline, RefreshOutline } from '@vicons/ionicons5'
import {
  confirmStoryboard,
  getStoryboard,
  patchShot,
  planStoryboard,
  renderTimeline,
  uploadShotImage,
} from '@/api/digitalStoryboard'
import type {
  RenderTimelineResult,
  Shot,
  ShotPatch,
  ShotType,
  StoryboardPlan,
} from '@/api/digitalStoryboard'
import { mvMediaUrl } from '@/api/mv'

const props = defineProps<{
  taskId: string
  /** 任务停在 awaiting_storyboard_review 时为 true：显示「确认分镜」关口按钮 */
  canConfirm?: boolean
}>()

const emit = defineEmits<{
  (e: 'confirmed'): void
}>()

const message = useMessage()

const SHOT_TYPE_LABELS: Record<ShotType, string> = {
  presenter: '主播',
  broll_image: '插图',
  title_card: '标题卡',
}

const SHOT_TYPE_OPTIONS = [
  { label: '主播', value: 'presenter' },
  { label: '插图', value: 'broll_image' },
  { label: '标题卡', value: 'title_card' },
]

const plan = ref<StoryboardPlan | null>(null)
const loading = ref(false)
const loadError = ref('')
const planning = ref(false)
const rendering = ref(false)
const confirming = ref(false)
const uploadingShotId = ref<string | null>(null)
const renderResult = ref<RenderTimelineResult | null>(null)

const editOpen = ref(false)
const editSaving = ref(false)
const editTarget = ref<Shot | null>(null)
const editForm = reactive({
  shot_type: 'presenter' as ShotType,
  start_ms: 0,
  end_ms: 0,
  script_text: '',
  visual_brief: '',
  caption_text: '',
})

const shots = computed(() => plan.value?.shots ?? [])
const captions = computed(() => plan.value?.captions ?? [])
const hasShots = computed(() => shots.value.length > 0)
const renderVideoUrl = computed(() =>
  renderResult.value ? mvMediaUrl(renderResult.value.output_url) : '',
)
const renderDownloadUrl = computed(() =>
  renderResult.value ? `${mvMediaUrl(renderResult.value.output_url)}?download=1` : '',
)

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : '操作失败，请稍后重试'
}

function shotTypeLabel(type: ShotType): string {
  return SHOT_TYPE_LABELS[type] ?? type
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

function shotSummary(shot: Shot): string {
  return (shot.caption_text || shot.script_text || '').replace(/\s+/g, ' ').trim()
}

function shotThumb(shot: Shot): string {
  if (shot.shot_type === 'presenter' || !shot.image_url) return ''
  return mvMediaUrl(shot.image_url)
}

function replaceShot(updated: Shot): void {
  if (!plan.value) return
  plan.value = {
    ...plan.value,
    shots: plan.value.shots.map((item) => (item.id === updated.id ? updated : item)),
  }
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

async function generatePlan(): Promise<void> {
  if (planning.value) return
  planning.value = true
  try {
    const result = await planStoryboard(props.taskId)
    plan.value = result
    renderResult.value = null
    const count = result.shots?.length ?? 0
    message.success(`已生成 ${count} 个镜头`)
    if (result.source === 'fallback') {
      message.info('未调用模型，已按主播模板生成分镜')
    }
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    planning.value = false
  }
}

async function confirmGate(): Promise<void> {
  if (confirming.value) return
  confirming.value = true
  try {
    await confirmStoryboard(props.taskId)
    message.success('分镜已确认，开始合成成片')
    emit('confirmed')
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    confirming.value = false
  }
}

async function render(): Promise<void> {
  if (rendering.value) return
  rendering.value = true
  try {
    renderResult.value = await renderTimeline(props.taskId, true)
    message.success('成片已合成')
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    rendering.value = false
  }
}

async function onPickImage(shot: Shot, event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  input.value = ''
  if (!file) return
  uploadingShotId.value = shot.id
  try {
    const updated = await uploadShotImage(props.taskId, shot.id, file)
    replaceShot(updated)
    message.success(`第 ${shot.seq} 镜图片已替换`)
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    uploadingShotId.value = null
  }
}

function openEdit(shot: Shot): void {
  editTarget.value = shot
  editForm.shot_type = shot.shot_type
  editForm.start_ms = shot.start_ms
  editForm.end_ms = shot.end_ms
  editForm.script_text = shot.script_text
  editForm.visual_brief = shot.visual_brief
  editForm.caption_text = shot.caption_text
  editOpen.value = true
}

function buildPatch(shot: Shot): ShotPatch {
  const diff: ShotPatch = {}
  if (editForm.shot_type !== shot.shot_type) diff.shot_type = editForm.shot_type
  if (editForm.start_ms !== shot.start_ms) diff.start_ms = editForm.start_ms
  if (editForm.end_ms !== shot.end_ms) diff.end_ms = editForm.end_ms
  if (editForm.script_text !== shot.script_text) diff.script_text = editForm.script_text
  if (editForm.visual_brief !== shot.visual_brief) diff.visual_brief = editForm.visual_brief
  if (editForm.caption_text !== shot.caption_text) diff.caption_text = editForm.caption_text
  return diff
}

async function saveEdit(): Promise<void> {
  const shot = editTarget.value
  if (!shot || editSaving.value) return
  const diff = buildPatch(shot)
  if (!Object.keys(diff).length) {
    editOpen.value = false
    return
  }
  editSaving.value = true
  try {
    const updated = await patchShot(props.taskId, shot.id, diff)
    replaceShot(updated)
    editOpen.value = false
    message.success(`第 ${shot.seq} 镜已更新`)
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    editSaving.value = false
  }
}

watch(
  () => props.taskId,
  () => {
    editOpen.value = false
    void load()
  },
  { immediate: true },
)
</script>

<template>
  <section class="storyboard-panel" aria-label="分镜">
    <header class="sb-head">
      <div class="sb-head-main">
        <h3 class="sb-title">分镜</h3>
        <span v-if="hasShots" class="sb-count">{{ shots.length }} 个镜头</span>
      </div>
      <div class="sb-head-actions">
        <NButton
          v-if="!hasShots"
          size="small"
          type="primary"
          class="btn-brand"
          :loading="planning"
          :disabled="loading"
          @click="generatePlan"
        >
          生成分镜
        </NButton>
        <template v-else>
          <NButton size="small" secondary :loading="planning" @click="generatePlan">
            <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
            重新生成分镜
          </NButton>
          <NButton
            v-if="canConfirm"
            size="small"
            type="primary"
            class="btn-brand"
            :loading="confirming"
            @click="confirmGate"
          >
            确认分镜
          </NButton>
          <NButton
            size="small"
            type="primary"
            class="btn-brand"
            :loading="rendering"
            @click="render"
          >
            合成成片
          </NButton>
        </template>
      </div>
    </header>

    <NSpin :show="loading">
      <NAlert v-if="loadError" type="error" :show-icon="false">
        {{ loadError }}
        <NButton size="tiny" text @click="load">重试</NButton>
      </NAlert>

      <template v-else>
        <p v-if="!hasShots && !loading" class="sb-empty">
          尚未生成分镜。生成后可按镜头编辑文案与时间，并合成口播成片。
        </p>

        <ul v-if="hasShots" class="sb-shots">
          <li v-for="shot in shots" :key="shot.id" class="sb-shot">
            <span class="sb-seq">{{ shot.seq }}</span>
            <img
              v-if="shotThumb(shot)"
              class="sb-thumb"
              :src="shotThumb(shot)"
              :alt="`第 ${shot.seq} 镜素材`"
            />
            <div class="sb-shot-main">
              <div class="sb-shot-meta">
                <span class="sb-type">{{ shotTypeLabel(shot.shot_type) }}</span>
                <span class="sb-time">{{ formatSpan(shot.start_ms, shot.end_ms) }}</span>
              </div>
              <p class="sb-summary" :title="shotSummary(shot)">
                {{ shotSummary(shot) || '（无文案）' }}
              </p>
            </div>
            <div class="sb-shot-actions">
              <NButton size="tiny" secondary @click="openEdit(shot)">编辑</NButton>
              <template v-if="shot.shot_type !== 'presenter'">
                <label
                  class="sb-upload"
                  :class="{ 'is-busy': uploadingShotId === shot.id }"
                >
                  <input
                    type="file"
                    accept=".jpg,.jpeg,.png,.webp"
                    class="sb-file-input"
                    :disabled="uploadingShotId === shot.id"
                    @change="onPickImage(shot, $event)"
                  />
                  {{ uploadingShotId === shot.id ? '上传中…' : '替换图片' }}
                </label>
              </template>
            </div>
          </li>
        </ul>

        <div v-if="renderResult" class="sb-output">
          <div class="sb-output-info">
            <span class="sb-output-title">成片已合成</span>
            <span class="sb-output-meta">
              时长 {{ formatSeconds(renderResult.duration_ms) }} · {{ renderResult.shot_count }} 镜 ·
              {{ renderResult.caption_count }} 条字幕
            </span>
          </div>
          <video
            v-if="renderVideoUrl"
            class="sb-output-video"
            controls
            preload="metadata"
            :src="renderVideoUrl"
          />
          <NButton
            tag="a"
            size="small"
            secondary
            :href="renderDownloadUrl"
            target="_blank"
          >
            <template #icon><NIcon :component="DownloadOutline" :size="14" /></template>
            下载成片
          </NButton>
        </div>

        <div v-if="captions.length" class="sb-captions">
          <div class="sb-captions-head">
            <span class="sb-captions-title">字幕</span>
            <span class="sb-captions-hint">时间仍是估算</span>
          </div>
          <ul class="sb-caption-list">
            <li v-for="cap in captions" :key="cap.id" class="sb-caption">
              <span class="sb-caption-time">{{ formatSpan(cap.start_ms, cap.end_ms) }}</span>
              <span class="sb-caption-text">{{ cap.text }}</span>
            </li>
          </ul>
        </div>
      </template>
    </NSpin>

    <NModal
      v-model:show="editOpen"
      preset="card"
      title="编辑镜头"
      class="sb-edit-modal"
      style="max-width: 520px"
      :mask-closable="false"
    >
      <form class="sb-form" @submit.prevent="saveEdit">
        <label class="sb-field">
          <span>镜头类型</span>
          <NSelect v-model:value="editForm.shot_type" size="small" :options="SHOT_TYPE_OPTIONS" />
        </label>
        <div class="sb-field-row">
          <label class="sb-field">
            <span>开始（毫秒）</span>
            <NInputNumber v-model:value="editForm.start_ms" size="small" :min="0" :step="500" />
          </label>
          <label class="sb-field">
            <span>结束（毫秒）</span>
            <NInputNumber v-model:value="editForm.end_ms" size="small" :min="0" :step="500" />
          </label>
        </div>
        <label class="sb-field">
          <span>口播文案</span>
          <NInput v-model:value="editForm.script_text" type="textarea" :autosize="{ minRows: 2, maxRows: 4 }" />
        </label>
        <label class="sb-field">
          <span>画面说明</span>
          <NInput v-model:value="editForm.visual_brief" type="textarea" :autosize="{ minRows: 2, maxRows: 4 }" />
        </label>
        <label class="sb-field">
          <span>字幕文本</span>
          <NInput v-model:value="editForm.caption_text" size="small" />
        </label>
        <div class="sb-form-actions">
          <NButton size="small" secondary @click="editOpen = false">取消</NButton>
          <NButton size="small" type="primary" class="btn-brand" attr-type="submit" :loading="editSaving">
            保存
          </NButton>
        </div>
      </form>
    </NModal>
  </section>
</template>

<style scoped>
.storyboard-panel {
  margin-top: var(--sp-4);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
  min-width: 0;
}
.sb-head { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2); margin-bottom: var(--sp-3); }
.sb-head-main { display: flex; align-items: baseline; gap: var(--sp-2); min-width: 0; }
.sb-title { margin: 0; font-family: var(--font-display); font-size: 15px; font-weight: 600; color: var(--text-primary); }
.sb-count { font-size: 11px; color: var(--text-tertiary); }
.sb-head-actions { display: flex; align-items: center; gap: var(--sp-2); flex: none; }
.sb-empty { margin: 0; padding: 16px 12px; border: 1px dashed var(--border-subtle); border-radius: var(--radius-md); font-size: 12px; text-align: center; color: var(--text-tertiary); }
.sb-shots { display: flex; flex-direction: column; gap: 6px; margin: 0; padding: 0; list-style: none; }
.sb-shot { display: flex; align-items: center; gap: var(--sp-2); min-width: 0; padding: 6px 8px; border: 1px solid var(--border-subtle); border-radius: var(--radius-md); background: var(--bg-panel); }
.sb-seq { flex: none; width: 20px; font-size: 11px; text-align: center; color: var(--text-tertiary); }
.sb-thumb { flex: none; width: 44px; height: 44px; border-radius: var(--radius); object-fit: cover; background: var(--bg-elevated, var(--bg-panel)); }
.sb-shot-main { display: flex; flex: 1; flex-direction: column; gap: 2px; min-width: 0; }
.sb-shot-meta { display: flex; align-items: center; gap: 6px; font-size: 11px; color: var(--text-secondary); }
.sb-type { color: var(--brand-primary); font-weight: 500; }
.sb-time { font-variant-numeric: tabular-nums; color: var(--text-tertiary); }
.sb-summary { margin: 0; overflow: hidden; font-size: 12px; color: var(--text-primary); text-overflow: ellipsis; white-space: nowrap; }
.sb-shot-actions { display: flex; flex: none; align-items: center; gap: 6px; }
.sb-file-input { display: none; }
.sb-upload { display: inline-flex; align-items: center; padding: 2px 8px; border: 1px solid var(--border-subtle); border-radius: var(--radius); font-size: 12px; color: var(--text-secondary); cursor: pointer; }
.sb-upload:hover { border-color: var(--brand-primary); color: var(--brand-primary); }
.sb-upload.is-busy { opacity: 0.6; cursor: default; }
.sb-output { display: flex; flex-direction: column; gap: var(--sp-2); margin-top: var(--sp-3); padding: var(--sp-2); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); }
.sb-output-info { display: flex; align-items: baseline; gap: var(--sp-2); flex-wrap: wrap; }
.sb-output-title { font-size: 12px; font-weight: 600; color: var(--text-primary); }
.sb-output-meta { font-size: 11px; color: var(--text-tertiary); }
.sb-output-video { width: 100%; max-height: 240px; border-radius: var(--radius); background: var(--bg-elevated, var(--bg-panel)); }
.sb-captions { margin-top: var(--sp-3); }
.sb-captions-head { display: flex; align-items: baseline; gap: var(--sp-2); margin-bottom: 4px; }
.sb-captions-title { font-size: 12px; font-weight: 600; color: var(--text-primary); }
.sb-captions-hint { font-size: 11px; color: var(--text-tertiary); }
.sb-caption-list { display: flex; flex-direction: column; gap: 2px; max-height: 160px; margin: 0; padding: 0; overflow-y: auto; list-style: none; }
.sb-caption { display: flex; gap: var(--sp-2); font-size: 11px; color: var(--text-secondary); }
.sb-caption-time { flex: none; font-variant-numeric: tabular-nums; color: var(--text-tertiary); }
.sb-caption-text { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sb-form { display: flex; flex-direction: column; gap: var(--sp-2); }
.sb-field { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.sb-field > span { font-size: 12px; font-weight: 500; color: var(--text-secondary); }
.sb-field-row { display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-2); }
.sb-form-actions { display: flex; justify-content: flex-end; gap: var(--sp-2); margin-top: 2px; }
</style>
