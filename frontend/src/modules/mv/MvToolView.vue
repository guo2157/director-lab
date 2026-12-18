<script setup lang="ts">
/**
 * MV（音乐转视频）小工具
 *
 * 上传音频（或选用音乐历史）+ 画面风格 + 歌词 + 最多 3 张形象参考图 → 自动生成关键帧，
 * 人工确认后逐段生成视频，最终拼接成片。与作品生产链路完全解耦：
 * 不写资产库、不参与审核、不写 Job。画面风格与歌词均必填，歌词按顺序分配到各分段。
 * 参考文档：docs/music/MV模块开发确认文档.md
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NProgress,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpin,
  useMessage,
} from 'naive-ui'
import {
  ArrowBackOutline,
  CloudUploadOutline,
  CloseOutline,
  DownloadOutline,
  FilmOutline,
  MusicalNotesOutline,
  RefreshOutline,
  TrashOutline,
} from '@vicons/ionicons5'
import { ApiError } from '@/api/client'
import {
  cancelMvTask,
  confirmMvKeyframes,
  createMvTask,
  deleteMvTask,
  getMvMeta,
  getMvTask,
  listMvTasks,
  mvOutputUrl,
  mvSegmentKeyframeUrl,
  mvSegmentVideoUrl,
  regenerateMvKeyframes,
  retryMvSegment,
  retryMvConcatenation,
} from '@/api/mv'
import type { MvMeta, MvSegment, MvTask } from '@/api/mv'
import { getMusicMeta, listMusicTasks } from '@/api/music'
import type { MusicTask } from '@/api/music'
import { getStyleOptions } from '@/api/projects'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const router = useRouter()
const message = useMessage()
const confirm = useConfirmDialog()

const COPYRIGHT_ACK_KEY = 'director-lab.mv.copyright-ack'
const NON_DELETABLE: MvTask['status'][] = [
  'queued',
  'generating_keyframes',
  'generating_segments',
  'concatenating',
]

const meta = ref<MvMeta | null>(null)
const metaLoading = ref(true)
const history = ref<MvTask[]>([])
const historyLoading = ref(false)
const activeTask = ref<MvTask | null>(null)
const submitting = ref(false)

const musicEnabled = ref(false)
const musicTasks = ref<MusicTask[]>([])
const musicLoading = ref(false)

const form = reactive({
  lyrics: '',
  style: null as string | null,
  source: 'upload' as string,
  musicTaskId: null as string | null,
})

const styleOptions = ref<{ label: string; value: string; description?: string }[]>([])
const selectedStyle = computed(() => styleOptions.value.find((item) => item.value === form.style) ?? null)
// 画面风格为必填预设项；后端仍以 theme 字段接收风格标签+描述，兼容旧任务与既有提示词
const composedTheme = computed(() => {
  const style = selectedStyle.value
  if (!style) return ''
  return style.description ? `${style.label}（${style.description}）` : style.label
})

// 程序回显表单时避免触发歌词自动覆盖（选歌时才覆盖）
let syncingForm = false

watch(
  () => form.musicTaskId,
  (id) => {
    if (syncingForm || form.source !== 'music') return
    if (!id) {
      form.lyrics = ''
      return
    }
    const item = musicTasks.value.find((task) => task.id === id)
    form.lyrics = item?.lyrics || ''
  },
)

watch(
  () => form.source,
  (source) => {
    if (syncingForm) return
    if (source === 'music') {
      const item = musicTasks.value.find((task) => task.id === form.musicTaskId)
      form.lyrics = item?.lyrics || ''
    } else {
      form.lyrics = ''
    }
  },
)

interface ReferenceItem {
  file: File
  url: string
}

const audioFile = ref<File | null>(null)
// 本地音频时长（毫秒）；浏览器元数据读取失败时为 null
const audioDurationMs = ref<number | null>(null)
const references = ref<ReferenceItem[]>([])
const audioInputRef = ref<HTMLInputElement | null>(null)
const referenceInputRef = ref<HTMLInputElement | null>(null)
// 当前任务卡：提交或点选历史后把任务台滚入视野
const deckRef = ref<HTMLElement | null>(null)

let pollTimer: ReturnType<typeof setInterval> | null = null
// 记录每个任务上一次已知状态：统一轮询时只在状态真正变化时提示
const lastStatus = new Map<string, MvTask['status']>()
// 当前展开内嵌预览的分段 id（null 表示没有展开）
const previewSegmentId = ref<string | null>(null)

const musicOptions = computed(() => {
  const options = musicTasks.value
    .filter((item) => item.status === 'succeeded' && item.has_audio)
    .map((item) => {
      const title = item.title || (item.lyrics || '').split('\n')[0] || item.id
      const seconds = Math.round((item.duration_ms || 0) / 1000)
      return { label: `${title} · ${seconds} 秒`, value: item.id }
    })
  // 当前任务引用的音乐可能不在最近 20 条历史里：补一条选项，保证下拉能回显歌名
  const referenced = activeTask.value
  if (
    referenced?.audio_source === 'music' &&
    referenced.music_task_id &&
    !options.some((item) => item.value === referenced.music_task_id)
  ) {
    const title = referenced.music_title || referenced.music_task_id
    options.unshift({
      label: `${title} · ${formatDurationMs(referenced.audio_duration_ms)}`,
      value: referenced.music_task_id,
    })
  }
  return options
})

const canSubmit = computed(() => {
  if (!form.style || !composedTheme.value) return false
  if (!form.lyrics.trim()) return false
  if (form.source === 'music') return Boolean(form.musicTaskId)
  return Boolean(audioFile.value)
})

const maxReferences = computed(() => meta.value?.max_references ?? 3)

const successCount = computed(
  () => activeTask.value?.segments.filter((seg) => seg.status === 'succeeded').length ?? 0,
)

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : '操作失败，请稍后重试'
}

function isActive(status: MvTask['status']): boolean {
  return (
    status === 'queued' ||
    status === 'generating_keyframes' ||
    status === 'awaiting_keyframe_confirmation' ||
    status === 'generating_segments' ||
    status === 'concatenating'
  )
}

function isPollingStatus(status: MvTask['status']): boolean {
  return status !== 'awaiting_keyframe_confirmation' && isActive(status)
}

function taskStatusClass(task: MvTask): string {
  if (task.status === 'succeeded') return 'is-succeeded'
  if (task.status === 'failed') return task.error_code === 'cancelled' ? 'is-stale' : 'is-failed'
  if (task.status === 'queued' || task.status === 'awaiting_keyframe_confirmation') return 'is-pending'
  return 'is-generating'
}

function segmentStatusClass(status: MvSegment['status']): string {
  if (status === 'succeeded') return 'is-succeeded'
  if (status === 'failed') return 'is-failed'
  if (status === 'generating_keyframe' || status === 'generating_video') return 'is-generating'
  return 'is-pending'
}

function shortId(id: string): string {
  return id.slice(0, 8)
}

function historyMeta(task: MvTask): string {
  const created = task.created_at
    ? new Date(task.created_at).toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      })
    : '—'
  const parts = [created, formatDurationMs(task.audio_duration_ms), `${task.segment_count} 段`]
  if (task.audio_source === 'music' && task.music_title) parts.push(`音乐「${task.music_title}」`)
  return parts.join(' · ')
}

function revealDeck(): void {
  void nextTick(() => {
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches
    deckRef.value?.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' })
  })
}

function progressPercent(task: MvTask): number {
  return Math.round(Math.max(0, Math.min(1, task.progress)) * 100)
}
// 粗粒度等待区间：只按分段数量估算，不追求精确到秒
const estimateText = computed(() => {
  const task = activeTask.value
  if (!task || !isPollingStatus(task.status)) return ''
  const segments = Math.max(1, task.segment_count || 1)
  const low = Math.max(2, Math.round(segments * 1.5))
  const high = Math.max(low + 2, Math.round(segments * 3))
  return `视显卡性能与分段数量（共 ${segments} 段），预计还需 ${low}–${high} 分钟`
})
function toggleSegmentPreview(seg: MvSegment): void {
  previewSegmentId.value = previewSegmentId.value === seg.id ? null : seg.id
}

// H3 视频帧率固定 24fps（backend/app/mv/media.py FPS），最短合法 124 帧 ≈ 5.17 秒
const H3_FPS = 24
// 短尾段知情提示：尾段不足最短生成档位时，模型仍按最短档位生成再由 FFmpeg 裁剪
const tailSegmentHint = computed(() => {
  const info = meta.value
  const ms = effectiveAudioDurationMs.value
  if (!info || !ms || ms <= 0) return ''
  const sliceMs = Math.round((info.segment_seconds || 15) * 1000)
  const remainder = ms % sliceMs
  if (remainder <= 0) return ''
  const minGenMs = ((info.min_segment_frames || 124) / H3_FPS) * 1000
  if (remainder >= minGenMs) return ''
  const tailSeconds = (remainder / 1000).toFixed(1)
  const minSeconds = (minGenMs / 1000).toFixed(1)
  return `最后一段约 ${tailSeconds} 秒，将按最短档位（约 ${minSeconds} 秒）生成后再裁剪，会多占用少量显卡时间。`
})
const selectedMusicDurationMs = computed(() => {
  if (!form.musicTaskId) return null
  const item = musicTasks.value.find((task) => task.id === form.musicTaskId)
  if (item?.duration_ms) return item.duration_ms
  const referenced = activeTask.value
  if (referenced?.music_task_id === form.musicTaskId) return referenced.audio_duration_ms || null
  return null
})
const effectiveAudioDurationMs = computed(() =>
  form.source === 'music' ? selectedMusicDurationMs.value : audioDurationMs.value,
)

// 提交前的分段预估：仅用于知情提示，实际分段以后端为准
const estimatedSegments = computed(() => {
  const info = meta.value
  const ms = effectiveAudioDurationMs.value
  if (!info || !ms || ms <= 0) return null
  const seconds = Math.max(1, info.segment_seconds || 15)
  return Math.min(info.max_segments, Math.max(1, Math.ceil(ms / (seconds * 1000))))
})

const audioLimitText = computed(() => {
  const info = meta.value
  if (!info) return ''
  return `单个音频不超过 ${Math.round(info.max_audio_bytes / 1024 / 1024)} MB，总时长不超过 ${Math.round(info.max_audio_seconds / 60)} 分钟。`
})

const audioFileMeta = computed(() => {
  const file = audioFile.value
  if (!file) return ''
  const size = formatBytes(file.size)
  return audioDurationMs.value ? `${size} · ${formatDurationMs(audioDurationMs.value)}` : size
})

const planSummary = computed(() => {
  const parts: string[] = []
  if (form.source === 'music') {
    if (form.musicTaskId) {
      const item = musicTasks.value.find((task) => task.id === form.musicTaskId)
      parts.push(item?.title || activeTask.value?.music_title || '已选音乐')
    }
  } else if (audioFile.value) {
    parts.push(audioFile.value.name)
  }
  if (estimatedSegments.value) parts.push(`约 ${estimatedSegments.value} 段视频`)
  if (references.value.length) parts.push(`参考图 ${references.value.length} 张`)
  return parts.join(' · ')
})

function formatDurationMs(ms: number | null): string {
  if (!ms || ms <= 0) return '—'
  const total = Math.round(ms / 1000)
  const minutes = Math.floor(total / 60)
  const seconds = total % 60
  return minutes > 0 ? `${minutes} 分 ${seconds} 秒` : `${seconds} 秒`
}

function formatRange(seg: MvSegment): string {
  const start = Math.round(seg.start_ms / 1000)
  const end = Math.round(seg.end_ms / 1000)
  return `${start}–${end} 秒`
}

function formatBytes(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`
  return `${Math.max(1, Math.round(bytes / 1024))} KB`
}

function loadMeta(): void {
  metaLoading.value = true
  void getMvMeta()
    .then((data) => {
      meta.value = data
    })
    .catch((e) => message.error(errMsg(e)))
    .finally(() => {
      metaLoading.value = false
    })
}

async function loadStyleOptions(): Promise<void> {
  try {
    const data = await getStyleOptions()
    styleOptions.value = (data.visual_styles ?? []).map((item) => ({
      label: item.label,
      value: item.value,
      description: item.description,
    }))
  } catch (e) {
    // 画面风格必填：加载失败时明确提示，避免用户以为没有可选风格
    styleOptions.value = []
    message.error(errMsg(e))
  }
}

function upsertHistory(task: MvTask): void {
  const idx = history.value.findIndex((item) => item.id === task.id)
  if (idx >= 0) history.value.splice(idx, 1, task)
  else history.value.unshift(task)
}

function stopPolling(): void {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function applyTaskUpdate(task: MvTask, notify: boolean): void {
  upsertHistory(task)
  if (activeTask.value?.id === task.id) activeTask.value = task
  if (!isPollingStatus(task.status)) {
    if (notify && task.status === 'succeeded') message.success('MV 成片已生成')
    if (notify && task.status === 'failed') {
      message.error(task.error_message || 'MV 生成失败')
    }
    if (notify && task.status === 'awaiting_keyframe_confirmation') {
      message.info('关键帧已全部生成，请确认后继续生成视频')
    }
    if (notify) void loadHistory()
    // 该任务已结束：仅在没有任何活跃任务时才停止轮询
    if (!history.value.some((item) => isPollingStatus(item.status))) stopPolling()
  }
}

/** 统一轮询：同时刷新全部活跃任务，历史列表的进度条也随之更新 */
function pollActiveTasks(): void {
  const targets = history.value.filter((item) => isPollingStatus(item.status))
  if (!targets.length) {
    stopPolling()
    return
  }
  for (const item of targets) {
    void getMvTask(item.id)
      .then((task) => {
        const prev = lastStatus.get(task.id)
        lastStatus.set(task.id, task.status)
        applyTaskUpdate(task, prev !== undefined && prev !== task.status)
      })
      .catch(() => {
        // 轮询失败不打断：下一轮继续，避免网络抖动导致界面卡死
      })
  }
}

function startPolling(taskId?: string): void {
  if (taskId && !lastStatus.has(taskId)) {
    const known = history.value.find((item) => item.id === taskId)
    if (known) lastStatus.set(taskId, known.status)
  }
  if (pollTimer) return
  if (!history.value.some((item) => isPollingStatus(item.status))) return
  pollTimer = setInterval(pollActiveTasks, 2500)
}

/** 把任务引用的音乐回显到创作参数：让用户明确当前任务引用的是哪首歌 */
function syncFormFromTask(task: MvTask): void {
  if (!musicEnabled.value) return
  if (task.audio_source !== 'music' || !task.music_task_id) return
  const musicChanged = form.musicTaskId !== task.music_task_id
  syncingForm = true
  form.source = 'music'
  form.musicTaskId = task.music_task_id
  syncingForm = false
  if (musicChanged || !form.lyrics.trim()) {
    const item = musicTasks.value.find((entry) => entry.id === task.music_task_id)
    form.lyrics = item?.lyrics || task.lyrics || ''
  }
}

async function loadHistory(): Promise<void> {
  historyLoading.value = true
  try {
    const data = await listMvTasks({ limit: meta.value?.history_limit })
    history.value = data.items
    for (const item of data.items) lastStatus.set(item.id, item.status)
    const pending = data.items.find((item) => isActive(item.status))
    if (pending && (!activeTask.value || !isActive(activeTask.value.status))) {
      activeTask.value = pending
      syncFormFromTask(pending)
    }
    // 只要还有活跃任务就保持轮询：多个排队任务的状态都能自动刷新
    if (data.items.some((item) => isPollingStatus(item.status))) startPolling()
    else stopPolling()
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    historyLoading.value = false
  }
}

async function loadMusicTasks(): Promise<void> {
  musicLoading.value = true
  try {
    const musicMeta = await getMusicMeta()
    musicEnabled.value = musicMeta.enabled
    if (!musicEnabled.value) {
      form.source = 'upload'
      return
    }
    const data = await listMusicTasks({ limit: 20 })
    musicTasks.value = data.items
    // 音乐数据就绪后再回显一次：页面初次加载时历史任务可能先于音乐列表返回
    if (activeTask.value) syncFormFromTask(activeTask.value)
  } catch {
    // 音乐工具不可用时不影响 MV 上传音频路径
    musicEnabled.value = false
    form.source = 'upload'
  } finally {
    musicLoading.value = false
  }
}

function selectTask(task: MvTask): void {
  // 仅切换「当前任务」展示对象，是否轮询由是否存在活跃任务统一决定
  activeTask.value = task
  syncFormFromTask(task)
  if (history.value.some((item) => isPollingStatus(item.status))) startPolling(task.id)
  else stopPolling()
  revealDeck()
}

function triggerAudioSelect(): void {
  if (!meta.value?.enabled) return
  audioInputRef.value?.click()
}

function triggerReferenceSelect(): void {
  if (!meta.value?.enabled) return
  if (references.value.length >= (meta.value?.max_references ?? 3)) {
    message.warning(`最多上传 ${meta.value?.max_references ?? 3} 张参考图`)
    return
  }
  referenceInputRef.value?.click()
}

function pickAudio(event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  if (!localStorage.getItem(COPYRIGHT_ACK_KEY)) {
    confirm({
      title: '音频版权提示',
      message: '请不要上传受版权保护的音频文件。使用第三方音频的版权责任由上传者自行承担，本工具不做版权比对检测。',
      confirmText: '我知道了',
      hideCancel: true,
      danger: false,
      onConfirm: () => {
        localStorage.setItem(COPYRIGHT_ACK_KEY, '1')
      },
    })
  }
  audioFile.value = file
  form.source = 'upload'
  // 读取本地音频时长，用于短尾段知情提示；失败时不影响提交流程
  audioDurationMs.value = null
  const url = URL.createObjectURL(file)
  const probe = new Audio()
  probe.preload = 'metadata'
  probe.onloadedmetadata = () => {
    if (Number.isFinite(probe.duration) && probe.duration > 0) {
      audioDurationMs.value = Math.round(probe.duration * 1000)
    }
    URL.revokeObjectURL(url)
  }
  probe.onerror = () => URL.revokeObjectURL(url)
  probe.src = url
}

function pickReferences(event: Event): void {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  const limit = meta.value?.max_references ?? 3
  for (const file of files) {
    if (references.value.length >= limit) {
      message.warning(`最多上传 ${limit} 张参考图`)
      break
    }
    if (!file.type.startsWith('image/')) {
      message.warning(`参考图 ${file.name} 不是图片文件`)
      continue
    }
    if (file.size > 10 * 1024 * 1024) {
      message.warning(`参考图 ${file.name} 超过 10MB`)
      continue
    }
    references.value.push({ file, url: URL.createObjectURL(file) })
  }
}

function removeReference(index: number): void {
  const item = references.value[index]
  if (item) URL.revokeObjectURL(item.url)
  references.value.splice(index, 1)
}

function clearAudio(): void {
  audioFile.value = null
  audioDurationMs.value = null
}

async function doSubmit(overwriteOldest = false): Promise<void> {
  submitting.value = true
  try {
    const task = await createMvTask({
      theme: composedTheme.value,
      lyrics: form.lyrics.trim(),
      audio: form.source === 'upload' ? audioFile.value : null,
      music_task_id: form.source === 'music' ? form.musicTaskId : null,
      reference_images: references.value.map((item) => item.file),
      overwrite_oldest: overwriteOldest,
    })
    upsertHistory(task)
    activeTask.value = task
    startPolling(task.id)
    message.success('已加入 MV 生成队列')
    audioFile.value = null
    references.value.forEach((item) => URL.revokeObjectURL(item.url))
    references.value = []
    void loadHistory()
    revealDeck()
  } finally {
    submitting.value = false
  }
}

async function submit(): Promise<void> {
  if (!composedTheme.value) {
    message.warning('请选择画面风格')
    return
  }
  if (!form.lyrics.trim()) {
    message.warning(form.source === 'music' ? '所选歌曲没有歌词，请先填写歌词' : '请填写歌词')
    return
  }
  if (form.source === 'upload' && !audioFile.value) {
    message.warning('请选择音频文件')
    return
  }
  if (form.source === 'music' && !form.musicTaskId) {
    message.warning('请选择一条音乐历史')
    return
  }
  if (meta.value && !meta.value.enabled) {
    message.warning('MV 工具未启用')
    return
  }
  try {
    await doSubmit()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'history_limit_reached') {
      const detail = (e.detail && typeof e.detail === 'object' ? e.detail : {}) as Record<string, unknown>
      const oldestTheme = typeof detail.oldest_theme === 'string' ? detail.oldest_theme : ''
      const limit = typeof detail.history_limit === 'number' ? detail.history_limit : meta.value?.history_limit ?? 10
      if (!oldestTheme) {
        message.error('历史记录均为进行中任务，请等待完成或手动删除后再试')
        return
      }
      confirm({
        title: '历史记录已满',
        message: `最多保留 ${limit} 条 MV 记录。是否覆盖最旧记录「${oldestTheme}」并继续生成？`,
        confirmText: '覆盖并生成',
        danger: true,
        onConfirm: async () => {
          try {
            await doSubmit(true)
          } catch (err) {
            message.error(errMsg(err))
          }
        },
      })
      return
    }
    if (e instanceof ApiError && e.code === 'mv_task_running') {
      message.warning('相同内容的 MV 正在生成中，请稍候')
      return
    }
    message.error(errMsg(e))
  }
}

function confirmKeyframes(): void {
  const task = activeTask.value
  if (!task) return
  void confirmMvKeyframes(task.id)
    .then((next) => {
      applyTaskUpdate(next, false)
      startPolling(next.id)
      message.success('已确认关键帧，开始生成分段视频')
    })
    .catch((e) => message.error(errMsg(e)))
}

function regenerateKeyframes(force = false): void {
  const task = activeTask.value
  if (!task) return
  confirm({
    title: '重新生成全部关键帧',
    message: '已生成的关键帧将被清除，并换新种子重新生成全部关键帧（已有成功分段视频的任务不允许整体重生成）。',
    confirmText: '重新生成',
    danger: true,
    onConfirm: async () => {
      try {
        const next = await regenerateMvKeyframes(task.id, force)
        applyTaskUpdate(next, false)
        startPolling(next.id)
        message.success('已重新生成全部关键帧')
      } catch (e) {
        if (e instanceof ApiError && e.code === 'mv_videos_already_succeeded') {
          message.warning('已有分段成功生成视频，请改用「仅重试本段」，避免清空已完成成果')
          return
        }
        if (e instanceof ApiError && e.code === 'mv_keyframe_attempts_exceeded') {
          const detail = (e.detail && typeof e.detail === 'object' ? e.detail : {}) as Record<string, unknown>
          const attempts = typeof detail.attempts === 'number' ? detail.attempts : task.keyframe_regenerate_count
          confirm({
            title: '关键帧已多次重新生成',
            message: `关键帧已重新生成 ${attempts} 次，继续重生成会再次占用显卡时间。`,
            confirmText: '继续重生成',
            danger: true,
            onConfirm: () => regenerateKeyframes(true),
          })
          return
        }
        message.error(errMsg(e))
      }
    },
  })
}

function retrySegment(seg: MvSegment, force = false): void {
  const task = activeTask.value
  if (!task) return
  void retryMvSegment(task.id, seg.id, force)
    .then((next) => {
      applyTaskUpdate(next, false)
      startPolling(next.id)
      message.success(`已重新排队第 ${seg.seq} 段`)
    })
    .catch((e) => {
      if (e instanceof ApiError && e.code === 'mv_attempts_exceeded') {
        const detail = (e.detail && typeof e.detail === 'object' ? e.detail : {}) as Record<string, unknown>
        const attempts = typeof detail.attempts === 'number' ? detail.attempts : seg.attempts
        confirm({
          title: '该分段已多次重试',
          message: `第 ${seg.seq} 段已重试 ${attempts} 次，继续重试会再次提交生成任务。`,
          confirmText: '继续重试',
          danger: true,
          onConfirm: () => retrySegment(seg, true),
        })
        return
      }
      if (e instanceof ApiError && e.code === 'mv_keyframes_incomplete') {
        message.warning('关键帧阶段未完成，请先重新生成全部关键帧')
        return
      }
      message.error(errMsg(e))
    })
}

function retryConcatenation(): void {
  const task = activeTask.value
  if (!task) return
  confirm({
    title: '重新拼接成片',
    message: '将复用已成功生成的全部分段视频，只重跑拼接与混音，不会再占用显卡。',
    confirmText: '重新拼接',
    danger: false,
    onConfirm: async () => {
      try {
        const next = await retryMvConcatenation(task.id)
        applyTaskUpdate(next, false)
        startPolling(next.id)
        message.success('已重新排队拼接')
      } catch (e) {
        if (e instanceof ApiError && e.code === 'mv_segments_incomplete') {
          message.warning('仍有分段未成功生成视频，请先重试这些分段')
          return
        }
        if (e instanceof ApiError && e.code === 'mv_task_cancelled') {
          message.warning('任务已取消，请重新提交')
          return
        }
        message.error(errMsg(e))
      }
    },
  })
}

/** 全部分段视频已成功、失败发生在拼接阶段：此时只有「重新拼接」有意义 */
const concatRecoverable = computed(() => {
  const task = activeTask.value
  if (!task || task.status !== 'failed' || task.error_code === 'cancelled') return false
  if (!task.segments.length) return false
  return task.segments.every((seg) => seg.status === 'succeeded' && seg.has_video)
})

/** 存在失败分段、且关键帧齐全：可走「仅重试本段」 */
const segmentRetryable = computed(() => {
  const task = activeTask.value
  if (!task || task.status !== 'failed' || task.error_code === 'cancelled') return false
  return task.segments.some((seg) => seg.status === 'failed')
})

function cancelTask(): void {
  const task = activeTask.value
  if (!task) return
  confirm({
    title: '取消 MV 生成',
    message: '取消后任务按失败展示，已成功的分段会保留；不会自动继续认领新分段。',
    confirmText: '取消任务',
    danger: true,
    onConfirm: async () => {
      try {
        const next = await cancelMvTask(task.id)
        stopPolling()
        applyTaskUpdate(next, false)
        message.success('已取消任务')
      } catch (e) {
        message.error(errMsg(e))
      }
    },
  })
}

function removeTask(task: MvTask): void {
  confirm({
    title: '删除 MV 记录',
    message: '删除后音频、参考图、关键帧、分段视频与成片都不可恢复。',
    impact: [task.theme.slice(0, 60) || task.id],
    confirmText: '删除',
    danger: true,
    onConfirm: async () => {
      try {
        await deleteMvTask(task.id)
        lastStatus.delete(task.id)
        history.value = history.value.filter((item) => item.id !== task.id)
        if (activeTask.value?.id === task.id) {
          activeTask.value = null
          stopPolling()
        }
        message.success('已删除')
      } catch (e) {
        message.error(errMsg(e))
      }
    },
  })
}

onMounted(() => {
  loadMeta()
  void loadHistory()
  void loadMusicTasks()
  void loadStyleOptions()
})

onBeforeUnmount(() => {
  stopPolling()
  references.value.forEach((item) => URL.revokeObjectURL(item.url))
})
</script>

<template>
  <section class="page mv-page">
    <header class="mv-head">
      <div class="mv-head-row">
        <NButton quaternary circle size="small" aria-label="返回" @click="router.back()">
          <template #icon><NIcon :component="ArrowBackOutline" :size="18" /></template>
        </NButton>
        <h1 class="page-title">MV 视频</h1>
        <span v-if="meta" class="status-tag" :class="meta.enabled ? 'is-succeeded' : 'is-pending'">
          {{ meta.enabled ? '已启用' : '未启用' }}
        </span>
      </div>
    </header>

    <NSpin :show="metaLoading">
      <NAlert v-if="meta && !meta.enabled" type="warning" class="mv-alert" title="MV 工具已关闭">
        MV 工具当前处于关闭状态（后端配置 mv_tool_enabled）。请联系管理员开启后再使用。
      </NAlert>

      <div class="mv-layout">
        <section class="panel-card compose-card" aria-label="创作参数">
          <header class="card-head">
            <h2 class="card-title">创作参数</h2>
            <span v-if="meta" class="card-meta">最多拆成 {{ meta.max_segments }} 段</span>
          </header>

          <NForm
            class="compose-form"
            label-placement="top"
            :show-feedback="false"
            :disabled="!meta?.enabled"
          >
            <NFormItem v-if="musicEnabled" label="音频来源">
              <NRadioGroup v-model:value="form.source" size="small" aria-label="音频来源">
                <NRadioButton value="upload">上传音频</NRadioButton>
                <NRadioButton value="music">音乐历史</NRadioButton>
              </NRadioGroup>
            </NFormItem>

            <NFormItem v-if="form.source === 'upload' || !musicEnabled" label="音频文件">
              <div class="audio-field">
                <input
                  ref="audioInputRef"
                  type="file"
                  accept="audio/*,.wav,.mp3,.flac,.m4a,.aac,.ogg"
                  class="file-input"
                  :disabled="!meta?.enabled"
                  @change="pickAudio"
                />
                <div v-if="audioFile" class="audio-file">
                  <span class="audio-file-icon" aria-hidden="true">
                    <NIcon :component="MusicalNotesOutline" :size="16" />
                  </span>
                  <span class="audio-file-main">
                    <span class="audio-file-name" :title="audioFile.name">{{ audioFile.name }}</span>
                    <span class="audio-file-meta">{{ audioFileMeta }}</span>
                  </span>
                  <NButton size="tiny" secondary :disabled="!meta?.enabled" @click="triggerAudioSelect">更换</NButton>
                  <NButton size="tiny" quaternary type="error" :disabled="!meta?.enabled" @click="clearAudio">移除</NButton>
                </div>
                <button
                  v-else
                  type="button"
                  class="audio-drop"
                  :disabled="!meta?.enabled"
                  @click="triggerAudioSelect"
                >
                  <NIcon :component="CloudUploadOutline" :size="20" />
                  <span class="audio-drop-title">选择音频文件</span>
                  <span class="audio-drop-hint">点击从本地选择音频文件</span>
                </button>
                <p v-if="audioLimitText" class="field-note">{{ audioLimitText }}</p>
              </div>
            </NFormItem>

            <NFormItem v-else label="选择音乐历史">
              <NSelect
                v-model:value="form.musicTaskId"
                :options="musicOptions"
                :loading="musicLoading"
                filterable
                clearable
                placeholder="从已生成的歌曲中选一首"
              />
            </NFormItem>

            <div v-if="tailSegmentHint" class="form-callout" role="status">
              {{ tailSegmentHint }}
            </div>

            <NFormItem>
              <template #label>
                <span class="label-row">
                  <span class="label-text">画面风格</span>
                  <span class="label-meta">必填</span>
                </span>
              </template>
              <div class="field-stack">
                <NSelect
                  v-model:value="form.style"
                  :options="styleOptions"
                  placeholder="选择预设视觉风格"
                />
                <p v-if="selectedStyle?.description" class="field-note">
                  {{ selectedStyle.description }}
                </p>
                <p v-else-if="!styleOptions.length" class="field-note">
                  风格选项加载失败，请刷新页面后重试。
                </p>
              </div>
            </NFormItem>

            <NFormItem>
              <template #label>
                <span class="label-row">
                  <span class="label-text">歌词</span>
                  <span class="label-meta">
                    必填{{
                      form.source === 'music' && form.musicTaskId && form.lyrics.trim()
                        ? ' · 已自动带入，可修改'
                        : ''
                    }}
                  </span>
                </span>
              </template>
              <div class="field-stack">
                <NInput
                  v-model:value="form.lyrics"
                  type="textarea"
                  :autosize="{ minRows: 5, maxRows: 10 }"
                  maxlength="8000"
                  show-count
                  placeholder="粘贴或输入完整歌词；MV 会按歌词顺序大致均分到各分段，生成对应画面"
                />
                <p
                  v-if="form.source === 'music' && form.musicTaskId && !form.lyrics.trim()"
                  class="field-note is-error"
                >
                  歌词必填：请填写歌词，MV 需要根据歌词生成画面。
                </p>
                <p v-else class="field-note">
                  {{
                    form.source === 'music'
                      ? '已自动带入所选歌曲歌词，可按实际演唱内容修改；切换歌曲会覆盖为对应歌词。'
                      : '上传音频没有可读取的歌词，请手动填写或粘贴完整歌词。'
                  }}
                </p>
              </div>
            </NFormItem>

            <NFormItem>
              <template #label>
                <span class="label-row">
                  <span class="label-text">形象参考图</span>
                  <span class="label-meta">可选 · {{ references.length }}/{{ maxReferences }}</span>
                </span>
              </template>
              <div class="reference-block">
                <input
                  ref="referenceInputRef"
                  type="file"
                  accept="image/*"
                  multiple
                  class="file-input"
                  :disabled="!meta?.enabled"
                  @change="pickReferences"
                />
                <div class="reference-grid">
                  <div v-for="(item, index) in references" :key="item.url" class="reference-item">
                    <img :src="item.url" :alt="`参考图 ${index + 1}`" />
                    <button
                      type="button"
                      class="reference-remove"
                      :disabled="!meta?.enabled"
                      :aria-label="`移除参考图 ${index + 1}`"
                      @click="removeReference(index)"
                    >
                      <NIcon :component="CloseOutline" :size="12" />
                    </button>
                  </div>
                  <button
                    v-if="references.length < maxReferences"
                    type="button"
                    class="reference-add"
                    :class="{ 'is-wide': references.length === 0 }"
                    :disabled="!meta?.enabled"
                    @click="triggerReferenceSelect"
                  >
                    <NIcon :component="CloudUploadOutline" :size="18" />
                    <span>{{ references.length === 0 ? '添加参考图' : '添加' }}</span>
                  </button>
                </div>
                <p class="field-note">
                  提供时关键帧与视频都会参考这些形象；未提供时每段首帧会作为视频参考，但跨段形象不保证一致。
                </p>
              </div>
            </NFormItem>
          </NForm>

          <div class="compose-footer">
            <p class="compose-plan" :class="{ 'is-empty': !planSummary }">
              {{ planSummary || '选好音频并选择画面风格、填写歌词后即可生成' }}
            </p>
            <NButton
              type="primary"
              size="small"
              :class="{ 'btn-brand': canSubmit && meta?.enabled }"
              :loading="submitting"
              :disabled="!canSubmit || !meta?.enabled"
              @click="submit"
            >
              生成 MV
            </NButton>
          </div>
        </section>

        <aside class="mv-deck">
          <section ref="deckRef" class="panel-card task-card" aria-label="当前任务">
            <header class="card-head">
              <div class="card-head-main">
                <h2 class="card-title">当前任务</h2>
                <span v-if="activeTask" class="status-tag" :class="taskStatusClass(activeTask)">
                  {{ activeTask.status_label }}
                </span>
              </div>
              <span v-if="activeTask" class="task-id" :title="activeTask.id">
                {{ shortId(activeTask.id) }}
              </span>
            </header>

            <div v-if="!activeTask" class="task-idle">
              <span class="task-idle-icon" aria-hidden="true">
                <NIcon :component="FilmOutline" :size="26" />
              </span>
              <p class="task-idle-title">生成后在这里查看关键帧与成片</p>
              <p class="task-idle-hint">
                先在左侧选好音频、选择画面风格并填入歌词，再点「生成 MV」。关键帧确认、分段进度与最终视频都会出现在这里，也可以从下方历史记录选一条查看。
              </p>
            </div>

            <div v-else class="task-body">
              <p class="task-theme">{{ activeTask.theme }}</p>
              <p class="task-meta">
                <template v-if="activeTask.audio_source === 'music'">
                  {{ activeTask.music_title ? `音乐历史「${activeTask.music_title}」` : '音乐历史' }}
                </template>
                <template v-else>上传音频</template>
                · {{ formatDurationMs(activeTask.audio_duration_ms) }}
                · {{ activeTask.segment_count }} 段 × {{ activeTask.segment_seconds }} 秒
              </p>
              <p v-if="activeTask.queue_position" class="task-queue">
                队列第 {{ activeTask.queue_position }} 位，前方还有
                {{ Math.max(0, activeTask.queue_position - 1) }} 个任务
              </p>
              <p v-if="estimateText" class="task-estimate">{{ estimateText }}</p>

              <div v-if="isActive(activeTask.status)" class="task-progress">
                <div class="progress-line">
                  <span>{{ activeTask.status_label }}</span>
                  <span class="progress-value">{{ progressPercent(activeTask) }}%</span>
                </div>
                <NProgress
                  type="line"
                  :percentage="progressPercent(activeTask)"
                  :show-indicator="false"
                  :height="4"
                />
              </div>

              <NAlert
                v-if="activeTask.status === 'failed'"
                :type="activeTask.error_code === 'cancelled' ? 'default' : 'error'"
                class="task-alert"
                :title="activeTask.error_code === 'cancelled' ? '任务已取消' : '生成失败'"
              >
                {{ activeTask.error_message || activeTask.error_code || '未知错误' }}
              </NAlert>
              <div
                v-if="activeTask.status === 'failed' && activeTask.error_code !== 'cancelled'"
                class="task-actions"
              >
                <NButton
                  v-if="concatRecoverable"
                  type="primary"
                  size="small"
                  class="btn-brand"
                  @click="retryConcatenation"
                >
                  <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                  重新拼接成片
                </NButton>
                <NButton v-else size="small" secondary @click="regenerateKeyframes()">
                  <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                  重新生成全部关键帧
                </NButton>
              </div>
              <p v-if="concatRecoverable" class="task-hint">
                分段视频均已生成成功，重跑拼接只复用已有分段，不会再占用显卡。
              </p>
              <p v-else-if="segmentRetryable" class="task-hint">
                存在失败分段时，在下方分段列表点「仅重试本段」，已成功的分段会被复用。
              </p>

              <template v-if="activeTask.status === 'awaiting_keyframe_confirmation'">
                <NAlert type="info" class="task-alert" title="关键帧已全部生成">
                  逐张检查形象是否符合预期，确认后才会开始生成分段视频；如需调整可重新生成全部关键帧。
                  <template v-if="activeTask.keyframe_regenerate_count > 0">
                    <br />
                    已重新生成 {{ activeTask.keyframe_regenerate_count }} 次（上限
                    {{ activeTask.keyframe_regenerate_limit }} 次，超出需二次确认）。
                  </template>
                </NAlert>
                <div class="keyframe-grid">
                  <figure v-for="seg in activeTask.segments" :key="seg.id" class="keyframe-item">
                    <img
                      v-if="seg.has_keyframe"
                      :src="mvSegmentKeyframeUrl(activeTask.id, seg.id)"
                      :alt="`第 ${seg.seq} 段关键帧`"
                    />
                    <figcaption>
                      <span>第 {{ seg.seq }} 段</span>
                      <span>{{ formatRange(seg) }}</span>
                    </figcaption>
                  </figure>
                </div>
                <div class="task-actions">
                  <NButton type="primary" size="small" class="btn-brand" @click="confirmKeyframes">
                    确认并生成视频
                  </NButton>
                  <NButton size="small" secondary @click="regenerateKeyframes()">
                    <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                    重新生成全部关键帧
                  </NButton>
                </div>
              </template>

              <div v-if="activeTask.segments.length" class="segment-block">
                <div class="segment-head">
                  <h3 class="segment-title">分段进度</h3>
                  <span class="segment-count">成功 {{ successCount }} / {{ activeTask.segment_count }}</span>
                </div>
                <ul class="segment-list">
                  <li v-for="seg in activeTask.segments" :key="seg.id" class="segment-item">
                    <div class="segment-row">
                      <img
                        v-if="seg.has_keyframe"
                        class="segment-thumb"
                        :src="mvSegmentKeyframeUrl(activeTask.id, seg.id)"
                        :alt="`第 ${seg.seq} 段关键帧`"
                      />
                      <div class="segment-main">
                        <div class="segment-title-row">
                          <span class="segment-seq">第 {{ seg.seq }} 段</span>
                          <span class="status-tag" :class="segmentStatusClass(seg.status)">
                            {{ seg.status_label }}
                          </span>
                          <span class="segment-range">{{ formatRange(seg) }}</span>
                          <span v-if="seg.attempts > 0" class="segment-attempts">重试 {{ seg.attempts }} 次</span>
                        </div>
                        <p v-if="seg.description" class="segment-desc">{{ seg.description }}</p>
                        <p v-if="seg.status === 'failed'" class="segment-error">
                          {{ seg.error_message || '生成失败' }}
                        </p>
                      </div>
                      <div class="segment-actions">
                        <NButton
                          v-if="seg.has_video"
                          size="tiny"
                          quaternary
                          @click="toggleSegmentPreview(seg)"
                        >
                          {{ previewSegmentId === seg.id ? '收起' : '预览' }}
                        </NButton>
                        <NButton v-if="seg.status === 'failed'" size="tiny" quaternary @click="retrySegment(seg)">
                          仅重试本段
                        </NButton>
                      </div>
                    </div>
                    <video
                      v-if="seg.has_video && previewSegmentId === seg.id"
                      class="segment-video"
                      controls
                      preload="metadata"
                      :src="mvSegmentVideoUrl(activeTask.id, seg.id)"
                    />
                  </li>
                </ul>
              </div>

              <div v-if="activeTask.has_output" class="output-block">
                <div class="segment-head">
                  <h3 class="segment-title">成片</h3>
                  <span class="segment-count">
                    成片 {{ formatDurationMs(activeTask.output_duration_ms) }} · 音频
                    {{ formatDurationMs(activeTask.audio_duration_ms) }}
                  </span>
                </div>
                <video class="output-video" controls preload="metadata" :src="mvOutputUrl(activeTask.id)" />
                <div class="task-actions">
                  <NButton
                    tag="a"
                    size="small"
                    secondary
                    :href="mvOutputUrl(activeTask.id, true)"
                    target="_blank"
                  >
                    <template #icon><NIcon :component="DownloadOutline" :size="14" /></template>
                    下载成片
                  </NButton>
                </div>
              </div>

              <div v-if="activeTask.can_cancel" class="task-actions task-actions-end">
                <NButton size="small" secondary type="error" @click="cancelTask">取消任务</NButton>
              </div>
            </div>
          </section>

          <section class="panel-card history-card" aria-label="历史记录">
            <header class="card-head">
              <h2 class="card-title">历史记录</h2>
              <span v-if="meta" class="card-meta">{{ history.length }} / {{ meta.history_limit }}</span>
            </header>
            <NSpin :show="historyLoading">
              <div v-if="!history.length" class="history-empty">
                <span class="history-empty-icon" aria-hidden="true">
                  <NIcon :component="FilmOutline" :size="18" />
                </span>
                <div class="history-empty-text">
                  <p class="history-empty-title">还没有 MV 记录</p>
                  <p class="history-empty-hint">生成后在这里回看关键帧与成片。</p>
                </div>
              </div>
              <ul v-else class="history-list">
                <li
                  v-for="task in history"
                  :key="task.id"
                  class="history-item"
                  :class="{ 'is-active': activeTask?.id === task.id }"
                >
                  <div class="history-main">
                    <button
                      type="button"
                      class="history-open"
                      :aria-current="activeTask?.id === task.id ? 'true' : undefined"
                      @click="selectTask(task)"
                    >
                      <span class="history-title-row">
                        <span class="status-tag" :class="taskStatusClass(task)">{{ task.status_label }}</span>
                        <span class="history-theme" :title="task.theme">{{ task.theme }}</span>
                      </span>
                      <span class="history-meta" :title="historyMeta(task)">{{ historyMeta(task) }}</span>
                    </button>
                    <NProgress
                      v-if="isActive(task.status)"
                      type="line"
                      :percentage="progressPercent(task)"
                      :show-indicator="false"
                      :height="3"
                      class="history-progress"
                    />
                  </div>
                  <div class="history-actions">
                    <NButton
                      v-if="task.has_output"
                      size="small"
                      quaternary
                      circle
                      tag="a"
                      :href="mvOutputUrl(task.id, true)"
                      target="_blank"
                      aria-label="下载成片"
                      title="下载成片"
                    >
                      <template #icon><NIcon :component="DownloadOutline" :size="15" /></template>
                    </NButton>
                    <NButton
                      v-if="!NON_DELETABLE.includes(task.status)"
                      size="small"
                      quaternary
                      circle
                      type="error"
                      aria-label="删除记录"
                      title="删除记录"
                      @click="removeTask(task)"
                    >
                      <template #icon><NIcon :component="TrashOutline" :size="15" /></template>
                    </NButton>
                  </div>
                </li>
              </ul>
            </NSpin>
          </section>
        </aside>
      </div>
    </NSpin>
  </section>
</template>

<style scoped>
.mv-page {
  min-width: 0;
}

.mv-head {
  margin-bottom: var(--sp-5);
}

.mv-head-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

.mv-head-row .page-title {
  margin: 0;
}

.mv-alert {
  margin-bottom: var(--sp-4);
}

.mv-layout {
  display: grid;
  grid-template-columns: minmax(0, 420px) minmax(0, 1fr);
  gap: var(--sp-4);
  align-items: start;
}

/* ---------- 卡片通用 ---------- */

.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
  flex-wrap: wrap;
}

.card-head-main {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
  flex-wrap: wrap;
}

.card-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.008em;
  line-height: 1.4;
  color: var(--text-primary);
}

.card-meta {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

/* ---------- 左栏：创作参数 ---------- */

.compose-form {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}

.compose-form :deep(.n-form-item) {
  margin-bottom: 0;
}

.compose-form :deep(.n-form-item-label) {
  padding-bottom: 6px;
}

.compose-form :deep(.n-form-item-label__text) {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-secondary);
}

.label-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  width: 100%;
}

.label-text {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-secondary);
}

.label-meta {
  font-size: 11px;
  font-weight: 400;
  color: var(--text-tertiary);
}

.field-stack {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  width: 100%;
  min-width: 0;
}

.field-note {
  margin: 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-tertiary);
}

.field-note.is-error {
  color: var(--danger-text);
}

.form-callout {
  margin: 0;
  padding: var(--sp-2) var(--sp-3);
  border-left: 2px solid var(--state-warning);
  border-radius: var(--radius-sm);
  background: var(--warning-soft);
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
}

.file-input {
  display: none;
}

.audio-field {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  width: 100%;
  min-width: 0;
}

.audio-drop {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  width: 100%;
  min-height: 104px;
  padding: var(--sp-4);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  color: var(--text-secondary);
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast),
    color var(--transition-fast);
}

.audio-drop:hover {
  border-color: var(--brand-line);
  background: var(--bg-elevated);
  color: var(--text-primary);
}

.audio-drop:disabled,
.audio-drop:disabled:hover,
.reference-add:disabled,
.reference-add:disabled:hover,
.reference-remove:disabled,
.reference-remove:disabled:hover {
  border-color: var(--border-strong);
  background: var(--bg-sunken);
  color: var(--text-disabled);
  cursor: not-allowed;
}

.reference-remove:disabled {
  border-color: transparent;
}

.reference-remove:disabled,
.audio-drop:disabled .audio-drop-title {
  color: var(--text-disabled);
}

.audio-drop:focus-visible,
.reference-add:focus-visible,
.reference-remove:focus-visible,
.history-open:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.audio-drop-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
}

.audio-drop-hint {
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-tertiary);
}

.audio-file {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.audio-file-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: 32px;
  height: 32px;
  border-radius: var(--radius-sm);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.audio-file-main {
  display: flex;
  flex: 1 1 150px;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.audio-file-name {
  overflow: hidden;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.audio-file-meta {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.reference-block {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  width: 100%;
  min-width: 0;
}

.reference-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-2);
}

.reference-item {
  position: relative;
  aspect-ratio: 1;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.reference-item img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.reference-remove {
  position: absolute;
  top: 6px;
  right: 6px;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: var(--scrim);
  color: var(--text-primary);
  cursor: pointer;
}

.reference-remove:hover {
  background: var(--bg-elevated);
}

.reference-add {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  aspect-ratio: 1;
  padding: var(--sp-2);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast),
    color var(--transition-fast);
}

.reference-add.is-wide {
  grid-column: 1 / -1;
  flex-direction: row;
  gap: var(--sp-2);
  aspect-ratio: auto;
  min-height: 84px;
}

.reference-add:hover {
  border-color: var(--brand-line);
  background: var(--bg-elevated);
  color: var(--text-primary);
}

.compose-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-top: var(--sp-5);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}

.compose-plan {
  flex: 1;
  min-width: 0;
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}

.compose-plan.is-empty {
  color: var(--text-tertiary);
}

.compose-footer :deep(.n-button) {
  flex: none;
  min-width: 108px;
}

/* ---------- 右栏：任务台 + 历史 ---------- */

.mv-deck {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
  min-width: 0;
}

.task-card,
.history-card {
  min-width: 0;
}

.history-card {
  padding: var(--sp-4);
}

.history-card .card-head {
  margin-bottom: var(--sp-3);
}

.task-id {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}

.task-idle {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--sp-1);
  min-height: 196px;
  padding: var(--sp-5) var(--sp-4);
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  text-align: center;
}

.task-idle-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  margin-bottom: var(--sp-1);
  border: 1px solid var(--border-subtle);
  border-radius: 50%;
  background: var(--bg-elevated);
  color: var(--text-tertiary);
}

.task-idle-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.008em;
  color: var(--text-primary);
}

.task-idle-hint {
  max-width: 48ch;
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}

.task-body {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.task-theme {
  margin: 0;
  font-size: 14px;
  line-height: 1.6;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}

.task-meta,
.task-estimate {
  margin: 2px 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-tertiary);
  overflow-wrap: anywhere;
}

.task-queue {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
}

.task-progress {
  margin-top: var(--sp-3);
}

.progress-line {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  margin-bottom: var(--sp-1);
  font-size: 12px;
  color: var(--text-secondary);
}

.progress-value {
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}

.task-alert {
  margin-top: var(--sp-3);
}

.task-hint {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}

.task-actions {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-3);
}

.task-actions-end {
  padding-top: var(--sp-4);
  margin-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}

.keyframe-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
  gap: var(--sp-2);
  margin-top: var(--sp-3);
}

.keyframe-item {
  margin: 0;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.keyframe-item img {
  display: block;
  width: 100%;
  aspect-ratio: 16 / 9;
  object-fit: cover;
  background: var(--media-backdrop);
}

.keyframe-item figcaption {
  display: flex;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: 6px var(--sp-2);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.segment-block,
.output-block {
  margin-top: var(--sp-5);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}

.segment-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}

.segment-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.segment-count {
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.segment-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  max-height: 420px;
  margin: 0;
  padding: 0;
  overflow: auto;
  list-style: none;
}

.segment-item {
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.segment-row {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-3);
  flex-wrap: wrap;
}

.segment-thumb {
  flex: none;
  width: 64px;
  height: 36px;
  border-radius: var(--radius-sm);
  object-fit: cover;
  background: var(--media-backdrop);
}

.segment-main {
  flex: 1 1 150px;
  min-width: 0;
}

.segment-title-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

.segment-seq {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.segment-range,
.segment-attempts {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.segment-desc {
  margin: 4px 0 0;
  display: -webkit-box;
  overflow: hidden;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.segment-error {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--danger-text);
  overflow-wrap: anywhere;
}

.segment-actions {
  display: flex;
  flex: none;
  flex-direction: column;
  gap: 2px;
}

.segment-video {
  display: block;
  width: 100%;
  max-height: 260px;
  margin-top: var(--sp-2);
  border-radius: var(--radius-sm);
  background: var(--media-backdrop);
}

.output-video {
  display: block;
  width: 100%;
  max-height: 480px;
  aspect-ratio: 16 / 9;
  border-radius: var(--radius-md);
  background: var(--media-backdrop);
  object-fit: contain;
}

.history-empty {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-2) 0;
}

.history-empty-icon {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border: 1px solid var(--border-subtle);
  border-radius: 50%;
  background: var(--bg-sunken);
  color: var(--text-tertiary);
}

.history-empty-text {
  min-width: 0;
}

.history-empty-title {
  margin: 0;
  font-size: 13px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--text-secondary);
}

.history-empty-hint {
  margin: 2px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-tertiary);
}

.history-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 288px;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  list-style: none;
}

.history-item {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 6px 8px 6px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast);
}

.history-item:hover {
  border-color: var(--border-strong);
  background: var(--bg-elevated);
}

.history-item.is-active {
  border-color: var(--brand-line);
  background: var(--brand-soft);
}

.history-main {
  flex: 1;
  min-width: 0;
}

.history-open {
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  padding: 2px 0;
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.history-title-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}

.history-title-row .status-tag {
  flex: none;
}

.history-theme {
  min-width: 0;
  overflow: hidden;
  font-size: 13px;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-meta {
  display: block;
  overflow: hidden;
  font-size: 11px;
  line-height: 1.45;
  color: var(--text-tertiary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-progress {
  margin-top: var(--sp-1);
}

.history-actions {
  display: flex;
  flex: none;
  align-items: center;
  gap: 2px;
}

@media (max-width: 768px) {
  .mv-layout {
    grid-template-columns: minmax(0, 1fr);
  }

  .compose-card,
  .task-card,
  .history-card {
    padding: var(--sp-4);
  }

  .history-list,
  .segment-list {
    max-height: none;
  }
}

@media (max-width: 480px) {
  .mv-head {
    margin-bottom: var(--sp-4);
  }

  .compose-footer {
    flex-direction: column;
    align-items: stretch;
  }

  .compose-footer :deep(.n-button) {
    width: 100%;
  }

  .audio-file {
    flex-wrap: wrap;
  }

  .keyframe-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .segment-actions {
    flex-direction: row;
    width: 100%;
    justify-content: flex-end;
  }
}
</style>
