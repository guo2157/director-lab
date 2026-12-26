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
  NModal,
  NProgress,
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
  MicOutline,
  MusicalNotesOutline,
  PersonOutline,
  RefreshOutline,
  TrashOutline,
} from '@vicons/ionicons5'
import { ApiError } from '@/api/client'
import {
  burnSingingLrc,
  cancelMvTask,
  confirmMvKeyframes,
  confirmMvMaster,
  createMvTask,
  deleteMvTask,
  generateDigitalAudio,
  getDigitalAudioJob,
  getDigitalCapabilities,
  getMvMeta,
  getMvTask,
  listMvTasks,
  mvMediaUrl,
  mvOutputUrl,
  mvSegmentKeyframeUrl,
  mvSegmentVideoUrl,
  regenerateMvKeyframes,
  regenerateMvMaster,
  regenerateMvSegment,
  retryMvFailedSegments,
  retryMvSegment,
  retryMvConcatenation,
} from '@/api/mv'
import type {
  DigitalAudio,
  DigitalAudioJob,
  DigitalCapabilities,
  MvMeta,
  MvSegment,
  MvTask,
  ReferenceRole,
} from '@/api/mv'
import DigitalStoryboardPanel from './DigitalStoryboardPanel.vue'
import VoicePickerModal from '@/components/voices/VoicePickerModal.vue'
import VoicePreviewControls from '@/components/voices/VoicePreviewControls.vue'
import { listVoiceLibrary, voiceGenderLabel, voiceSourceLabel } from '@/api/voiceLibrary'
import type { VoiceLibraryItem, VoiceSource } from '@/api/voiceLibrary'
import {
  REFERENCE_ROLE_LABELS,
  REFERENCE_ROLE_OPTIONS,
  applyPairDefaultOnAppend,
  applySingleDefaultAfterRemove,
  defaultRoleForAppend,
  maxReferenceCount,
  validateReferenceRoles,
} from './referenceRoles'
import { getMusicMeta, listMusicTasks } from '@/api/music'
import type { MusicTask } from '@/api/music'
import { getStyleOptions } from '@/api/projects'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const props = withDefaults(defineProps<{
  taskType: 'mv' | 'digital' | 'sing'
  embedded?: boolean
  avatarProfileId?: string | null
  avatarProfileName?: string | null
  avatarProfileVoiceId?: string | null
  avatarProfileVisualPrompt?: string | null
  avatarProfileThumbUrl?: string | null
}>(), {
  embedded: false,
  avatarProfileId: null,
  avatarProfileName: null,
  avatarProfileVoiceId: null,
  avatarProfileVisualPrompt: null,
  avatarProfileThumbUrl: null,
})

const emit = defineEmits<{
  'clear-avatar': []
  'open-avatar-library': []
  'meta-change': [meta: MvMeta | null]
}>()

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
  taskType: props.taskType,
  aspectRatio: '16:9' as '16:9' | '9:16' | '1:1',
  keepBgm: false,
  lyrics: '',
  style: null as string | null,
  source: 'upload' as 'upload' | 'music' | 'tts',
  musicTaskId: null as string | null,
  script: '',
  speaker: null as string | null,
  voiceLibraryId: null as string | null,
  emotion: 'friendly_lively',
  speed: 0.75,
  expressionStyle: 'surprise_smile' as 'natural' | 'smile' | 'surprise_smile',
  singingStyle: 'pop' as 'pop' | 'folk' | 'rock' | 'rnb' | 'bel_canto',
  singingMood: 'gentle' as 'happy' | 'sad' | 'gentle' | 'passionate',
  motionLevel: 'subtle' as 'large' | 'subtle' | 'moderate',
  reviewMode: 'manual' as 'manual' | 'auto',
})

// 数字人能力：加载失败时保持 null，控件按现状全部显示
const capabilities = ref<DigitalCapabilities | null>(null)
const selectedVoiceSource = ref<VoiceSource | null>(null)
const ttsCapability = computed(() => {
  if (!capabilities.value || !selectedVoiceSource.value) return null
  return capabilities.value.tts?.[selectedVoiceSource.value] ?? null
})
const ttsSupportsEmotion = computed(() => ttsCapability.value?.supports_emotion !== false)
const ttsSupportsSpeed = computed(() => ttsCapability.value?.supports_speed !== false)
const reviewModeOptions = [
  { label: '手动确认母版', value: 'manual' },
  { label: '自动继续', value: 'auto' },
]

const digitalAudio = ref<DigitalAudio | null>(null)
const generatingAudio = ref(false)
const digitalAudioJob = ref<DigitalAudioJob | null>(null)
let audioRequestId = 0
let disposed = false
const emotionOptions = [
  { label: '亲切活泼 · 知识主播', value: 'friendly_lively' },
  { label: '自然', value: 'neutral' },
  { label: '开心', value: 'happy' },
  { label: '沉稳', value: 'calm' },
  { label: '严肃', value: 'serious' },
]
const speedOptions = [
  { label: '中等偏慢 · 0.75×', value: 0.75 },
  { label: '中等 · 1×', value: 1 },
  { label: '中等偏快 · 1.25×', value: 1.25 },
  { label: '较快 · 1.5×', value: 1.5 },
]
const expressionOptions = [
  { label: '知识点惊讶 · 结尾微笑', value: 'surprise_smile' },
  { label: '自然微笑', value: 'smile' },
  { label: '自然', value: 'natural' },
]
const ratioOptions = [
  { value: '16:9', label: '横屏' },
  { value: '9:16', label: '竖屏' },
  { value: '1:1', label: '方屏' },
]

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
  () => [form.script, form.speaker, form.voiceLibraryId, form.emotion, form.speed],
  () => {
    audioRequestId += 1
    generatingAudio.value = false
    digitalAudioJob.value = null
    digitalAudio.value = null
  },
)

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
  role: ReferenceRole
  roleManual?: boolean
}

const referenceRoleOptions = computed(() => {
  const allowed = capabilities.value?.reference_roles
  if (!allowed?.length) return REFERENCE_ROLE_OPTIONS
  const known = REFERENCE_ROLE_OPTIONS.filter((opt) => allowed.includes(opt.value))
  return known.length ? known : REFERENCE_ROLE_OPTIONS
})

const audioFile = ref<File | null>(null)
// 本地音频时长（毫秒）；浏览器元数据读取失败时为 null
const audioDurationMs = ref<number | null>(null)
const references = ref<ReferenceItem[]>([])
const audioInputRef = ref<HTMLInputElement | null>(null)
const referenceInputRef = ref<HTMLInputElement | null>(null)
const audioDragging = ref(false)
// 当前任务卡：提交或点选历史后把任务台滚入视野
const deckRef = ref<HTMLElement | null>(null)

let pollTimer: ReturnType<typeof setTimeout> | null = null
let polling = false
let historyRequestId = 0
const taskRequestIds = new Map<string, number>()
const pollErrorTasks = new Set<string>()
const retryingSegments = new Set<string>()
const regeneratingSegments = new Set<string>()
const retryingConcat = ref(false)
const retryingAllSegments = ref(false)
const cancellingTaskId = ref<string | null>(null)
const lrcEditorVisible = ref(false)
const lrcText = ref('')
const burningLrc = ref(false)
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

const avatarProfileActive = computed(() => form.taskType === 'digital' && Boolean(props.avatarProfileId))
const avatarProfileDisplayName = computed(() => props.avatarProfileName || props.avatarProfileId || '')
const avatarProfileAppearance = computed(() => (props.avatarProfileVisualPrompt || '').trim())
const avatarProfileInitial = computed(() => avatarProfileDisplayName.value.trim().slice(0, 1) || '数')
const composeHeading = computed(() => form.taskType === 'digital' ? '口播设置' : '创作参数')

// ===== 音色：数字人档案绑定音色 → 自动沿用且不展示选择；未绑定 → 弹窗选音色 =====
const voiceCatalog = ref<VoiceLibraryItem[]>([])
const voicePickerVisible = ref(false)
// 是否「跟随数字人档案的绑定音色」：档案带音色时锁定，用户主动换音色后解除
const voiceFollowsAvatar = ref(false)
// 弹窗是否为「首次定音色」：未绑定音色自动弹出时引导文案不同
const voicePickerFirstRun = ref(false)

const openVoiceList = computed(() =>
  voiceCatalog.value.filter(
    (voice) => voice.enabled !== false && voice.status !== 'disabled' && voice.available !== false,
  ),
)
const effectiveVoice = computed<VoiceLibraryItem | null>(() => {
  if (voiceFollowsAvatar.value) {
    return openVoiceList.value.find((voice) => voice.id === props.avatarProfileVoiceId) ?? null
  }
  return voiceCatalog.value.find((voice) => voice.id === form.voiceLibraryId) ?? null
})
const voiceLocked = computed(() => avatarProfileActive.value && Boolean(props.avatarProfileVoiceId))
const voiceBoundName = computed(() => {
  if (!voiceFollowsAvatar.value) return ''
  return effectiveVoice.value?.name ?? '档案默认音色'
})

async function loadVoiceCatalog(): Promise<VoiceLibraryItem[]> {
  try {
    const data = await listVoiceLibrary()
    voiceCatalog.value = data.items ?? []
  } catch {
    voiceCatalog.value = []
  }
  return voiceCatalog.value
}

// 把某条音色作为当前口播音色写入表单
function applyVoice(voice: VoiceLibraryItem): void {
  form.voiceLibraryId = voice.id
  form.speaker = voice.voice_code || voice.speaker_id || null
  selectedVoiceSource.value = voice.source ?? null
}

// 档案或绑定音色变化：重建音色绑定状态，未绑定时自动弹窗选音色
async function applyAvatarVoiceBinding(): Promise<void> {
  const profileId = props.avatarProfileId
  const voiceId = props.avatarProfileVoiceId
  voiceFollowsAvatar.value = false
  voicePickerVisible.value = false
  voicePickerFirstRun.value = false
  if (form.taskType !== 'digital' || !profileId) return
  await loadVoiceCatalog()
  // 期间档案或绑定音色又变了则丢弃本次结果
  if (props.avatarProfileId !== profileId || props.avatarProfileVoiceId !== voiceId) return
  if (!voiceId) {
    // 未绑定音色：若表单里还没有可用音色，弹窗引导选择
    const usable = form.voiceLibraryId && openVoiceList.value.some((voice) => voice.id === form.voiceLibraryId)
    if (!usable) {
      voicePickerFirstRun.value = true
      voicePickerVisible.value = true
    }
    return
  }
  const voice = openVoiceList.value.find((item) => item.id === voiceId)
  if (!voice) {
    voicePickerFirstRun.value = true
    voicePickerVisible.value = true
    return
  }
  voiceFollowsAvatar.value = true
  applyVoice(voice)
}

function openVoicePicker(): void {
  voicePickerFirstRun.value = false
  voicePickerVisible.value = true
}

function onVoicePicked(voice: VoiceLibraryItem): void {
  voiceFollowsAvatar.value = false
  applyVoice(voice)
  voicePickerVisible.value = false
  voicePickerFirstRun.value = false
  message.success(`已选用音色：${voice.name}`)
}

watch(
  () => [props.avatarProfileId, props.avatarProfileVoiceId] as const,
  () => { void applyAvatarVoiceBinding() },
  { immediate: true },
)

const referenceValidationError = computed(() => form.taskType === 'mv' || avatarProfileActive.value
  ? null
  : validateReferenceRoles(form.taskType, references.value.map((item) => item.role)))

const canSubmit = computed(() => {
  if (form.taskType === 'mv' && (!form.style || !composedTheme.value)) return false
  if (form.taskType === 'mv' && !form.lyrics.trim()) return false
  if (form.taskType !== 'mv' && !avatarProfileActive.value) {
    if (!references.value.length || references.value.length > maxReferences.value) return false
    if (referenceValidationError.value) return false
  }
  if (form.source === 'music') return Boolean(form.musicTaskId)
  if (form.source === 'tts') return Boolean(digitalAudio.value)
  return Boolean(audioFile.value)
})

const maxReferences = computed(() => maxReferenceCount(form.taskType, meta.value?.max_references ?? 3))
const pageTitle = computed(() => form.taskType === 'digital' ? '口播创作' : form.taskType === 'sing' ? '唱歌创作' : 'MV 视频')
const submitLabel = computed(() => form.taskType === 'digital' ? '生成口播视频' : form.taskType === 'sing' ? '生成唱歌视频' : '生成 MV')
const isDigital = computed(() => form.taskType === 'digital')
const creationName = computed(() => isDigital.value ? '口播视频' : form.taskType === 'sing' ? '唱歌视频' : 'MV')
const sourceOptions = computed(() => form.taskType === 'digital'
  ? [
      { value: 'upload' as const, label: '上传音频', icon: CloudUploadOutline },
      { value: 'tts' as const, label: '生成音频', icon: MicOutline },
    ]
  : [
      { value: 'upload' as const, label: '上传音频', icon: CloudUploadOutline },
      { value: 'music' as const, label: '音乐历史', icon: MusicalNotesOutline },
    ])
const emptyTaskHint = computed(() => isDigital.value
  ? '在左侧生成或上传音频，再上传参考图：一张完整画面，或人物图搭配场景 / 道具图。母版确认后每段都复用同一张母版生成口播。'
  : form.taskType === 'sing'
    ? '在左侧上传音频和参考图，再点击「生成唱歌视频」；关键帧生成后先停在「待确认关键帧」，逐段确认后才生成视频。进度与成片都在这里查看。'
    : '先在左侧选好音频、选择画面风格并填入歌词，再点「生成 MV」。关键帧确认、分段进度与最终视频都会出现在这里，也可以从下方历史记录选一条查看。')
const historyEmptyText = computed(() => `还没有${creationName.value}记录`)
const historyEmptyHint = computed(() => form.taskType === 'mv'
  ? '生成后在这里回看关键帧与成片。'
  : `生成后在这里查看${creationName.value}。`)
const referenceCount = computed(() => references.value.length)
const submitPlanHint = computed(() => isDigital.value
  ? avatarProfileActive.value
    ? '已使用数字人档案，准备好音频后即可提交'
    : '准备音频，并上传完整画面，或人物图（可再带场景 / 道具）后即可提交'
  : form.taskType === 'sing'
    ? '上传音频和 1–2 张参考图（1 张融合画面优先，或场景图 + 角色图）后即可提交'
    : '选好音频并选择画面风格、填写歌词后即可生成')

const successCount = computed(
  () => activeTask.value?.segments.filter((seg) => seg.status === 'succeeded').length ?? 0,
)

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : '操作失败，请稍后重试'
}

function isActive(status: MvTask['status']): boolean {
  return (
    status === 'queued' ||
    status === 'generating_assets' ||
    status === 'generating_keyframes' ||
    status === 'awaiting_master_confirmation' ||
    status === 'awaiting_keyframe_confirmation' ||
    status === 'generating_segments' ||
    status === 'awaiting_storyboard_review' ||
    status === 'concatenating'
  )
}

function isPollingStatus(status: MvTask['status']): boolean {
  return (
    status !== 'awaiting_keyframe_confirmation' &&
    status !== 'awaiting_master_confirmation' &&
    status !== 'awaiting_storyboard_review' &&
    isActive(status)
  )
}

function taskStatusClass(task: MvTask): string {
  if (task.status === 'succeeded') return 'is-succeeded'
  if (task.status === 'failed') return task.error_code === 'cancelled' ? 'is-stale' : 'is-failed'
  if (
    task.status === 'queued' ||
    task.status === 'awaiting_keyframe_confirmation' ||
    task.status === 'awaiting_master_confirmation' ||
    task.status === 'awaiting_storyboard_review'
  ) return 'is-pending'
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
  const multiplier = task.task_type === 'digital' ? 3 : 1.5
  const low = Math.max(2, Math.round(segments * multiplier))
  const high = Math.max(low + 2, Math.round(segments * multiplier * 2))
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
const effectiveAudioDurationMs = computed(() => {
  if (form.source === 'tts') return digitalAudio.value?.duration_ms ?? null
  return form.source === 'music' ? selectedMusicDurationMs.value : audioDurationMs.value
})

const maxSegments = computed(() => isDigital.value
  ? meta.value?.digital_max_segments ?? 60
  : meta.value?.max_segments ?? 20)
const maxAudioSeconds = computed(() => {
  const info = meta.value
  if (!info) return isDigital.value ? 600 : 300
  const configured = isDigital.value ? info.digital_max_audio_seconds : info.max_audio_seconds
  return Math.min(configured, maxSegments.value * info.segment_seconds)
})
const maxAudioBytes = computed(() => isDigital.value
  ? meta.value?.digital_max_audio_bytes ?? 200 * 1024 * 1024
  : meta.value?.max_audio_bytes ?? 100 * 1024 * 1024)

// 提交前的分段预估：仅用于知情提示，实际分段以后端为准
const estimatedSegments = computed(() => {
  const info = meta.value
  const ms = effectiveAudioDurationMs.value
  if (!info || !ms || ms <= 0) return null
  const seconds = Math.max(1, info.segment_seconds || 10)
  return Math.min(maxSegments.value, Math.max(1, Math.ceil(ms / (seconds * 1000))))
})

const audioLimitText = computed(() => {
  if (!maxAudioBytes.value || !maxAudioSeconds.value) return ''
  return `单个音频不超过 ${Math.round(maxAudioBytes.value / 1024 / 1024)} MB，总时长不超过 ${Math.round(maxAudioSeconds.value / 60)} 分钟。`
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
  } else if (form.source === 'tts') {
    if (digitalAudio.value) parts.push(`口播音频 ${formatDurationMs(digitalAudio.value.duration_ms)}`)
  } else if (audioFile.value) {
    parts.push(audioFile.value.name)
  }
  if (estimatedSegments.value) parts.push(`约 ${estimatedSegments.value} 段视频`)
  if (avatarProfileActive.value) parts.push(`数字人档案 ${avatarProfileDisplayName.value}`)
  else if (references.value.length) parts.push(`参考图 ${references.value.length} 张`)
  return parts.join(' · ')
})

function formatDurationMs(ms: number | null): string {
  if (ms === null || ms < 0) return '—'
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
      emit('meta-change', data)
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
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function applyTaskUpdate(task: MvTask, notify: boolean): void {
  upsertHistory(task)
  if (activeTask.value?.id === task.id) activeTask.value = task
  if (!isPollingStatus(task.status)) {
    if (notify && task.status === 'succeeded') message.success(`${creationName.value}已生成`)
    if (notify && task.status === 'failed') {
      message.error(task.error_message || `${creationName.value}生成失败`)
    }
    if (notify && task.status === 'awaiting_keyframe_confirmation') {
      message.info('关键帧已全部生成，请确认后继续生成视频')
    }
    if (notify && task.status === 'awaiting_master_confirmation') {
      message.info('数字人母版已生成，请确认后继续生成视频')
    }
    // 该任务已结束：仅在没有任何活跃任务时才停止轮询
    if (!history.value.some((item) => isPollingStatus(item.status))) stopPolling()
  }
}

async function onStoryboardConfirmed(): Promise<void> {
  const task = activeTask.value
  if (!task) return
  try {
    const fresh = await getMvTask(task.id)
    applyTaskUpdate(fresh, false)
    if (isPollingStatus(fresh.status)) startPolling(fresh.id)
  } catch (e) {
    message.error(errMsg(e))
  }
}

/** 单轮请求全部结束后再安排下一轮，避免慢请求重叠和旧响应覆盖新状态。 */
async function pollActiveTasks(): Promise<void> {
  if (disposed || polling) return
  const targets = history.value.filter((item) => isPollingStatus(item.status))
  if (!targets.length) {
    stopPolling()
    return
  }
  polling = true
  try {
    await Promise.all(targets.map(async (item) => {
      const requestId = (taskRequestIds.get(item.id) ?? 0) + 1
      taskRequestIds.set(item.id, requestId)
      try {
        const task = await getMvTask(item.id)
        if (disposed || taskRequestIds.get(item.id) !== requestId) return
        pollErrorTasks.delete(item.id)
        const prev = lastStatus.get(task.id)
        lastStatus.set(task.id, task.status)
        applyTaskUpdate(task, prev !== undefined && prev !== task.status)
      } catch (e) {
        if (disposed || taskRequestIds.get(item.id) !== requestId || pollErrorTasks.has(item.id)) return
        pollErrorTasks.add(item.id)
        message.error(`任务进度刷新失败，将自动重试：${errMsg(e)}`)
      }
    }))
  } finally {
    polling = false
    if (!disposed && pollTimer !== null) {
      pollTimer = setTimeout(() => void pollActiveTasks(), 2500)
    }
  }
}

function startPolling(taskId?: string): void {
  if (disposed) return
  if (taskId && !lastStatus.has(taskId)) {
    const known = history.value.find((item) => item.id === taskId)
    if (known) lastStatus.set(taskId, known.status)
  }
  if (pollTimer !== null || !history.value.some((item) => isPollingStatus(item.status))) return
  pollTimer = setTimeout(() => void pollActiveTasks(), 0)
}

/** 仅回显 MV 的音乐选择；口播与唱歌的历史数据只在右侧任务卡展示。 */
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
  const requestId = ++historyRequestId
  historyLoading.value = true
  try {
    const data = await listMvTasks({ limit: meta.value?.history_limit, task_type: form.taskType })
    if (disposed || requestId !== historyRequestId) return
    const items = data.items
    history.value = items
    for (const item of items) lastStatus.set(item.id, item.status)
    const pending = items.find((item) => isActive(item.status))
    if (pending && (!activeTask.value || !isActive(activeTask.value.status))) {
      activeTask.value = pending
      syncFormFromTask(pending)
    }
    // 只要还有活跃任务就保持轮询：多个排队任务的状态都能自动刷新
    if (items.some((item) => isPollingStatus(item.status))) startPolling()
    else stopPolling()
  } catch (e) {
    if (!disposed && requestId === historyRequestId) message.error(errMsg(e))
  } finally {
    if (requestId === historyRequestId) historyLoading.value = false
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
  // 仅切换「当前任务」展示对象，不清空左侧尚未提交的创作草稿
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
  if (references.value.length >= maxReferences.value) {
    message.warning(`最多上传 ${maxReferences.value} 张参考图`)
    return
  }
  referenceInputRef.value?.click()
}

function pickAudio(event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) void applyAudioFile(file)
}

function dropAudio(event: DragEvent): void {
  audioDragging.value = false
  if (!meta.value?.enabled) return
  const file = event.dataTransfer?.files?.[0]
  if (file) void applyAudioFile(file)
}

async function applyAudioFile(file: File): Promise<void> {
  const extension = file.name.split('.').pop()?.toLowerCase()
  if (!extension || !['mp3', 'wav', 'm4a', 'aac', 'flac'].includes(extension)) {
    message.warning('音频格式不支持，仅接受 mp3 / wav / m4a / aac / flac')
    return
  }
  if (!file.size) {
    message.warning('音频文件为空')
    return
  }
  if (file.size > maxAudioBytes.value) {
    message.warning(`音频文件超过 ${Math.round(maxAudioBytes.value / 1024 / 1024)}MB 上限`)
    return
  }
  if (!localStorage.getItem(COPYRIGHT_ACK_KEY)) {
    confirm({
      title: '音频版权提示',
      message: '请不要上传受版权保护的音频文件。使用第三方音频的版权责任由上传者自行承担，本工具不做版权比对检测。',
      confirmText: '我知道了',
      hideCancel: true,
      danger: false,
      onConfirm: () => localStorage.setItem(COPYRIGHT_ACK_KEY, '1'),
    })
  }
  const url = URL.createObjectURL(file)
  try {
    const durationMs = await new Promise<number>((resolve, reject) => {
      const probe = new Audio()
      probe.preload = 'metadata'
      probe.onloadedmetadata = () => Number.isFinite(probe.duration) && probe.duration > 0
        ? resolve(Math.round(probe.duration * 1000))
        : reject(new Error('无法读取音频时长'))
      probe.onerror = () => reject(new Error('音频无法解析，请确认文件可正常播放'))
      probe.src = url
    })
    if (durationMs > maxAudioSeconds.value * 1000) {
      message.warning(`音频时长超过 ${Math.round(maxAudioSeconds.value / 60)} 分钟上限，请裁短后重试`)
      return
    }
    audioFile.value = file
    audioDurationMs.value = durationMs
    form.source = 'upload'
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    URL.revokeObjectURL(url)
  }
}

function readImageSize(file: File): Promise<{ width: number; height: number }> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file)
    const image = new Image()
    image.onload = () => {
      URL.revokeObjectURL(url)
      resolve({ width: image.naturalWidth, height: image.naturalHeight })
    }
    image.onerror = () => {
      URL.revokeObjectURL(url)
      reject(new Error('参考图无法解析，请换一张图片'))
    }
    image.src = url
  })
}

async function pickReferences(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  const limit = maxReferences.value
  for (const file of files) {
    if (references.value.length >= limit) {
      message.warning(`最多上传 ${limit} 张参考图`)
      break
    }
    const extension = file.name.split('.').pop()?.toLowerCase()
    if (!extension || !['jpg', 'jpeg', 'png', 'webp'].includes(extension)) {
      message.warning(`参考图 ${file.name} 格式不支持，仅接受 jpg / png / webp`)
      continue
    }
    if (!file.size || file.size > 10 * 1024 * 1024) {
      message.warning(`参考图 ${file.name}${file.size ? ' 超过 10MB' : ' 为空'}`)
      continue
    }
    try {
      const { width, height } = await readImageSize(file)
      if (Math.min(width, height) < 256) {
        message.warning(`参考图 ${file.name} 短边需不小于 256px`)
        continue
      }
      const ratio = width / height
      if (ratio < 0.4 || ratio > 2.5) {
        message.warning(`参考图 ${file.name} 宽高比需在 0.4–2.5 之间`)
        continue
      }
      const role = defaultRoleForAppend(form.taskType, references.value)
      applyPairDefaultOnAppend(form.taskType, references.value)
      references.value.push({ file, url: URL.createObjectURL(file), role, roleManual: false })
    } catch (e) {
      message.error(errMsg(e))
    }
  }
}

function setReferenceRole(index: number, role: ReferenceRole): void {
  const item = references.value[index]
  if (!item) return
  item.role = role
  item.roleManual = true
}

function removeReference(index: number): void {
  const item = references.value[index]
  if (item) URL.revokeObjectURL(item.url)
  references.value.splice(index, 1)
  applySingleDefaultAfterRemove(form.taskType, references.value)
}

function clearAudio(): void {
  audioFile.value = null
  audioDurationMs.value = null
}

async function doGenerateDigitalAudio() {
  if (generatingAudio.value) return
  if (!form.script.trim()) {
    message.warning('请输入口播文案')
    return
  }
  if (!form.voiceLibraryId || !form.speaker) {
    message.warning('请选择口播音色')
    return
  }
  const requestId = ++audioRequestId
  const payload = {
    text: form.script,
    voice_library_id: form.voiceLibraryId,
    voice_code: form.speaker,
    speaker: form.speaker,
    emotion: form.emotion,
    speed: form.speed,
  }
  generatingAudio.value = true
  digitalAudio.value = null
  digitalAudioJob.value = null
  const deadline = Date.now() + 10 * 60 * 1000
  try {
    const { job_id } = await generateDigitalAudio(payload)
    while (!disposed && requestId === audioRequestId) {
      if (Date.now() >= deadline) throw new Error('口播音频生成超时，请稍后重试')
      const job = await getDigitalAudioJob(job_id)
      if (disposed || requestId !== audioRequestId) return
      digitalAudioJob.value = job
      if (job.status === 'failed') throw new Error(job.error || '口播音频生成失败')
      if (job.status === 'succeeded') {
        if (!job.result) throw new Error('口播音频产物缺失，请重新生成')
        digitalAudio.value = job.result
        message.success('口播音频已生成，可试听后提交')
        return
      }
      await new Promise((resolve) => setTimeout(resolve, 1000))
    }
  } catch (error) {
    if (disposed || requestId !== audioRequestId) return
    digitalAudioJob.value = {
      status: 'failed',
      stage: '生成失败',
      progress: null,
      elapsed_ms: digitalAudioJob.value?.elapsed_ms ?? 0,
      error: errMsg(error),
    }
    message.error(errMsg(error))
  } finally {
    if (requestId === audioRequestId) generatingAudio.value = false
  }
}

async function doSubmit(overwriteOldest = false): Promise<void> {
  if (submitting.value || disposed) return
  submitting.value = true
  try {
    const useAvatarProfile = form.taskType === 'digital' && avatarProfileActive.value
    const task = await createMvTask({
      theme: composedTheme.value,
      lyrics: form.taskType === 'digital' ? form.script.trim() : form.lyrics.trim(),
      audio: form.source === 'upload' ? audioFile.value : null,
      music_task_id: form.source === 'music' ? form.musicTaskId : null,
      generated_audio_id: form.source === 'tts' ? digitalAudio.value?.audio_id : null,
      voice_library_id: form.source === 'tts' ? form.voiceLibraryId : null,
      reference_images: useAvatarProfile ? undefined : references.value.map((item) => item.file),
      // MV 参考图沿用旧语义（仅形象参考），digital / sing 显式带上角色清单；使用档案时不再发送参考图
      reference_roles: form.taskType === 'mv' || useAvatarProfile
        ? undefined
        : references.value.map((item) => item.role),
      avatar_profile_id: useAvatarProfile ? props.avatarProfileId : undefined,
      review_mode: form.taskType === 'digital' ? form.reviewMode : undefined,
      task_type: form.taskType,
      aspect_ratio: form.aspectRatio,
      audio_ref_enabled: form.taskType !== 'mv',
      keep_bgm: form.taskType === 'sing' ? form.keepBgm : false,
      expression_style: form.taskType === 'digital' ? form.expressionStyle as 'natural' | 'smile' | 'surprise_smile' : 'natural',
      singing_style: form.taskType === 'sing' ? form.singingStyle as 'pop' | 'folk' | 'rock' | 'rnb' | 'bel_canto' : undefined,
      singing_mood: form.taskType === 'sing' ? form.singingMood as 'gentle' | 'happy' | 'sad' | 'passionate' : undefined,
      motion_level: form.taskType === 'sing' ? form.motionLevel as 'subtle' | 'moderate' | 'large' : undefined,
      overwrite_oldest: overwriteOldest,
    })
    if (disposed) return
    upsertHistory(task)
    activeTask.value = task
    startPolling(task.id)
    message.success(`已加入${creationName.value}生成队列`)
    audioFile.value = null
    audioDurationMs.value = null
    void loadHistory()
    revealDeck()
  } finally {
    submitting.value = false
  }
}

async function submit(): Promise<void> {
  if (submitting.value) return
  if (form.taskType === 'mv' && !composedTheme.value) {
    message.warning('请选择画面风格')
    return
  }
  if (form.taskType === 'mv' && !form.lyrics.trim()) {
    message.warning(form.source === 'music' ? '所选歌曲没有歌词，请先填写歌词' : '请填写歌词')
    return
  }
  if (form.taskType === 'digital' && !avatarProfileActive.value) {
    const error = validateReferenceRoles('digital', references.value.map((item) => item.role))
    if (error) {
      message.warning(error)
      return
    }
    if (references.value.length > maxReferences.value) {
      message.warning(`参考图最多 ${maxReferences.value} 张`)
      return
    }
  }
  if (form.taskType === 'sing') {
    if (references.value.length < 1 || references.value.length > 2) {
      message.warning('请上传 1–2 张人物 / 场景参考图')
      return
    }
  }
  if (form.source === 'upload' && !audioFile.value) {
    message.warning('请选择音频文件')
    return
  }
  if (form.source === 'music' && !form.musicTaskId) {
    message.warning('请选择一条音乐历史')
    return
  }
  if (form.source === 'tts' && !digitalAudio.value) {
    message.warning('请先生成口播音频')
    return
  }
  if (effectiveAudioDurationMs.value && effectiveAudioDurationMs.value > maxAudioSeconds.value * 1000) {
    message.warning(`音频时长超过 ${Math.round(maxAudioSeconds.value / 60)} 分钟上限，请裁短后重试`)
    return
  }
  if (meta.value && !meta.value.enabled) {
    message.warning(`${creationName.value}工具未启用`)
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
        message: `最多保留 ${limit} 条${creationName.value}记录。是否覆盖最旧记录「${oldestTheme}」并继续生成？`,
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
      message.warning(`相同内容的${creationName.value}正在生成中，请稍候`)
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

const confirmingMaster = ref(false)
const regeneratingMaster = ref(false)

function confirmMaster(): void {
  const task = activeTask.value
  if (!task || confirmingMaster.value) return
  confirmingMaster.value = true
  void confirmMvMaster(task.id)
    .then((next) => {
      applyTaskUpdate(next, false)
      startPolling(next.id)
      message.success('已确认数字人母版，开始生成分段视频')
    })
    .catch((e) => message.error(errMsg(e)))
    .finally(() => {
      confirmingMaster.value = false
    })
}

function regenerateMaster(force = false): void {
  const task = activeTask.value
  if (!task || regeneratingMaster.value) return
  const run = () => {
    regeneratingMaster.value = true
    void regenerateMvMaster(task.id, force)
      .then((next) => {
        applyTaskUpdate(next, false)
        startPolling(next.id)
        message.success('已重新生成数字人母版')
      })
      .catch((e) => message.error(errMsg(e)))
      .finally(() => {
        regeneratingMaster.value = false
      })
  }
  if (force) {
    run()
    return
  }
  confirm({
    title: '重新生成数字人母版',
    message: '已生成的母版与关键帧将被清除，并换新种子重新生成母版；确认前不会开始分段视频。',
    confirmText: '重新生成',
    danger: true,
    onConfirm: run,
  })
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
  if (!task || retryingSegments.has(seg.id)) return
  retryingSegments.add(seg.id)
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
    .finally(() => retryingSegments.delete(seg.id))
}

function regenerateSegment(seg: MvSegment, force = false): void {
  const task = activeTask.value
  if (!task || regeneratingSegments.has(seg.id)) return
  const run = () => {
    regeneratingSegments.add(seg.id)
    void regenerateMvSegment(task.id, seg.id, force)
      .then((next) => {
        applyTaskUpdate(next, false)
        startPolling(next.id)
        message.success(`已开始重新生成第 ${seg.seq} 段`)
      })
      .catch((e) => {
        if (e instanceof ApiError && e.code === 'mv_attempts_exceeded') {
          const detail = (e.detail && typeof e.detail === 'object' ? e.detail : {}) as Record<string, unknown>
          const attempts = typeof detail.attempts === 'number' ? detail.attempts : seg.attempts
          confirm({
            title: '该分段已多次重试',
            message: `第 ${seg.seq} 段已重试 ${attempts} 次，继续重新生成会再次提交任务。`,
            confirmText: '继续重新生成',
            danger: true,
            onConfirm: () => regenerateSegment(seg, true),
          })
          return
        }
        if (e instanceof ApiError && e.code === 'mv_keyframes_incomplete') {
          message.warning('关键帧阶段未完成，请先重新生成全部关键帧')
          return
        }
        message.error(errMsg(e))
      })
      .finally(() => regeneratingSegments.delete(seg.id))
  }
  if (force) {
    run()
    return
  }
  confirm({
    title: `重新生成第 ${seg.seq} 段`,
    message: '该段视频将重新生成，其余分段与母版复用；完成后会重新拼接成片，当前成片会被覆盖。',
    confirmText: '重新生成',
    danger: true,
    onConfirm: run,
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
      if (retryingConcat.value) return
      retryingConcat.value = true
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
      } finally {
        retryingConcat.value = false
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

/** 已完成分段可单段「重新生成」的任务状态（与后端 regenerate_segment 保持一致） */
const canRegenerateSegment = computed(() => {
  const task = activeTask.value
  if (!task) return false
  if (task.status === 'failed' && task.error_code === 'cancelled') return false
  return ['generating_segments', 'awaiting_storyboard_review', 'succeeded', 'failed'].includes(task.status)
})

/** 失败/已取消/分段生成中存在失败分段，且全部分段关键帧齐全：可一键「生成视频」 */
const videoRecoverable = computed(() => {
  const task = activeTask.value
  if (!task) return false
  if (task.status !== 'failed' && task.status !== 'generating_segments') return false
  if (!task.segments.length || concatRecoverable.value) return false
  if (!task.segments.every((seg) => seg.status === 'succeeded' || seg.has_keyframe)) return false
  return task.segments.some((seg) => seg.status === 'failed')
})

function generateVideos(force = false): void {
  const task = activeTask.value
  if (!task || retryingAllSegments.value) return
  retryingAllSegments.value = true
  void retryMvFailedSegments(task.id, force)
    .then((next) => {
      applyTaskUpdate(next, false)
      startPolling(next.id)
      message.success('已开始重新生成视频')
    })
    .catch((e) => {
      if (e instanceof ApiError && e.code === 'mv_attempts_exceeded') {
        const detail = (e.detail && typeof e.detail === 'object' ? e.detail : {}) as Record<string, unknown>
        const attempts = typeof detail.attempts === 'number' ? detail.attempts : 0
        confirm({
          title: '失败分段已多次重试',
          message: `部分失败分段已重试 ${attempts} 次，继续生成会再次提交任务。`,
          confirmText: '继续生成',
          danger: true,
          onConfirm: () => generateVideos(true),
        })
        return
      }
      if (e instanceof ApiError && e.code === 'mv_keyframes_incomplete') {
        message.warning('关键帧阶段未完成，请先重新生成全部关键帧')
        return
      }
      message.error(errMsg(e))
    })
    .finally(() => {
      retryingAllSegments.value = false
    })
}

function openLrcEditor(): void {
  const task = activeTask.value
  if (!task || task.task_type !== 'sing' || !task.has_output) return
  lrcText.value = /\[\d{1,3}:\d{2}/.test(task.lyrics) ? task.lyrics : ''
  lrcEditorVisible.value = true
}

async function saveLrcCaptions(): Promise<void> {
  const task = activeTask.value
  if (!task || burningLrc.value) return
  if (!/\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]\s*\S/.test(lrcText.value)) {
    message.warning('请填写带 [mm:ss.xx] 时间戳的 LRC 歌词')
    return
  }
  burningLrc.value = true
  try {
    const next = await burnSingingLrc(task.id, lrcText.value.trim())
    applyTaskUpdate(next, false)
    lrcEditorVisible.value = false
    message.success('字幕已按 LRC 时间轴烧录，原曲音轨保持不变')
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    burningLrc.value = false
  }
}

function cancelTask(target?: MvTask): void {
  const task = target ?? activeTask.value
  if (!task || cancellingTaskId.value === task.id) return
  const queued = task.status === 'queued'
  const label = queued ? '取消排队' : '取消任务'
  confirm({
    title: queued ? '取消排队' : `取消${creationName.value}生成`,
    message: queued
      ? '取消后该任务会从队列移除并按已取消展示，不会占用生成名额。'
      : '取消后任务按失败展示，已成功的分段会保留；不会自动继续认领新分段。',
    confirmText: label,
    danger: true,
    onConfirm: async () => {
      cancellingTaskId.value = task.id
      try {
        const next = await cancelMvTask(task.id)
        applyTaskUpdate(next, false)
        message.success(queued ? '已取消排队' : '已取消任务')
      } catch (e) {
        message.error(errMsg(e))
      } finally {
        cancellingTaskId.value = null
      }
    },
  })
}

function removeTask(task: MvTask): void {
  confirm({
    title: `删除${creationName.value}记录`,
    message: '删除后音频、参考图、关键帧、分段视频与成片都不可恢复。',
    impact: [task.theme.slice(0, 60) || task.id],
    confirmText: '删除',
    danger: true,
    onConfirm: async () => {
      try {
        await deleteMvTask(task.id)
        lastStatus.delete(task.id)
        history.value = history.value.filter((item) => item.id !== task.id)
        if (activeTask.value?.id === task.id) activeTask.value = null
        if (!history.value.some((item) => isPollingStatus(item.status))) stopPolling()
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
  if (form.taskType !== 'digital') void loadMusicTasks()
  if (form.taskType === 'mv') void loadStyleOptions()
  if (form.taskType === 'digital') {
    // 能力加载失败时保持 capabilities=null，TTS 控件按现状全部显示
    void getDigitalCapabilities().then((data) => {
      if (!disposed) capabilities.value = data
    }).catch(() => undefined)
  }
})

onBeforeUnmount(() => {
  disposed = true
  audioRequestId += 1
  historyRequestId += 1
  stopPolling()
  references.value.forEach((item) => URL.revokeObjectURL(item.url))
})
</script>

<template>
  <section
    class="page mv-page"
    :class="{ 'is-digital': form.taskType === 'digital', 'is-embedded': embedded }"
  >
    <header v-if="!embedded" class="mv-head">
      <div class="head-main">
        <div class="head-title">
          <NButton class="back-button" quaternary circle aria-label="返回" @click="router.back()">
            <template #icon><NIcon :component="ArrowBackOutline" :size="18" /></template>
          </NButton>
          <h1 class="page-title">{{ pageTitle }}</h1>
        </div>
        <p v-if="form.taskType === 'digital'" class="page-subtitle">
          选中数字人档案，写文案生成口播音频，或直接上传录音，再交给导演台出片。
        </p>
      </div>
      <span v-if="meta" class="status-tag" :class="meta.enabled ? 'is-succeeded' : 'is-pending'">
        {{ meta.enabled ? '已启用' : '未启用' }}
      </span>
    </header>

    <NSpin :show="metaLoading">
      <NAlert v-if="meta && !meta.enabled" type="warning" class="mv-alert" title="MV 工具已关闭">
        MV 工具当前处于关闭状态（后端配置 mv_tool_enabled）。请联系管理员开启后再使用。
      </NAlert>

      <div class="mv-layout">
        <section class="panel-card compose-card" aria-label="创作参数">
          <header class="card-head">
            <h2 class="card-title">{{ composeHeading }}</h2>
            <span v-if="meta" class="card-meta">最多拆成 {{ maxSegments }} 段</span>
          </header>

          <section
            v-if="form.taskType === 'digital'"
            class="cast-bar"
            :class="{ 'is-empty': !avatarProfileActive }"
            aria-label="本次数字人"
          >
            <template v-if="avatarProfileActive">
              <span class="cast-avatar">
                <img
                  v-if="avatarProfileThumbUrl"
                  :src="avatarProfileThumbUrl"
                  :alt="`${avatarProfileDisplayName} 形象`"
                />
                <span v-else aria-hidden="true">{{ avatarProfileInitial }}</span>
              </span>
              <div class="cast-copy">
                <span class="cast-kicker">本次数字人以档案为准</span>
                <div class="cast-title-row">
                  <strong class="cast-name" :title="avatarProfileDisplayName">{{ avatarProfileDisplayName }}</strong>
                  <span class="cast-chip">形象 · 档案素材</span>
                  <span v-if="voiceFollowsAvatar && effectiveVoice" class="cast-chip is-brand">音色 · {{ effectiveVoice.name }}</span>
                  <span v-else-if="effectiveVoice" class="cast-chip">自选音色 · {{ effectiveVoice.name }}</span>
                  <span v-if="avatarProfileAppearance" class="cast-chip">外观锁定</span>
                </div>
                <p v-if="avatarProfileAppearance" class="cast-desc" :title="avatarProfileAppearance">
                  外观描述：{{ avatarProfileAppearance }}
                </p>
                <p v-else class="cast-desc">未填写外观描述，画面以档案图片和参考图为准。</p>
              </div>
              <div class="cast-actions">
                <NButton size="small" secondary class="cast-switch" @click="emit('open-avatar-library')">
                  更换档案
                </NButton>
                <NButton size="small" quaternary @click="emit('clear-avatar')">
                  改用上传参考图
                </NButton>
              </div>
            </template>
            <template v-else>
              <span class="cast-empty-mark" aria-hidden="true">
                <NIcon :component="PersonOutline" :size="20" />
              </span>
              <div class="cast-copy">
                <strong class="cast-name">尚未选用数字人档案</strong>
                <p class="cast-desc">
                  到「数字人档案库」选一位数字人，会自动带出形象、外观约束与默认音色；也可以往下手动上传参考图。
                </p>
              </div>
              <NButton size="small" secondary class="cast-switch" @click="emit('open-avatar-library')">
                打开数字人档案库
              </NButton>
            </template>
          </section>

          <NForm
            class="compose-form"
            label-placement="top"
            :show-feedback="false"
            :disabled="!meta?.enabled"
          >
            <section class="form-section" aria-labelledby="mv-section-source">
              <div class="section-heading">
                <span v-if="form.taskType === 'digital'" class="section-step" aria-hidden="true">01</span>
                <h3 id="mv-section-source">音频来源</h3>
              </div>
              <div class="source-picker" role="group" aria-label="音频来源">
                <button
                  v-for="opt in sourceOptions"
                  :key="opt.value"
                  type="button"
                  class="source-choice"
                  :class="{ active: form.source === opt.value }"
                  :disabled="!meta?.enabled"
                  :aria-pressed="form.source === opt.value"
                  @click="form.source = opt.value"
                >
                  <NIcon :component="opt.icon" :size="17" />
                  <span>{{ opt.label }}</span>
                </button>
              </div>

            <NFormItem v-if="form.taskType === 'digital' && form.source === 'tts'" label="生成口播音频">
              <div class="field-stack digital-tts">
                <NInput
                  v-model:value="form.script"
                  type="textarea"
                  :autosize="{ minRows: 5, maxRows: 10 }"
                  maxlength="5000"
                  show-count
                  aria-label="口播文案"
                  placeholder="输入完整口播文案，生成后可先试听，再用于驱动数字人口型"
                />
                <div class="voice-field" :class="{ 'is-locked': voiceLocked }">
                  <template v-if="voiceLocked">
                    <div class="voice-field-locked">
                      <span class="voice-field-icon" aria-hidden="true">
                        <NIcon :component="MicOutline" :size="18" />
                      </span>
                      <div class="voice-field-copy">
                        <strong>{{ effectiveVoice?.name || voiceBoundName }}</strong>
                        <p v-if="effectiveVoice">
                          {{ voiceGenderLabel(effectiveVoice) }} · {{ voiceSourceLabel(effectiveVoice.source) }}<template v-if="effectiveVoice.language"> · {{ effectiveVoice.language }}</template>
                        </p>
                        <p v-else class="is-warn">档案绑定的音色当前不可用，请到音色库检查后重试。</p>
                      </div>
                      <span class="voice-field-badge">跟随档案</span>
                    </div>
                    <VoicePreviewControls
                      v-if="effectiveVoice"
                      :voice="effectiveVoice"
                      :emotion="form.emotion"
                      :speed="form.speed"
                      button-label="试听音色"
                    />
                  </template>
                  <template v-else-if="effectiveVoice">
                    <div class="voice-field-current">
                      <span class="voice-field-icon" aria-hidden="true">
                        <NIcon :component="MicOutline" :size="18" />
                      </span>
                      <div class="voice-field-copy">
                        <strong>{{ effectiveVoice.name }}</strong>
                        <p>
                          {{ voiceGenderLabel(effectiveVoice) }} · {{ voiceSourceLabel(effectiveVoice.source) }}<template v-if="effectiveVoice.language"> · {{ effectiveVoice.language }}</template>
                        </p>
                      </div>
                      <NButton size="small" secondary @click="openVoicePicker">更换音色</NButton>
                    </div>
                    <VoicePreviewControls
                      :voice="effectiveVoice"
                      :emotion="form.emotion"
                      :speed="form.speed"
                      button-label="试听音色"
                    />
                  </template>
                  <button v-else type="button" class="voice-field-empty" @click="openVoicePicker">
                    <span class="voice-field-icon" aria-hidden="true">
                      <NIcon :component="MicOutline" :size="18" />
                    </span>
                    <span class="voice-field-empty-copy">
                      <strong>选择音色</strong>
                      <small>从预设、声音设计或声音克隆中选择一条朗读音色</small>
                    </span>
                  </button>
                </div>
                <div class="tts-options">
                  <p v-if="!ttsSupportsEmotion" class="field-note">
                    当前音色工作流不支持独立情绪控制
                  </p>
                  <NSelect
                    v-else
                    v-model:value="form.emotion"
                    :options="emotionOptions"
                    aria-label="口播情绪"
                    placeholder="选择情绪"
                  />
                  <p v-if="!ttsSupportsSpeed" class="field-note">
                    当前音色工作流不支持独立语速控制
                  </p>
                  <NSelect
                    v-else
                    v-model:value="form.speed"
                    :options="speedOptions"
                    aria-label="口播语速"
                    placeholder="选择语速"
                  />
                </div>
                <NButton secondary :loading="generatingAudio" :disabled="!form.script.trim() || !form.voiceLibraryId || !form.speaker" @click="doGenerateDigitalAudio">
                  {{ digitalAudio ? '重新生成音频' : '生成音频' }}
                </NButton>
                <div v-if="digitalAudioJob" class="tts-progress" aria-live="polite">
                  <div class="progress-line">
                    <span>{{ digitalAudioJob.stage }}</span>
                    <span class="progress-value">耗时 {{ formatDurationMs(digitalAudioJob.elapsed_ms) }}</span>
                  </div>
                  <NProgress
                    type="line"
                    :percentage="digitalAudioJob.progress ?? (digitalAudioJob.status === 'succeeded' ? 100 : 0)"
                    :status="digitalAudioJob.status === 'failed' ? 'error' : undefined"
                    :show-indicator="digitalAudioJob.progress !== null"
                    :height="4"
                  />
                </div>
                <audio v-if="digitalAudio" class="tts-preview" :src="digitalAudio.audio_url" controls preload="metadata" />
                <p v-if="digitalAudio" class="field-note">
                  已生成 {{ formatDurationMs(digitalAudio.duration_ms) }}，修改文案、音色、情绪或语速后需要重新生成。
                </p>

              </div>
            </NFormItem>

            <NFormItem v-if="form.source === 'upload'" label="音频文件">
              <div class="audio-field">
                <input
                  ref="audioInputRef"
                  type="file"
                  accept=".wav,.mp3,.flac,.m4a,.aac"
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
                  :class="{ dragging: audioDragging }"
                  :disabled="!meta?.enabled"
                  @click="triggerAudioSelect"
                  @dragenter.prevent="audioDragging = true"
                  @dragover.prevent="audioDragging = true"
                  @dragleave.prevent="audioDragging = false"
                  @drop.prevent="dropAudio"
                >
                  <span class="audio-drop-icon" aria-hidden="true">
                    <NIcon :component="CloudUploadOutline" :size="22" />
                  </span>
                  <span class="audio-drop-title">拖入音频，或点击选择</span>
                  <span class="audio-drop-hint">支持 mp3 / wav / m4a / aac / flac</span>
                </button>
                <p v-if="audioLimitText" class="field-note">{{ audioLimitText }}</p>
              </div>
            </NFormItem>

            <NFormItem v-else-if="form.source === 'music'" label="选择音乐历史">
              <NSelect
                v-model:value="form.musicTaskId"
                :options="musicOptions"
                :loading="musicLoading"
                filterable
                clearable
                aria-label="选择音乐历史"
                placeholder="从已生成的歌曲中选一首"
              />
            </NFormItem>

            <div v-if="tailSegmentHint" class="form-callout" role="status">
              {{ tailSegmentHint }}
            </div>
            </section>

            <section class="form-section" aria-labelledby="mv-section-visual">
              <div class="section-heading">
                <span v-if="form.taskType === 'digital'" class="section-step" aria-hidden="true">02</span>
                <h3 id="mv-section-visual">画面设置</h3>
              </div>
              <div class="ratio-picker" role="group" aria-label="视频画幅">
                <button
                  v-for="ratio in ratioOptions"
                  :key="ratio.value"
                  type="button"
                  class="ratio-option"
                  :class="{ active: form.aspectRatio === ratio.value }"
                  :disabled="!meta?.enabled"
                  :aria-pressed="form.aspectRatio === ratio.value"
                  @click="form.aspectRatio = ratio.value as '16:9' | '9:16' | '1:1'"
                >
                  <span class="ratio-glyph" :class="`is-${ratio.value.replace(':', '-')}`" aria-hidden="true"></span>
                  <span class="ratio-text">
                    <strong>{{ ratio.value }}</strong>
                    <small>{{ ratio.label }}</small>
                  </span>
                </button>
              </div>

              <NFormItem v-if="form.taskType === 'mv'" label="画面风格" required>
                <div class="field-stack">
                  <NSelect
                    v-model:value="form.style"
                    :options="styleOptions"
                    aria-label="画面风格"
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

              <div v-if="form.taskType === 'digital'" class="digital-grid-two">
                <NFormItem label="视频表情">
                  <div class="field-stack">
                    <NSelect v-model:value="form.expressionStyle" :options="expressionOptions" aria-label="视频表情" placeholder="选择表情" />
                    <p class="field-note">整段视频的表情风格引导，不支持精确到某个时间点。</p>
                  </div>
                </NFormItem>

                <NFormItem label="母版审核方式">
                  <div class="field-stack">
                    <NSelect
                      v-model:value="form.reviewMode"
                      :options="reviewModeOptions"
                      aria-label="母版审核方式"
                      placeholder="选择审核方式"
                    />
                    <p class="field-note">
                      {{ form.reviewMode === 'manual'
                        ? '母版生成后先停在「待确认数字人母版」，人工确认后再逐段生成视频。'
                        : '母版生成后自动继续生成分段视频，适合批量场景。' }}
                    </p>
                  </div>
                </NFormItem>
              </div>

              <div v-if="form.taskType === 'sing'" class="three-controls">
                <NFormItem label="演唱风格">
                  <NSelect v-model:value="form.singingStyle" aria-label="演唱风格" :options="[
                    { label: '流行音乐', value: 'pop' }, { label: '民谣', value: 'folk' },
                    { label: '摇滚', value: 'rock' }, { label: 'R&B', value: 'rnb' },
                    { label: '美声/抒情', value: 'bel_canto' },
                  ]" />
                </NFormItem>
                <NFormItem label="演唱情绪">
                  <NSelect v-model:value="form.singingMood" aria-label="演唱情绪" :options="[
                    { label: '温柔自然', value: 'gentle' }, { label: '欢快活泼', value: 'happy' },
                    { label: '伤感深情', value: 'sad' }, { label: '激情投入', value: 'passionate' },
                  ]" />
                </NFormItem>
                <NFormItem label="动作幅度">
                  <NSelect v-model:value="form.motionLevel" aria-label="动作幅度" :options="[
                    { label: '轻微动作', value: 'subtle' }, { label: '适中动作', value: 'moderate' },
                    { label: '较大动作', value: 'large' },
                  ]" />
                </NFormItem>
              </div>
            </section>

            <section
              v-if="form.taskType === 'mv' || form.taskType === 'sing'"
              class="form-section"
              aria-labelledby="mv-section-lyrics"
            >
              <div class="section-heading">
                <h3 id="mv-section-lyrics">{{ form.taskType === 'sing' ? '歌词（字幕）' : '歌词' }}</h3>
                <span class="section-meta">
                  <template v-if="form.taskType === 'sing'">可选 · 用于烧录字幕</template>
                  <template v-else>
                    必填{{
                      form.source === 'music' && form.musicTaskId && form.lyrics.trim()
                        ? ' · 已自动带入，可修改'
                        : ''
                    }}
                  </template>
                  <template v-if="form.source === 'music' && form.musicTaskId && form.lyrics.trim()">
                    <template v-if="form.taskType === 'sing'"> · 已自动带入，可修改</template>
                  </template>
                </span>
              </div>
              <div class="field-stack">
                <NInput
                  v-model:value="form.lyrics"
                  type="textarea"
                  :autosize="{ minRows: 5, maxRows: 10 }"
                  maxlength="8000"
                  show-count
                  aria-label="歌词"
                  :placeholder="form.taskType === 'sing'
                    ? '粘贴或输入完整歌词；唱歌视频会按分段把歌词烧录为字幕，留空则不带字幕'
                    : '粘贴或输入完整歌词；MV 会按歌词顺序大致均分到各分段，生成对应画面'"
                />
                <p
                  v-if="form.taskType === 'mv' && form.source === 'music' && form.musicTaskId && !form.lyrics.trim()"
                  class="field-note is-error"
                >
                  歌词必填：请填写歌词，MV 需要根据歌词生成画面。
                </p>
                <p v-else class="field-note">
                  {{
                    form.taskType === 'sing'
                      ? (form.source === 'music'
                        ? '已自动带入所选歌曲歌词，可按实际演唱内容修改；留空则成片不带字幕。'
                        : '上传音频没有可读取的歌词；填写后会按分段烧录为字幕，留空则成片不带字幕。')
                      : (form.source === 'music'
                        ? '已自动带入所选歌曲歌词，可按实际演唱内容修改；切换歌曲会覆盖为对应歌词。'
                        : '上传音频没有可读取的歌词，请手动填写或粘贴完整歌词。')
                  }}
                </p>
              </div>
            </section>

            <section v-if="avatarProfileActive" class="form-section" aria-label="数字人档案">
              <div class="section-heading">
                <span class="section-step" aria-hidden="true">03</span>
                <h3>数字人档案</h3>
              </div>
              <p class="field-note">参考图由档案素材提供，无需再上传；需要改用上传图片时点击上方「改用上传参考图」。</p>
            </section>

            <section v-else class="form-section" aria-labelledby="mv-section-refs">
              <div class="section-heading">
                <span v-if="form.taskType === 'digital'" class="section-step" aria-hidden="true">03</span>
                <h3 id="mv-section-refs">{{ form.taskType === 'digital' ? '口播参考图' : form.taskType === 'sing' ? '场景与角色参考图' : '形象参考图' }}</h3>
                <span class="section-meta">
                  {{ form.taskType === 'mv' ? '可选' : form.taskType === 'digital' ? '必填 · 1–3 张' : '必填 · 1–2 张' }} · {{ referenceCount }}/{{ maxReferences }}
                </span>
              </div>
              <div class="reference-block">
                <input
                  ref="referenceInputRef"
                  type="file"
                  accept=".jpg,.jpeg,.png,.webp"
                  multiple
                  class="file-input"
                  :disabled="!meta?.enabled"
                  @change="pickReferences"
                />
                <div class="reference-grid">
                  <div
                    v-for="(item, index) in references"
                    :key="item.url"
                    class="reference-item"
                    :title="form.taskType === 'mv' ? item.file.name : `${REFERENCE_ROLE_LABELS[item.role]} · ${item.file.name}`"
                  >
                    <img :src="item.url" :alt="`参考图 ${index + 1}`" />
                    <span v-if="form.taskType !== 'mv'" class="reference-role-tag">
                      {{ REFERENCE_ROLE_LABELS[item.role] }}
                    </span>
                    <button
                      type="button"
                      class="reference-remove"
                      :disabled="!meta?.enabled"
                      :aria-label="`移除参考图 ${index + 1}`"
                      @click="removeReference(index)"
                    >
                      <NIcon :component="CloseOutline" :size="12" />
                    </button>
                    <div v-if="form.taskType !== 'mv'" class="reference-role-select">
                      <NSelect
                        :value="item.role"
                        :options="referenceRoleOptions"
                        size="tiny"
                        :disabled="!meta?.enabled"
                        :aria-label="`参考图 ${index + 1} 角色`"
                        @update:value="(role: ReferenceRole) => setReferenceRole(index, role)"
                      />
                    </div>
                  </div>
                  <button
                    v-if="referenceCount < maxReferences"
                    type="button"
                    class="reference-add"
                    :class="{ 'is-wide': referenceCount === 0 }"
                    :disabled="!meta?.enabled"
                    @click="triggerReferenceSelect"
                  >
                    <NIcon :component="CloudUploadOutline" :size="18" />
                    <span>{{ referenceCount === 0 ? '添加参考图' : '添加' }}</span>
                  </button>
                </div>
                <p v-if="referenceValidationError && referenceCount > 0" class="field-note is-error">
                  {{ referenceValidationError }}
                </p>
                <p class="field-note">
                  {{ form.taskType === 'mv' ? '提供时关键帧与视频都会参考这些形象；未提供时每段首帧会作为视频参考，但跨段形象不保证一致。' : form.taskType === 'digital' ? '默认 1 张为完整画面；追加第 2 张时自动变为场景 + 人物，可再添加道具 / 风格图。完整画面需单独使用，人物图可搭配场景 / 道具。' : '上传 1–2 张参考图：推荐 1 张「人物已处于目标演唱场景的融合图」；上传 2 张时第 1 张为场景图、第 2 张为角色图，先生成一张融合母版再复用于全部片段；每张都可手动调整角色。' }}
                </p>
                <p class="field-note">支持 jpg / png / webp，单张不超过 10MB，短边至少 256px，宽高比 0.4–2.5。</p>
              </div>
            </section>
          </NForm>

          <div class="compose-footer">
            <div class="compose-readout">
              <span class="compose-readout-label">提交计划</span>
              <p class="compose-plan" :class="{ 'is-empty': !planSummary }">
                {{ planSummary || submitPlanHint }}
              </p>
            </div>
            <NButton
              type="primary"
              :class="{ 'btn-brand': canSubmit && meta?.enabled }"
              :loading="submitting"
              :disabled="!canSubmit || !meta?.enabled"
              @click="submit"
            >
              {{ submitLabel }}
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
              <p class="task-idle-title">生成后在这里查看{{ creationName }}</p>
              <p class="task-idle-hint">{{ emptyTaskHint }}</p>
            </div>

            <div v-else class="task-body">
              <p class="task-theme">{{ activeTask.theme || creationName }}</p>
              <div class="task-meta">
                <span class="task-meta-chip">
                  <template v-if="activeTask.audio_source === 'music'">
                    {{ activeTask.music_title ? `音乐「${activeTask.music_title}」` : '音乐历史' }}
                  </template>
                  <template v-else-if="activeTask.audio_source === 'tts'">生成音频</template>
                  <template v-else>上传音频</template>
                </span>
                <span class="task-meta-chip">{{ formatDurationMs(activeTask.audio_duration_ms) }}</span>
                <span class="task-meta-chip">{{ activeTask.segment_count }} 段 × {{ activeTask.segment_seconds }} 秒</span>
              </div>
              <div v-if="activeTask.audio_source === 'tts'" class="task-audio">
                <span class="task-reference-label">口播音频</span>
                <audio :src="activeTask.audio_url || undefined" controls preload="metadata" />
              </div>
              <div v-if="activeTask.reference_urls.length" class="task-references">
                <span class="task-reference-label">{{ form.taskType === 'mv' ? '形象参考图' : form.taskType === 'digital' ? '口播参考图' : '人物参考图' }}</span>
                <div class="task-reference-list">
                  <figure
                    v-for="(url, index) in activeTask.reference_urls"
                    :key="url"
                    class="task-reference-item"
                  >
                    <img
                      :src="url"
                      :alt="`${form.taskType === 'mv' ? '形象' : '人物'}参考图 ${index + 1}`"
                    />
                    <figcaption v-if="activeTask.reference_roles?.[index]">
                      {{ REFERENCE_ROLE_LABELS[activeTask.reference_roles[index]] ?? activeTask.reference_roles[index] }}
                    </figcaption>
                  </figure>
                </div>
              </div>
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
                v-if="activeTask.status === 'failed' && (activeTask.error_code !== 'cancelled' || videoRecoverable)"
                class="task-actions"
              >
                <NButton
                  v-if="videoRecoverable"
                  type="primary"
                  size="small"
                  class="btn-brand"
                  :loading="retryingAllSegments"
                  @click="generateVideos()"
                >
                  <template #icon><NIcon :component="FilmOutline" :size="14" /></template>
                  生成视频
                </NButton>
                <NButton
                  v-if="concatRecoverable"
                  type="primary"
                  size="small"
                  class="btn-brand"
                  :loading="retryingConcat"
                  @click="retryConcatenation"
                >
                  <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                  重新拼接成片
                </NButton>
                <NButton
                  v-if="activeTask.error_code !== 'cancelled' && !concatRecoverable && !videoRecoverable"
                  size="small"
                  secondary
                  @click="regenerateKeyframes()"
                >
                  <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                  重新生成全部关键帧
                </NButton>
              </div>
              <p v-if="concatRecoverable" class="task-hint">
                分段视频均已生成成功，重跑拼接只复用已有分段，不会再占用显卡。
              </p>
              <p v-else-if="segmentRetryable" class="task-hint">
                点「生成视频」可一键重排全部失败分段；也可在下方分段列表逐段「仅重试本段」，已成功的分段会被复用。
              </p>

              <template v-if="activeTask.status === 'awaiting_master_confirmation'">
                <NAlert type="info" class="task-alert" title="数字人母版已生成">
                  请检查母版是否符合预期；确认后开始生成分段视频。也可以更换左侧参考图后重新提交任务，或直接重新生成母版。
                </NAlert>
                <figure v-if="activeTask.master_url" class="master-preview">
                  <img :src="mvMediaUrl(activeTask.master_url)" alt="数字人母版预览" />
                  <figcaption>数字人母版</figcaption>
                </figure>
                <div class="task-actions">
                  <NButton
                    v-if="activeTask.can_confirm_master !== false"
                    type="primary"
                    size="small"
                    class="btn-brand"
                    :loading="confirmingMaster"
                    @click="confirmMaster"
                  >
                    确认并继续
                  </NButton>
                  <NButton
                    size="small"
                    secondary
                    :loading="regeneratingMaster"
                    @click="regenerateMaster()"
                  >
                    <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                    重新生成
                  </NButton>
                </div>
                <p class="task-hint">不满意时可在左侧更换参考图重新提交任务，或点「重新生成」换新种子重绘母版。</p>
              </template>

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

              <div v-if="videoRecoverable && activeTask.status === 'generating_segments'" class="task-actions">
                <NButton
                  type="primary"
                  size="small"
                  class="btn-brand"
                  :loading="retryingAllSegments"
                  @click="generateVideos()"
                >
                  <template #icon><NIcon :component="FilmOutline" :size="14" /></template>
                  生成视频
                </NButton>
              </div>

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
                        <NButton
                          v-if="seg.status === 'succeeded' && canRegenerateSegment"
                          size="tiny"
                          quaternary
                          :loading="regeneratingSegments.has(seg.id)"
                          @click="regenerateSegment(seg)"
                        >
                          重新生成
                        </NButton>
                        <NButton v-if="seg.status === 'failed'" size="tiny" quaternary :loading="retryingSegments.has(seg.id)" @click="retrySegment(seg)">
                          仅重试本段
                        </NButton>
                      </div>
                    </div>
                    <video
                      v-if="seg.has_video && previewSegmentId === seg.id"
                      class="segment-video"
                      controls
                      preload="metadata"
                      :src="mvSegmentVideoUrl(activeTask.id, seg.id, seg.video_updated_at)"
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
                <video
                  class="output-video"
                  controls
                  preload="metadata"
                  :src="mvOutputUrl(activeTask.id, false, activeTask.output_updated_at)"
                />
                <div class="task-actions">
                  <NButton
                    v-if="activeTask.task_type === 'sing'"
                    size="small"
                    secondary
                    @click="openLrcEditor"
                  >
                    <template #icon><NIcon :component="MusicalNotesOutline" :size="14" /></template>
                    添加歌词字幕
                  </NButton>
                  <NButton
                    tag="a"
                    size="small"
                    secondary
                    :href="mvOutputUrl(activeTask.id, true, activeTask.output_updated_at)"
                    target="_blank"
                  >
                    <template #icon><NIcon :component="DownloadOutline" :size="14" /></template>
                    下载成片
                  </NButton>
                </div>
              </div>

              <DigitalStoryboardPanel
                v-if="activeTask.task_type === 'digital'"
                :task-id="activeTask.id"
                :can-confirm="activeTask.can_confirm_storyboard === true"
                @confirmed="onStoryboardConfirmed"
              />

              <div v-if="activeTask.can_cancel" class="task-actions task-actions-end">
                <NButton
                  size="small"
                  secondary
                  type="error"
                  :loading="cancellingTaskId === activeTask.id"
                  @click="cancelTask()"
                >
                  {{ activeTask.status === 'queued' ? '取消排队' : '取消任务' }}
                </NButton>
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
                  <p class="history-empty-title">{{ historyEmptyText }}</p>
                  <p class="history-empty-hint">{{ historyEmptyHint }}</p>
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
                      v-if="task.can_cancel"
                      size="small"
                      quaternary
                      circle
                      type="error"
                      :loading="cancellingTaskId === task.id"
                      :aria-label="task.status === 'queued' ? '取消排队' : '取消任务'"
                      :title="task.status === 'queued' ? '取消排队' : '取消任务'"
                      @click="cancelTask(task)"
                    >
                      <template #icon><NIcon :component="CloseOutline" :size="15" /></template>
                    </NButton>
                    <NButton
                      v-if="task.has_output"
                      size="small"
                      quaternary
                      circle
                      tag="a"
                      :href="mvOutputUrl(task.id, true, task.output_updated_at)"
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

    <NModal
      v-model:show="lrcEditorVisible"
      preset="card"
      title="添加歌词字幕"
      style="max-width: 640px"
      :mask-closable="!burningLrc"
    >
      <NAlert type="info" :show-icon="false" class="lrc-editor-hint">
        每句歌词必须带 [mm:ss.xx] 时间戳。字幕按时间轴显示，烧录时保留原曲音轨，不重新生成歌声。
      </NAlert>
      <NInput
        v-model:value="lrcText"
        type="textarea"
        :rows="16"
        :disabled="burningLrc"
        placeholder="[00:12.50]第一句歌词&#10;[00:17.20]第二句歌词&#10;[00:22.80]第三句歌词"
      />
      <div class="task-actions task-actions-end">
        <NButton :disabled="burningLrc" @click="lrcEditorVisible = false">取消</NButton>
        <NButton type="primary" :loading="burningLrc" @click="saveLrcCaptions">烧录字幕</NButton>
      </div>
    </NModal>

    <VoicePickerModal
      v-if="form.taskType === 'digital'"
      v-model:show="voicePickerVisible"
      :model-value="form.voiceLibraryId"
      :avatar-name="avatarProfileDisplayName"
      :first-run="voicePickerFirstRun"
      @confirm="onVoicePicked"
    />
  </section>
</template>

<style scoped>
.mv-page {
  min-width: 0;
  min-height: calc(100vh - var(--app-header-height, 64px));
}

.mv-page.is-embedded {
  max-width: none;
  min-height: 0;
  margin: 0;
  padding: 0;
}

.mv-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  margin-bottom: var(--sp-6);
}

.head-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.head-title {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  min-width: 0;
}

.back-button {
  flex: none;
  border: 1px solid var(--border-subtle);
  background: var(--bg-panel);
}

.head-title .page-title {
  margin: 0;
  font-size: 28px;
  line-height: 1.2;
  letter-spacing: -0.02em;
}

.mv-alert {
  margin-bottom: var(--sp-4);
}

.avatar-profile-note {
  margin: 0 0 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.mv-layout {
  display: grid;
  grid-template-columns: minmax(0, 440px) minmax(0, 1fr);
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

.compose-card {
  min-width: 0;
}

.compose-form {
  display: flex;
  flex-direction: column;
  gap: 0;
}

.compose-form :deep(.n-form-item) {
  margin-bottom: 0;
}

.compose-form :deep(.n-form-item-label) {
  padding-bottom: 6px;
}

.compose-form :deep(.n-form-item-label__text) {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}

.form-section + .form-section {
  margin-top: var(--sp-5);
  padding-top: var(--sp-5);
  border-top: 1px solid var(--border-subtle);
}

.section-heading {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-3);
}

.section-heading h3 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.section-meta {
  flex: none;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.source-picker {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--sp-2);
  margin-bottom: var(--sp-4);
}

.source-choice {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--sp-2);
  min-height: 42px;
  padding: 8px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  color: var(--text-secondary);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast),
    color var(--transition-fast);
}

.source-choice:hover:not(:disabled) {
  border-color: var(--border-strong);
  color: var(--text-primary);
}

.source-choice.active {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.source-choice:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.source-choice:focus-visible,
.ratio-option:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.ratio-picker {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-2);
  margin-bottom: var(--sp-4);
}

.ratio-option {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  min-height: 52px;
  padding: 8px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  color: var(--text-tertiary);
  font: inherit;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast),
    color var(--transition-fast);
}

.ratio-option:hover:not(:disabled) {
  border-color: var(--border-strong);
}

.ratio-option.active {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.ratio-option:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.ratio-glyph {
  flex: none;
  border: 1.5px solid currentColor;
  border-radius: 2px;
  opacity: 0.85;
}

.ratio-glyph.is-16-9 {
  width: 24px;
  height: 14px;
}

.ratio-glyph.is-9-16 {
  width: 14px;
  height: 24px;
}

.ratio-glyph.is-1-1 {
  width: 18px;
  height: 18px;
}

.ratio-text {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.ratio-text strong {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 500;
  color: var(--text-primary);
  line-height: 1.3;
}

.ratio-text small {
  font-size: 11px;
  color: var(--text-tertiary);
}

.ratio-option.active .ratio-text strong {
  color: var(--brand-hover);
}

.three-controls {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-2);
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
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-tertiary);
}

.field-note.is-error {
  color: var(--danger-text);
}

.form-callout {
  margin: var(--sp-4) 0 0;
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

.digital-tts {
  width: 100%;
}

.tts-options {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--sp-2);
}

.tts-options .field-note {
  align-self: center;
}

.tts-progress {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}

.tts-preview {
  width: 100%;
  height: 36px;
}

.audio-drop {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--sp-1);
  width: 100%;
  min-height: 108px;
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

.audio-drop:hover:not(:disabled),
.audio-drop.dragging {
  border-color: var(--brand-primary);
  background: var(--brand-soft);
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

.audio-drop-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  margin-bottom: 2px;
  border-radius: 50%;
  background: var(--bg-elevated);
  color: var(--text-tertiary);
}

.audio-drop.dragging .audio-drop-icon,
.audio-drop:hover .audio-drop-icon {
  color: var(--brand-primary);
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

.reference-role-tag {
  position: absolute;
  top: 6px;
  left: 6px;
  padding: 1px 6px;
  border-radius: var(--radius-sm);
  background: var(--scrim);
  color: var(--text-primary);
  font-size: 10px;
  line-height: 1.5;
}

.reference-role-select {
  position: absolute;
  right: 6px;
  bottom: 6px;
  left: 6px;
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

.compose-readout {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.compose-readout-label {
  font-size: 10px;
  letter-spacing: 0.04em;
  color: var(--text-tertiary);
}

.compose-plan {
  min-width: 0;
  margin: 0;
  font-family: var(--font-mono);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  line-height: 1.5;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}

.compose-plan.is-empty {
  font-family: var(--font-ui);
  color: var(--text-tertiary);
}

.compose-footer :deep(.n-button) {
  flex: none;
  min-width: 116px;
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
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.008em;
  line-height: 1.45;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}

.task-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-1);
  margin-top: var(--sp-2);
}

.task-meta-chip {
  display: inline-flex;
  align-items: center;
  max-width: 100%;
  padding: 2px 8px;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  line-height: 1.6;
  color: var(--text-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.task-estimate {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-tertiary);
  overflow-wrap: anywhere;
}

.task-references,
.task-audio {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  margin-top: var(--sp-3);
}

.task-audio audio {
  width: 100%;
  min-width: 0;
  height: 32px;
}

.task-reference-label {
  flex: none;
  font-size: 12px;
  color: var(--text-secondary);
}

.task-reference-list {
  display: flex;
  gap: var(--sp-2);
}

.task-reference-list img {
  width: 56px;
  height: 56px;
  object-fit: cover;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}

.task-reference-item {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
  margin: 0;
}

.task-reference-item figcaption {
  font-size: 10px;
  line-height: 1.4;
  color: var(--text-tertiary);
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
  color: var(--text-primary);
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

.master-preview {
  margin: var(--sp-3) 0 0;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.master-preview img {
  display: block;
  width: 100%;
  max-height: 360px;
  object-fit: contain;
  background: var(--media-backdrop);
}

.master-preview figcaption {
  padding: 6px var(--sp-2);
  font-size: 11px;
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
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.segment-list {
  display: flex;
  flex-direction: column;
  max-height: 420px;
  margin: 0;
  padding: 0;
  overflow: auto;
  list-style: none;
}

.segment-item {
  padding: var(--sp-3) var(--sp-2);
  border-bottom: 1px solid var(--border-subtle);
  transition: background var(--transition-fast);
}

.segment-item:last-child {
  border-bottom: 0;
}

.segment-item:hover {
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
  border: 1px solid var(--border-subtle);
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
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.segment-range,
.segment-attempts {
  font-family: var(--font-mono);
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
  gap: 4px;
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
  padding: 8px 8px 8px 10px;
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
  box-shadow: inset 2px 0 0 var(--brand-primary);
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
  font-family: var(--font-mono);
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

/* ---------- 数字人口播创作：选角条 + 步骤化设置 + 监看式任务台 ---------- */

.is-digital .mv-head {
  align-items: flex-end;
  margin-bottom: var(--sp-4);
}

.is-digital .page-subtitle {
  margin: 2px 0 0 48px;
  font-size: 12px;
  line-height: 1.5;
}

.is-digital .mv-layout {
  grid-template-columns: minmax(0, 540px) minmax(0, 1fr);
  gap: var(--sp-5);
}

.cast-bar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  margin-bottom: var(--sp-5);
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.cast-bar:not(.is-empty) {
  border-color: var(--brand-line);
  background:
    linear-gradient(105deg, var(--brand-soft) 0%, transparent 58%),
    var(--bg-sunken);
}

.cast-bar.is-empty {
  border-style: dashed;
}

.cast-avatar {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 50px;
  height: 62px;
  overflow: hidden;
  border: 1px solid var(--brand-line);
  border-radius: var(--radius);
  background: var(--brand-soft);
  color: var(--brand-hover);
  font-family: var(--font-display);
  font-size: 22px;
  font-weight: 700;
  line-height: 1;
}

.cast-avatar img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.cast-empty-mark {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 42px;
  height: 42px;
  border: 1px dashed var(--border-strong);
  border-radius: 50%;
  background: var(--bg-panel);
  color: var(--text-tertiary);
}

.cast-copy {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.cast-kicker {
  font-size: 10px;
  line-height: 1.4;
  color: var(--text-tertiary);
}

.cast-title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  min-width: 0;
}

.cast-name {
  max-width: 100%;
  overflow: hidden;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.cast-chip {
  display: inline-flex;
  flex: none;
  align-items: center;
  padding: 1px 7px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: var(--bg-panel);
  font-size: 10px;
  line-height: 1.6;
  color: var(--text-secondary);
  white-space: nowrap;
}

.cast-chip.is-brand {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.cast-desc {
  display: -webkit-box;
  margin: 0;
  overflow: hidden;
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.cast-switch {
  flex: none;
  align-self: center;
}

.cast-actions {
  display: flex;
  flex: none;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: var(--sp-2);
}

.is-digital .form-section + .form-section {
  margin-top: var(--sp-4);
  padding-top: var(--sp-4);
}

.is-digital .section-heading {
  align-items: center;
  gap: 9px;
  margin-bottom: var(--sp-3);
}

.is-digital .section-heading h3 {
  margin-right: auto;
  font-size: 13.5px;
  letter-spacing: 0.005em;
}

.section-step {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: 1px solid var(--brand-line);
  border-radius: 50%;
  background: var(--brand-soft);
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  line-height: 1;
  color: var(--brand-hover);
}

.is-digital .source-picker {
  gap: 4px;
  margin-bottom: var(--sp-3);
  padding: 4px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.is-digital .source-choice {
  min-height: 38px;
  border-color: transparent;
  border-radius: var(--radius);
  background: transparent;
}

.is-digital .source-choice:hover:not(:disabled) {
  border-color: transparent;
  background: var(--overlay-hover);
}

.is-digital .source-choice.active {
  border-color: var(--brand-line);
  background: var(--bg-elevated);
  box-shadow: var(--card-sheen);
  color: var(--brand-hover);
}

.is-digital .digital-tts {
  gap: 10px;
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.digital-grid-two {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--sp-3);
  margin-top: var(--sp-3);
}

.digital-grid-two :deep(.n-form-item) {
  margin-bottom: 0;
}

/* ---------- 口播音色字段 ---------- */
.voice-field {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
  padding: 11px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-panel);
}

.voice-field.is-locked {
  border-color: var(--brand-line);
  background:
    linear-gradient(105deg, var(--brand-soft) 0%, transparent 60%),
    var(--bg-panel);
}

.voice-field-icon {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border-radius: var(--radius);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.voice-field-copy {
  flex: 1;
  min-width: 0;
}

.voice-field-copy strong {
  display: block;
  overflow: hidden;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.voice-field-copy p {
  margin: 2px 0 0;
  font-size: 11.5px;
  color: var(--text-tertiary);
}

.voice-field-copy p.is-warn {
  color: var(--danger-text);
}

.voice-field-locked,
.voice-field-current {
  display: flex;
  flex: 1 1 220px;
  align-items: center;
  gap: var(--sp-3);
  min-width: 0;
}

.voice-field-badge {
  flex: none;
  padding: 2px 9px;
  border: 1px solid var(--brand-line);
  border-radius: var(--radius-pill);
  background: var(--brand-soft);
  font-size: 10.5px;
  line-height: 1.5;
  color: var(--brand-hover);
  white-space: nowrap;
}

.voice-field-empty {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.voice-field-empty .voice-field-icon {
  background: var(--neutral-soft);
  color: var(--text-tertiary);
}

.voice-field-empty-copy {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.voice-field-empty-copy strong {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
}

.voice-field-empty-copy small {
  font-size: 11.5px;
  color: var(--text-tertiary);
}

.voice-field-empty:hover .voice-field-icon {
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.voice-field-empty:focus-visible {
  outline: none;
  border-radius: var(--radius);
  box-shadow: var(--focus-ring);
}

.is-digital .compose-footer {
  position: sticky;
  z-index: 3;
  bottom: 0;
  margin: var(--sp-5) calc(var(--sp-5) * -1) calc(var(--sp-5) * -1);
  padding: var(--sp-3) var(--sp-5);
  border-top: 1px solid var(--border-subtle);
  border-bottom-right-radius: var(--radius-lg);
  border-bottom-left-radius: var(--radius-lg);
  background: var(--bg-panel);
}

.is-digital .compose-footer :deep(.n-button) {
  min-width: 148px;
  min-height: 40px;
  font-weight: 600;
}

.is-digital .compose-plan {
  font-size: 11.5px;
}

.is-digital .task-idle {
  position: relative;
  min-height: 224px;
  overflow: hidden;
  border-style: solid;
  background: var(--bg-sunken);
}

.is-digital .task-idle::before {
  position: absolute;
  inset: 14px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  content: '';
  pointer-events: none;
}

.is-digital .task-idle::after {
  position: absolute;
  top: 14px;
  left: 14px;
  width: 14px;
  height: 14px;
  border-top: 2px solid var(--brand-line);
  border-left: 2px solid var(--brand-line);
  border-top-left-radius: 2px;
  content: '';
  pointer-events: none;
}

.is-digital .task-idle-icon {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

@media (max-width: 1100px) {
  .mv-layout {
    grid-template-columns: minmax(0, 1fr);
  }

  .is-digital .mv-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 720px) {
  .is-digital .page-subtitle {
    margin-left: 0;
  }

  .cast-bar {
    flex-wrap: wrap;
  }

  .cast-actions {
    flex-direction: column;
    align-items: stretch;
    width: 100%;
  }

  .cast-switch {
    width: 100%;
  }

  .digital-grid-two {
    grid-template-columns: minmax(0, 1fr);
  }

  .is-digital .compose-footer {
    position: static;
    margin: var(--sp-4) 0 0;
    padding: var(--sp-3) 0 0;
    border-bottom-right-radius: 0;
    border-bottom-left-radius: 0;
  }
}

@media (max-width: 768px) {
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
    margin-bottom: var(--sp-5);
  }

  .head-title .page-title {
    font-size: 24px;
  }

  .three-controls,
  .ratio-picker {
    grid-template-columns: minmax(0, 1fr);
  }

  .ratio-option {
    min-height: 46px;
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

@media (prefers-reduced-motion: reduce) {
  .source-choice,
  .ratio-option,
  .audio-drop,
  .reference-add,
  .segment-item,
  .history-item {
    transition: none;
  }
}
</style>
