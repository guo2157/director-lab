<script setup lang="ts">
/**
 * MV（音乐转视频）小工具
 *
 * 上传音频（或选用音乐历史）+ 画面风格 + 全局主题 + 最多 3 张形象参考图 → 自动生成关键帧，
 * 人工确认后逐段生成视频，最终拼接成片。与作品生产链路完全解耦：
 * 不写资产库、不参与审核、不写 Job。
 * 参考文档：docs/music/MV模块开发确认文档.md
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NProgress,
  NRadio,
  NRadioGroup,
  NSelect,
  NSpin,
  NTag,
  useMessage,
} from 'naive-ui'
import {
  ArrowBackOutline,
  CloudUploadOutline,
  CloseOutline,
  DownloadOutline,
  RefreshOutline,
  VideocamOutline,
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
  theme: '',
  style: null as string | null,
  source: 'upload' as string,
  musicTaskId: null as string | null,
})

const styleOptions = ref<{ label: string; value: string; description?: string }[]>([])
const selectedStyle = computed(() => styleOptions.value.find((item) => item.value === form.style) ?? null)
// 画面风格为预设项，提交时与自由氛围文本合并为后端的全局主题，避免改动 MV 数据模型
const composedTheme = computed(() => {
  const parts: string[] = []
  const style = selectedStyle.value
  if (style) parts.push(style.description ? `${style.label}（${style.description}）` : style.label)
  const theme = form.theme.trim()
  if (theme) parts.push(theme)
  return parts.join('。')
})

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
  if (!composedTheme.value) return false
  if (form.source === 'music') return Boolean(form.musicTaskId)
  return Boolean(audioFile.value)
})

const audioSummary = computed(() => {
  if (form.source === 'music') {
    if (!form.musicTaskId) return '未选择音乐历史'
    const item = musicTasks.value.find((t) => t.id === form.musicTaskId)
    if (item) return `${item.title || '未命名歌曲'} · ${formatDurationMs(item.duration_ms)}`
    const referenced = activeTask.value
    if (referenced?.music_task_id === form.musicTaskId) {
      return `${referenced.music_title || form.musicTaskId} · ${formatDurationMs(referenced.audio_duration_ms)}`
    }
    return form.musicTaskId
  }
  if (!audioFile.value) return '未选择音频文件'
  return `${audioFile.value.name} · ${formatBytes(audioFile.value.size)}`
})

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

function tagType(status: MvTask['status']): 'default' | 'info' | 'success' | 'error' | 'warning' {
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'error'
  if (status === 'awaiting_keyframe_confirmation') return 'warning'
  if (isActive(status)) return 'info'
  return 'default'
}

function segmentTagType(status: MvSegment['status']): 'default' | 'info' | 'success' | 'error' {
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'error'
  return 'info'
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

function formatTime(value: string | null): string {
  if (!value) return '—'
  return new Date(value).toLocaleString('zh-CN')
}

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
  } catch {
    // 风格选项加载失败不阻塞 MV：用户仍可只填主题
    styleOptions.value = []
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
  form.source = 'music'
  form.musicTaskId = task.music_task_id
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
}

function triggerAudioSelect(): void {
  audioInputRef.value?.click()
}

function triggerReferenceSelect(): void {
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
  } finally {
    submitting.value = false
  }
}

async function submit(): Promise<void> {
  if (!composedTheme.value) {
    message.warning('请选择画面风格或填写全局主题 / 氛围描述')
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
  <section class="mv-page">
    <header class="mv-head">
      <div class="head-main">
        <NButton quaternary circle size="small" aria-label="返回" @click="router.back()">
          <template #icon><NIcon :component="ArrowBackOutline" :size="18" /></template>
        </NButton>
        <h1 class="page-title">
          <NIcon :component="VideocamOutline" :size="20" aria-hidden="true" />
          MV 视频
        </h1>
        <NTag v-if="meta" size="small" :type="meta.enabled ? 'success' : 'warning'" round>
          {{ meta.enabled ? '已启用' : '未启用' }}
        </NTag>
      </div>
      <p class="head-desc">
        上传音频或选用音乐历史，填写主题，自动生成关键帧与分段视频并拼接成片。独立小工具，不进入作品资产与审核流程。
      </p>
    </header>

    <NSpin :show="metaLoading">
      <NAlert v-if="meta && !meta.enabled" type="warning" class="mb-16" title="MV 工具已关闭">
        MV 工具当前处于关闭状态（后端 `mv_tool_enabled`）。请联系管理员开启后再使用。
      </NAlert>

      <div class="mv-layout">
        <NCard class="panel" title="创作参数" :bordered="true" size="small">
          <NForm label-placement="top" label-width="auto" :disabled="!meta?.enabled">
            <NFormItem label="音频来源">
              <NRadioGroup v-model:value="form.source">
                <NRadio value="upload">上传音频</NRadio>
                <NRadio v-if="musicEnabled" value="music">选用音乐历史</NRadio>
              </NRadioGroup>
            </NFormItem>

            <NFormItem label="音频文件">
              <div class="audio-picker">
                <input
                  ref="audioInputRef"
                  type="file"
                  accept="audio/*,.wav,.mp3,.flac,.m4a,.aac,.ogg"
                  class="file-input"
                  @change="pickAudio"
                />
                <NButton secondary :disabled="form.source !== 'upload'" @click="triggerAudioSelect">
                  <template #icon><NIcon :component="CloudUploadOutline" :size="16" /></template>
                  选择音频文件
                </NButton>
                <span class="audio-summary">{{ audioSummary }}</span>
                <NButton
                  v-if="audioFile && form.source === 'upload'"
                  size="tiny"
                  quaternary
                  type="error"
                  @click="clearAudio"
                >
                  移除
                </NButton>
              </div>
            </NFormItem>

            <NFormItem v-if="musicEnabled" label="音乐历史">
              <NSelect
                v-model:value="form.musicTaskId"
                :options="musicOptions"
                :loading="musicLoading"
                :disabled="form.source !== 'music'"
                filterable
                clearable
                placeholder="选择一首已生成的歌曲"
              />
            </NFormItem>

            <p v-if="meta" class="form-hint">
              单文件不超过 {{ Math.round(meta.max_audio_bytes / 1024 / 1024) }} MB、总时长不超过
              {{ Math.round(meta.max_audio_seconds / 60) }} 分钟，最多拆成 {{ meta.max_segments }} 段。
            </p>
            <p v-if="tailSegmentHint" class="form-hint form-hint-warn">{{ tailSegmentHint }}</p>

            <NFormItem label="画面风格（可选）">
              <NSelect
                v-model:value="form.style"
                :options="styleOptions"
                clearable
                placeholder="选择预设视觉风格；不选则由主题描述决定"
              />
            </NFormItem>
            <p v-if="selectedStyle?.description" class="form-hint">
              {{ selectedStyle.description }}
            </p>

            <NFormItem label="全局主题 / 氛围">
              <NInput
                v-model:value="form.theme"
                type="textarea"
                :autosize="{ minRows: 3, maxRows: 6 }"
                maxlength="2000"
                show-count
                placeholder="例如：夜晚城市漫步，雨后的霓虹灯光，略带忧郁"
              />
            </NFormItem>

            <NFormItem label="形象参考图（可选，最多 3 张）">
              <div class="reference-block">
                <div class="reference-grid">
                  <div v-for="(item, index) in references" :key="item.url" class="reference-item">
                    <img :src="item.url" :alt="`参考图 ${index + 1}`" />
                    <button
                      type="button"
                      class="reference-remove"
                      aria-label="移除参考图"
                      @click="removeReference(index)"
                    >
                      <NIcon :component="CloseOutline" :size="12" />
                    </button>
                  </div>
                  <button
                    v-if="references.length < (meta?.max_references ?? 3)"
                    type="button"
                    class="reference-add"
                    @click="triggerReferenceSelect"
                  >
                    <NIcon :component="CloudUploadOutline" :size="18" />
                    <span>添加</span>
                  </button>
                </div>
                <input
                  ref="referenceInputRef"
                  type="file"
                  accept="image/*"
                  multiple
                  class="file-input"
                  @change="pickReferences"
                />
                <p class="form-hint">
                  提供时关键帧与视频都会使用这些参考图保持一致；未提供时各段形象可能不一致，系统仍会把每段首帧作为视频参考，不是纯文生视频。
                </p>
              </div>
            </NFormItem>

            <NButton type="primary" block :loading="submitting" :disabled="!canSubmit" @click="submit">
              生成 MV
            </NButton>
          </NForm>
        </NCard>

        <div class="right-column">
          <!-- 历史记录放在右栏顶部：当前任务卡在待确认关键帧时会很高，历史记录放下面会被挤出首屏 -->
          <NCard
            class="panel history-panel"
            :title="`历史记录（${history.length}）`"
            :bordered="true"
            size="small"
          >
            <NSpin :show="historyLoading">
              <NEmpty v-if="!history.length" description="还没有 MV 记录" />
              <ul v-else class="history-list">
                <li v-for="task in history" :key="task.id" class="history-item">
                  <div class="history-main">
                    <div class="history-title">
                      <NTag :type="tagType(task.status)" size="small">{{ task.status_label }}</NTag>
                      <span class="history-theme">{{ task.theme }}</span>
                    </div>
                    <div class="history-meta">
                      {{ formatTime(task.created_at) }} · {{ task.segment_count }} 段 ·
                      {{ formatDurationMs(task.audio_duration_ms) }}
                      <template v-if="task.audio_source === 'music' && task.music_title">
                        · 引用音乐：{{ task.music_title }}
                      </template>
                    </div>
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
                    <NButton size="tiny" quaternary @click="selectTask(task)">查看</NButton>
                    <NButton
                      v-if="task.has_output"
                      size="tiny"
                      quaternary
                      tag="a"
                      :href="mvOutputUrl(task.id, true)"
                      target="_blank"
                    >
                      下载
                    </NButton>
                    <NButton
                      v-if="!NON_DELETABLE.includes(task.status)"
                      size="tiny"
                      quaternary
                      type="error"
                      @click="removeTask(task)"
                    >
                      删除
                    </NButton>
                  </div>
                </li>
              </ul>
            </NSpin>
          </NCard>

          <NCard v-if="activeTask" class="panel" title="当前任务" :bordered="true" size="small">
            <div class="task-status">
              <NTag :type="tagType(activeTask.status)" size="small">{{ activeTask.status_label }}</NTag>
              <span class="task-id">{{ activeTask.id }}</span>
              <span v-if="isActive(activeTask.status)" class="task-progress-text">
                {{ progressPercent(activeTask) }}%
              </span>
            </div>
            <div class="task-theme">{{ activeTask.theme }}</div>
            <div class="task-meta">
              {{ formatDurationMs(activeTask.audio_duration_ms) }} ·
              {{ activeTask.segment_count }} 段 × {{ activeTask.segment_seconds }} 秒 ·
              <template v-if="activeTask.audio_source === 'music' && activeTask.music_title">
                引用音乐：{{ activeTask.music_title }}
              </template>
              <template v-else>
                {{ activeTask.audio_source === 'music' ? '音乐历史' : '上传音频' }}
              </template>
            </div>
            <div v-if="activeTask.queue_position" class="task-queue">
              队列位次第 {{ activeTask.queue_position }} 位（含正在处理的任务），前方
              {{ Math.max(0, activeTask.queue_position - 1) }} 个任务
            </div>
            <div v-if="estimateText" class="task-estimate">{{ estimateText }}</div>

            <NProgress
              v-if="isActive(activeTask.status)"
              type="line"
              :percentage="progressPercent(activeTask)"
              :show-indicator="false"
              class="mt-8"
            />

            <NAlert
              v-if="activeTask.status === 'failed'"
              type="error"
              class="mt-8"
              :title="activeTask.error_code || '生成失败'"
            >
              {{ activeTask.error_message || '未知错误' }}
            </NAlert>
            <div
              v-if="activeTask.status === 'failed' && activeTask.error_code !== 'cancelled'"
              class="task-actions"
            >
              <NButton
                v-if="concatRecoverable"
                type="primary"
                size="small"
                @click="retryConcatenation"
              >
                <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                重新拼接成片（复用已有分段）
              </NButton>
              <NButton v-else size="small" secondary @click="regenerateKeyframes()">
                <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                重新生成全部关键帧
              </NButton>
            </div>
            <p v-if="concatRecoverable" class="task-hint">
              分段视频均已生成成功，重跑拼接不会再次占用显卡。
            </p>
            <p v-else-if="segmentRetryable" class="task-hint">
              存在失败分段时，请在下方分段列表点「仅重试本段」，已成功的分段会被复用。
            </p>

            <template v-if="activeTask.status === 'awaiting_keyframe_confirmation'">
              <NAlert type="info" class="mt-8" title="关键帧已全部生成">
                请确认全部关键帧，确认后才会开始生成分段视频。提前确认能避免形象不一致时
                浪费后续视频生成的计算资源，建议逐张检查形象是否符合预期；如需调整可点击
                下方「重新生成全部关键帧」。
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
                  <figcaption>第 {{ seg.seq }} 段 · {{ formatRange(seg) }}</figcaption>
                </figure>
              </div>
              <div class="task-actions">
                <NButton type="primary" size="small" @click="confirmKeyframes">确认并生成视频</NButton>
                <NButton size="small" secondary @click="regenerateKeyframes()">
                  <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                  重新生成全部关键帧
                </NButton>
              </div>
            </template>

            <div v-if="activeTask.segments.length" class="segment-block">
              <div class="segment-head">
                <span class="segment-title">分段进度</span>
                <span class="segment-count">成功 {{ successCount }} / {{ activeTask.segment_count }}</span>
              </div>
              <ul class="segment-list">
                <li v-for="seg in activeTask.segments" :key="seg.id" class="segment-item">
                  <img
                    v-if="seg.has_keyframe"
                    class="segment-thumb"
                    :src="mvSegmentKeyframeUrl(activeTask.id, seg.id)"
                    :alt="`第 ${seg.seq} 段关键帧`"
                  />
                  <div class="segment-main">
                    <div class="segment-title-row">
                      <span class="segment-seq">第 {{ seg.seq }} 段</span>
                      <NTag :type="segmentTagType(seg.status)" size="small">{{ seg.status_label }}</NTag>
                      <span class="segment-range">{{ formatRange(seg) }}</span>
                      <span v-if="seg.attempts > 0" class="segment-attempts">重试 {{ seg.attempts }} 次</span>
                    </div>
                    <p class="segment-desc">{{ seg.description }}</p>
                    <p v-if="seg.status === 'failed'" class="segment-error">
                      {{ seg.error_code ? `[${seg.error_code}] ` : '' }}{{ seg.error_message || '生成失败' }}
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

            <template v-if="activeTask.has_output">
              <video class="output-video" controls preload="metadata" :src="mvOutputUrl(activeTask.id)" />
              <div class="task-meta">
                成片 {{ formatDurationMs(activeTask.output_duration_ms) }} ·
                音频 {{ formatDurationMs(activeTask.audio_duration_ms) }}
              </div>
              <div class="task-actions">
                <NButton tag="a" size="small" secondary :href="mvOutputUrl(activeTask.id, true)" target="_blank">
                  <template #icon><NIcon :component="DownloadOutline" :size="14" /></template>
                  下载成片
                </NButton>
              </div>
            </template>

            <div v-if="activeTask.can_cancel" class="task-actions">
              <NButton size="small" secondary type="error" @click="cancelTask">取消任务</NButton>
            </div>
          </NCard>
        </div>
      </div>
    </NSpin>
  </section>
</template>

<style scoped>
.mv-page {
  min-height: calc(100vh - var(--app-header-height, 64px));
  padding: var(--sp-6) var(--sp-6) var(--sp-16);
  background: var(--bg-base);
  color: var(--text-primary);
}

.mv-head {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  margin-bottom: var(--sp-5);
}

.head-main {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}

.page-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  color: var(--text-primary);
}

.head-desc {
  margin: 0;
  padding-left: 34px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}

.mb-16 {
  margin-bottom: var(--sp-4);
}

.mt-8 {
  margin-top: var(--sp-2);
}

.mv-layout {
  display: grid;
  grid-template-columns: minmax(320px, 420px) minmax(0, 1fr);
  gap: var(--sp-4);
  align-items: start;
}

@media (max-width: 960px) {
  .mv-layout {
    grid-template-columns: 1fr;
  }
}

.panel {
  background: var(--bg-panel);
}

.file-input {
  display: none;
}

.audio-picker {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
  width: 100%;
}

.audio-summary {
  font-size: 12px;
  color: var(--text-secondary);
  word-break: break-all;
}

.form-hint {
  margin: 0 0 var(--sp-3);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}

.form-hint-warn {
  color: var(--warning-text, #d99a00);
}

.reference-block {
  width: 100%;
}

.reference-grid {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

.reference-item {
  position: relative;
  width: 88px;
  height: 88px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  overflow: hidden;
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
  top: 4px;
  right: 4px;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.6);
  color: #fff;
  cursor: pointer;
}

.reference-add {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  width: 88px;
  height: 88px;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
}

.reference-add:hover {
  border-color: var(--brand-hover);
  color: var(--text-primary);
}

.right-column {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
  min-width: 0;
}

.task-status {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

.task-id {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  color: var(--text-tertiary);
}

.task-progress-text {
  margin-left: auto;
  font-size: 12px;
  color: var(--text-secondary);
}

.task-theme {
  margin-top: var(--sp-2);
  font-size: 14px;
  line-height: 1.6;
  color: var(--text-primary);
  word-break: break-word;
}

.task-meta {
  margin-top: var(--sp-1);
  font-size: 12px;
  color: var(--text-tertiary);
}

.task-queue {
  margin-top: var(--sp-1);
  font-size: 12px;
  color: var(--text-secondary);
}

.task-estimate {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-tertiary);
}

.task-hint {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}

.keyframe-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(120px, 1fr));
  gap: var(--sp-2);
  margin-top: var(--sp-3);
}

.keyframe-item {
  margin: 0;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  overflow: hidden;
  background: var(--bg-sunken);
}

.keyframe-item img {
  display: block;
  width: 100%;
  aspect-ratio: 16 / 9;
  object-fit: cover;
}

.keyframe-item figcaption {
  padding: 4px 6px;
  font-size: 11px;
  color: var(--text-tertiary);
}

.task-actions {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-3);
}

.segment-block {
  margin-top: var(--sp-4);
}

.segment-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: var(--sp-2);
}

.segment-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.segment-count {
  font-size: 12px;
  color: var(--text-tertiary);
}

.segment-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  max-height: 420px;
  margin: 0;
  padding: 0;
  list-style: none;
  overflow: auto;
}

.segment-item {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}

.segment-video {
  flex: 0 0 100%;
  width: 100%;
  max-height: 260px;
  border-radius: var(--radius-sm);
  background: #000;
}

.segment-thumb {
  flex: none;
  width: 64px;
  height: 36px;
  border-radius: 4px;
  object-fit: cover;
  background: var(--bg-elevated);
}

.segment-main {
  flex: 1;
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
  color: var(--text-tertiary);
}

.segment-desc {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  margin: 2px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
  overflow: hidden;
}

.segment-error {
  margin: 2px 0 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--danger-text);
}

.segment-actions {
  display: flex;
  flex: none;
  flex-direction: column;
  gap: 2px;
}

.output-video {
  display: block;
  width: 100%;
  max-height: 420px;
  margin-top: var(--sp-3);
  border-radius: var(--radius-sm);
  background: #000;
}

.history-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  margin: 0;
  padding: 0;
  list-style: none;
  /* 上限 10 条时整列会很高，内部滚动保证「当前任务」仍留在首屏附近 */
  max-height: 42vh;
  overflow-y: auto;
}

.history-item {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-2);
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}

.history-main {
  flex: 1;
  min-width: 0;
}

.history-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}

.history-theme {
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-meta {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}

.history-progress {
  margin-top: var(--sp-2);
}

.history-actions {
  display: flex;
  flex: none;
  flex-direction: column;
  gap: 2px;
}
</style>
