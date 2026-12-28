<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { NButton, NProgress } from 'naive-ui'
import { getAudioAssetUrl } from '@/api/audio'
import { getJob } from '@/api/jobs'
import {
  previewVoiceDraft,
  previewVoiceLibraryItem,
  type VoiceLibraryItem,
  type VoicePreviewResult,
} from '@/api/voiceLibrary'

const props = withDefaults(defineProps<{
  voice?: VoiceLibraryItem | null
  draft?: Record<string, unknown> | null
  text?: string
  disabled?: boolean
  block?: boolean
  buttonLabel?: string
  /** 口播页试听：透传当前情绪/语速选项，让试听与生成音频同一口径 */
  emotion?: string | null
  speed?: number | null
}>(), {
  voice: null,
  draft: null,
  text: '',
  disabled: false,
  block: false,
  buttonLabel: '',
  emotion: null,
  speed: null,
})

const emit = defineEmits<{
  start: []
  ready: [result: VoicePreviewResult]
  error: [message: string]
}>()

const audioEl = ref<HTMLAudioElement | null>(null)
const audioUrl = ref('')
const status = ref<'idle' | 'queued' | 'running' | 'ready' | 'failed'>('idle')
const progress = ref(0)
const errorMessage = ref('')
const playing = ref(false)
let timer: ReturnType<typeof setTimeout> | null = null
let requestVersion = 0

const busy = computed(() => status.value === 'queued' || status.value === 'running')
const label = computed(() => {
  if (busy.value) return status.value === 'queued' ? '排队中' : '生成中'
  if (playing.value) return '停止'
  return props.buttonLabel || (props.text?.trim() ? '试听文案' : '试听')
})

function stopTimer() {
  if (timer) clearTimeout(timer)
  timer = null
}

function stopAudio() {
  audioEl.value?.pause()
  playing.value = false
}

function reset() {
  requestVersion += 1
  stopTimer()
  stopAudio()
  audioUrl.value = ''
  status.value = 'idle'
  progress.value = 0
  errorMessage.value = ''
}

function resultAudio(result: VoicePreviewResult | Record<string, unknown> | null | undefined) {
  if (!result) return ''
  const direct = typeof result.audio_url === 'string' ? result.audio_url
    : typeof result.preview_url === 'string' ? result.preview_url : ''
  if (direct) return direct
  const assetId = typeof result.asset_id === 'string' ? result.asset_id : ''
  if (assetId) return getAudioAssetUrl(assetId)
  const resultValue = result.result
  if (resultValue && typeof resultValue === 'object') return resultAudio(resultValue as Record<string, unknown>)
  const assets = Array.isArray(result.assets) ? result.assets as Array<Record<string, unknown>> : []
  const audio = assets.find((asset) => asset.asset_type === 'audio') ?? assets[0]
  return typeof audio?.asset_id === 'string' ? getAudioAssetUrl(audio.asset_id) : ''
}

async function finish(result: VoicePreviewResult, version: number, jobId?: string) {
  if (version !== requestVersion) return
  const url = resultAudio(result)
  if (!url) throw new Error('试听已完成，但未返回音频')
  audioUrl.value = url
  status.value = 'ready'
  progress.value = 100
  // 带上任务 ID：草稿试听保存时后端据此把这段音频直接复用成标准试听缓存
  emit('ready', jobId ? { ...result, job_id: jobId } : result)
  await nextTick()
  try {
    await audioEl.value?.play()
  } catch {
    // 浏览器可能阻止异步自动播放，仍保留播放器供用户手动播放。
  }
}

async function poll(jobId: string, version: number) {
  try {
    const job = await getJob(jobId)
    if (version !== requestVersion) return
    if (['done', 'succeeded'].includes(job.status)) {
      await finish((job.result ?? {}) as VoicePreviewResult, version, jobId)
      return
    }
    if (['failed', 'lost', 'cancelled', 'canceled'].includes(job.status)) {
      throw new Error(job.error_msg || job.error_code || '试听任务未完成')
    }
    status.value = job.status === 'running' ? 'running' : 'queued'
    progress.value = Math.max(0, Math.min(99, job.progress ?? 0))
    timer = setTimeout(() => void poll(jobId, version), 1500)
  } catch (error) {
    if (version !== requestVersion) return
    fail(error)
  }
}

function fail(error: unknown) {
  stopTimer()
  status.value = 'failed'
  errorMessage.value = error instanceof Error ? error.message : '试听失败，请重试'
  emit('error', errorMessage.value)
}

async function preview() {
  if (playing.value) {
    stopAudio()
    return
  }
  reset()
  emit('start')
  const version = requestVersion
  status.value = 'queued'
  try {
    const payload: { text?: string; emotion?: string; speed?: number } = props.text?.trim() ? { text: props.text.trim() } : {}
    if (props.emotion) payload.emotion = props.emotion
    if (props.speed != null) payload.speed = props.speed
    const result = props.voice
      ? await previewVoiceLibraryItem(props.voice.id, payload)
      : await previewVoiceDraft({ ...(props.draft ?? {}), ...payload })
    if (version !== requestVersion) return
    if (result.job_id) {
      await poll(result.job_id, version)
    } else {
      await finish(result, version)
    }
  } catch (error) {
    if (version !== requestVersion) return
    fail(error)
  }
}

watch(() => [props.voice?.id, props.text, props.emotion, props.speed], reset)
onBeforeUnmount(reset)
</script>

<template>
  <div class="voice-preview" :class="{ 'is-block': block }">
    <div class="preview-actions">
      <NButton
        size="small"
        secondary
        :block="block"
        :loading="busy"
        :disabled="disabled || (!voice && !draft)"
        @click="preview"
      >{{ label }}</NButton>
      <span v-if="busy" class="preview-status">{{ status === 'queued' ? '等待合成资源' : '正在合成试听' }}</span>
    </div>
    <NProgress
      v-if="busy"
      type="line"
      :percentage="progress"
      :height="4"
      processing
      :show-indicator="false"
    />
    <p v-if="errorMessage" class="preview-error" role="alert">{{ errorMessage }}</p>
    <audio
      v-if="audioUrl"
      ref="audioEl"
      class="preview-audio"
      :src="audioUrl"
      controls
      preload="metadata"
      @play="playing = true"
      @pause="playing = false"
      @ended="playing = false"
    />
  </div>
</template>

<style scoped>
.voice-preview { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.preview-actions { display: flex; align-items: center; gap: 8px; }
.preview-actions :deep(.n-button) { flex: none; }
.is-block .preview-actions { width: 100%; }
.is-block .preview-actions :deep(.n-button) { width: 100%; }
.preview-status { font-size: 11px; color: var(--text-tertiary); }
.preview-error { margin: 0; font-size: 12px; line-height: 1.5; color: var(--state-danger); }
.preview-audio { display: block; width: 100%; height: 32px; }
</style>
