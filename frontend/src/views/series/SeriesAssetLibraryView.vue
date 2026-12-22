<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useMutation, useQuery } from '@tanstack/vue-query'
import {
  NButton,
  NEmpty,
  NImage,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NSpin,
  NTabPane,
  NTabs,
  NTag,
  useDialog,
  useMessage,
} from 'naive-ui'
import {
  deleteSeriesLibraryAsset,
  getSeriesLibrary,
  getWorkspaceSummary,
  matchSeriesLibraryVoices,
  previewSeriesLibraryVoice,
  renameSeriesLibraryAsset,
  replaceSeriesLibraryAssetImage,
  setSeriesLibraryAssetVoice,
  uploadSeriesLibraryVoiceReference,
} from '@/api/seriesV3'
import { getAudioAssetUrl, listSystemVoices, previewSystemVoice } from '@/api/audio'
import { apiUrl } from '@/api/client'
import { getJob } from '@/api/jobs'
import type {
  SeriesLibraryItem,
  SeriesLibraryVoiceGeneration,
  SeriesLibraryVoiceMatchBatch,
  SeriesLibraryVoiceMode,
  SeriesLibraryVoicePayload,
} from '@/types/seriesV3'
import type { SystemVoice } from '@/types/audio'
import type { Asset } from '@/types/asset'
import AssetRegenDrawer from '@/components/assets/AssetRegenDrawer.vue'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 系列公共资产：在「公共资产出图」出图并存入公共资产库的角色/场景/道具会汇总到这里。
 * 支持移除、上传替换、重新生成；替换/重新生成只改公共副本，不追溯已引入的集。
 */
const route = useRoute()
const message = useMessage()
const dialog = useDialog()

const seriesId = computed(() => String(route.params.id ?? ''))
const activeTab = ref<'character' | 'scene' | 'prop'>('character')
const keywordInput = ref('')
const keyword = ref('')

// 输入防抖：避免每敲一个字都触发一次列表请求
watch(keywordInput, (value, _prev, onCleanup) => {
  const timer = window.setTimeout(() => {
    keyword.value = value.trim()
  }, 250)
  onCleanup(() => window.clearTimeout(timer))
})

const libraryQuery = useQuery({
  queryKey: ['series-library', seriesId, activeTab, keyword],
  queryFn: () =>
    getSeriesLibrary(seriesId.value, {
      asset_type: activeTab.value,
      keyword: keyword.value || undefined,
    }),
  enabled: computed(() => Boolean(seriesId.value)),
  staleTime: 30_000,
  // 同类型下搜索词变化时保留旧列表，避免整页回到加载态闪烁；切换类型则正常进入加载态
  placeholderData: (previousData, previousQuery) =>
    previousQuery?.queryKey?.[2] === activeTab.value ? previousData : undefined,
})

const libraryLoading = computed(
  () => libraryQuery.isPending.value && !libraryQuery.data.value,
)

const workspaceQuery = useQuery({
  queryKey: ['series-workspace', seriesId],
  queryFn: () => getWorkspaceSummary(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const items = computed<SeriesLibraryItem[]>(() => libraryQuery.data.value?.items ?? [])
const episodeNumberById = computed<Record<string, number>>(() => {
  const map: Record<string, number> = {}
  for (const ep of workspaceQuery.data.value?.episodes ?? []) {
    map[ep.episode_id] = ep.episode_number
  }
  return map
})

const TYPE_LABEL: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}

const totalCount = computed(() => {
  const c = workspaceQuery.data.value?.shared_asset_counts
  return c ? c.characters + c.scenes + c.props : 0
})

function sourceLabel(item: SeriesLibraryItem): string {
  if (!item.source_episode_id) return '来源：未知'
  const no = episodeNumberById.value[item.source_episode_id]
  return no ? `来源：第 ${no} 集` : '来源：本连续集某集'
}

/* ---------------- 改名 ---------------- */
const editingId = ref<string | null>(null)
const editingName = ref('')

function startRename(item: SeriesLibraryItem) {
  editingId.value = item.id
  editingName.value = item.name
}

function cancelRename() {
  editingId.value = null
  editingName.value = ''
}

const renameMutation = useMutation({
  mutationFn: (item: SeriesLibraryItem) =>
    renameSeriesLibraryAsset(seriesId.value, item.id, editingName.value.trim()),
  onSuccess: () => {
    message.success('已改名')
    cancelRename()
    void refreshLibrary()
  },
  onError: (err: any) => message.error(err?.message ?? '改名失败'),
})

/* ---------------- 删除 ---------------- */
const deleteMutation = useMutation({
  mutationFn: (itemId: string) => deleteSeriesLibraryAsset(seriesId.value, itemId),
  onSuccess: () => {
    message.success('已移除，后续集不会再自动引入')
    void refreshLibrary()
  },
  onError: (err: any) => message.error(err?.message ?? '移除失败'),
})

function confirmDelete(item: SeriesLibraryItem) {
  dialog.warning({
    title: '从公共资产中移除？',
    content: `「${item.name}」将不再出现在公共资产中；已经引入到某一集的图不受影响。`,
    positiveText: '移除',
    negativeText: '取消',
    onPositiveClick: () => deleteMutation.mutate(item.id),
  })
}

/* ---------------- 上传替换 ---------------- */
const fileInput = ref<HTMLInputElement | null>(null)
const replaceTarget = ref<SeriesLibraryItem | null>(null)
const replaceBusyId = ref<string | null>(null)

function pickReplace(item: SeriesLibraryItem) {
  replaceTarget.value = item
  fileInput.value?.click()
}

async function onFilePicked(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  const item = replaceTarget.value
  input.value = ''
  if (!file || !item) return
  replaceBusyId.value = item.id
  try {
    await replaceSeriesLibraryAssetImage(seriesId.value, item.id, file)
    message.success('已替换公共图（已引入的集保持原图）')
    await refreshLibrary()
  } catch (err: any) {
    message.error(err?.message ?? '替换失败')
  } finally {
    replaceBusyId.value = null
    replaceTarget.value = null
  }
}

/* ---------------- 角色音色 ---------------- */
type VoiceSource = SeriesLibraryVoiceMode

const VOICE_SOURCE_OPTIONS: Array<{ value: VoiceSource; label: string }> = [
  { value: 'preset', label: '系统预设' },
  { value: 'clone', label: '参考音频克隆' },
  { value: 'design', label: '提示词生成' },
]
const LANGUAGE_OPTIONS = [
  { label: '中文', value: 'Chinese' },
  { label: '英文', value: 'English' },
]
const PREVIEW_KEY_CLONE = 'custom-clone-preview'
const PREVIEW_KEY_DESIGN = 'custom-design-preview'
const PREVIEW_KEY_CLONE_REF = 'custom-clone-ref'

const voiceModalVisible = ref(false)
const voiceTarget = ref<SeriesLibraryItem | null>(null)
const voiceSource = ref<VoiceSource>('preset')
const selectedVoiceId = ref<string | null>(null)
const voiceName = ref('')
const voiceLanguage = ref('Chinese')
const voicePreviewText = ref('')
const voiceSaving = ref(false)
const voicePreviewing = ref(false)

// 参考音频克隆
const voiceRefInput = ref<HTMLInputElement | null>(null)
const cloneUploading = ref(false)
const cloneRefToken = ref<string | null>(null)
const cloneRefName = ref('')
const cloneRefDurationMs = ref<number | null>(null)
const cloneRefText = ref('')

// 提示词生成
const designPrompt = ref('')
const designSeed = ref<number | null>(42)

const savedCloneRef = computed(() => {
  const voice = voiceTarget.value?.voice
  if (!voice || voice.mode !== 'clone' || !voice.reference_audio_url) return null
  return voice.reference_audio_url
})
const cloneRefReady = computed(() => Boolean(cloneRefToken.value || savedCloneRef.value))
const customPreviewKey = computed(() =>
  voiceSource.value === 'clone' ? PREVIEW_KEY_CLONE : PREVIEW_KEY_DESIGN,
)
const canPreviewCustomVoice = computed(() => {
  if (voiceSource.value === 'clone') return cloneRefReady.value
  if (voiceSource.value === 'design') return Boolean(designPrompt.value.trim())
  return false
})
const canSaveVoice = computed(() => {
  if (voiceSource.value === 'preset') return Boolean(selectedVoiceId.value)
  if (voiceSource.value === 'clone') return cloneRefReady.value
  return Boolean(designPrompt.value.trim())
})
/** 弹窗当前 design 表单与已保存快照一致时，可直接复用已保存试听音频 */
const savedDesignAuditionUrl = computed(() => {
  const voice = voiceTarget.value?.voice
  if (voiceSource.value !== 'design' || !voice || voice.mode !== 'design' || !voice.audition_audio_url) {
    return null
  }
  const samePrompt = designPrompt.value.trim() === (voice.design_prompt ?? '').trim()
  const sameLanguage = voiceLanguage.value === (voice.language === 'English' ? 'English' : 'Chinese')
  const sameSeed = (designSeed.value ?? 42) === (voice.seed ?? 42)
  const previewText = voicePreviewText.value.trim()
  const savedText = (voice.audition_text ?? '').trim()
  const sameText = !previewText || previewText === savedText
  return samePrompt && sameLanguage && sameSeed && sameText ? voice.audition_audio_url : null
})

const systemVoicesQuery = useQuery({
  queryKey: ['system-voices-picker'],
  queryFn: () => listSystemVoices({ enabled: true }),
  enabled: computed(() => voiceModalVisible.value),
  staleTime: 60_000,
})
const systemVoices = computed<SystemVoice[]>(
  () => systemVoicesQuery.data.value?.items ?? [],
)

function voiceSourceLabel(mode?: string | null): string {
  return VOICE_SOURCE_OPTIONS.find((o) => o.value === mode)?.label ?? '系统预设'
}

function openVoice(item: SeriesLibraryItem) {
  const v = item.voice
  voiceTarget.value = item
  voiceSource.value = v?.mode ?? 'preset'
  selectedVoiceId.value = v?.voice_library_id ?? null
  voiceName.value = v && v.mode !== 'preset' ? v.voice_name : ''
  voiceLanguage.value = v?.language === 'English' ? 'English' : 'Chinese'
  voicePreviewText.value = v?.mode === 'design' ? (v.audition_text ?? '') : ''
  cloneRefToken.value = null
  cloneRefName.value = ''
  cloneRefDurationMs.value = null
  cloneRefText.value = v?.mode === 'clone' ? (v.reference_text ?? '') : ''
  designPrompt.value = v?.mode === 'design' ? (v.design_prompt ?? '') : ''
  designSeed.value = v?.mode === 'design' ? (v.seed ?? 42) : 42
  stopPreview()
  voiceModalVisible.value = true
}

function selectVoiceSource(source: VoiceSource) {
  if (voiceSource.value === source) return
  stopPreview()
  voiceSource.value = source
}

function closeVoice() {
  stopPreview()
  voiceModalVisible.value = false
  voiceTarget.value = null
  cloneRefToken.value = null
  cloneRefName.value = ''
  cloneRefDurationMs.value = null
}

async function saveVoice() {
  const item = voiceTarget.value
  if (!item || !canSaveVoice.value) return
  const source = voiceSource.value
  const payload: SeriesLibraryVoicePayload =
    source === 'preset'
      ? {
          mode: 'preset',
          voice_library_id: selectedVoiceId.value,
          language: voiceLanguage.value,
        }
      : source === 'clone'
        ? {
            mode: 'clone',
            voice_name: voiceName.value.trim() || null,
            language: voiceLanguage.value,
            reference_audio_token: cloneRefToken.value,
            reference_text: cloneRefText.value.trim() || null,
          }
        : {
            mode: 'design',
            voice_name: voiceName.value.trim() || null,
            language: voiceLanguage.value,
            design_prompt: designPrompt.value.trim(),
            seed: designSeed.value ?? 42,
          }
  voiceSaving.value = true
  try {
    await setSeriesLibraryAssetVoice(seriesId.value, item.id, payload)
    message.success('已保存角色音色，并同步到本系列各集同名角色')
    closeVoice()
    await refreshLibrary()
  } catch (err: any) {
    message.error(err?.message ?? '保存音色失败')
  } finally {
    voiceSaving.value = false
  }
}

async function clearVoice() {
  const item = voiceTarget.value
  if (!item) return
  if (!item.voice) {
    closeVoice()
    return
  }
  voiceSaving.value = true
  try {
    await setSeriesLibraryAssetVoice(seriesId.value, item.id, null)
    message.success('已清除角色音色，并同步更新各集角色音色')
    closeVoice()
    await refreshLibrary()
  } catch (err: any) {
    message.error(err?.message ?? '清除音色失败')
  } finally {
    voiceSaving.value = false
  }
}

function pickVoiceRef() {
  voiceRefInput.value?.click()
}

const voiceMatchPolling = ref(false)
const voiceBatchJustFinished = ref(false)
let voiceMatchPollToken = 0

type LocalVoiceStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled'

interface StoredVoiceTask {
  job_id: string
  status: LocalVoiceStatus
  error?: string | null
  design_prompt?: string | null
  language?: string | null
  seed?: number | null
}

interface StoredVoiceBatch {
  batch_id: string | null
  total: number
  tasks: Record<string, StoredVoiceTask>
}

const VOICE_BATCH_STORAGE_PREFIX = 'dlab.library.voice-batch.'
const localVoiceBatch = ref<StoredVoiceBatch | null>(null)

function voiceBatchStorageKey() {
  return `${VOICE_BATCH_STORAGE_PREFIX}${seriesId.value}`
}

function loadStoredVoiceBatch() {
  if (!seriesId.value) return
  try {
    const raw = window.localStorage.getItem(voiceBatchStorageKey())
    if (!raw) {
      localVoiceBatch.value = null
      return
    }
    const parsed = JSON.parse(raw) as StoredVoiceBatch
    localVoiceBatch.value = parsed?.tasks ? parsed : null
  } catch {
    localVoiceBatch.value = null
  }
}

function persistLocalVoiceBatch(batch: StoredVoiceBatch | null) {
  localVoiceBatch.value = batch
  if (!seriesId.value) return
  try {
    const key = voiceBatchStorageKey()
    if (batch) window.localStorage.setItem(key, JSON.stringify(batch))
    else window.localStorage.removeItem(key)
  } catch {
    // 本地缓存失败不影响任务状态，后端返回的 voice_generation 仍可恢复
  }
}

function normalizeLocalJobStatus(status: string): LocalVoiceStatus {
  if (status === 'running') return 'running'
  if (status === 'succeeded') return 'succeeded'
  if (status === 'failed' || status === 'lost') return 'failed'
  if (status === 'cancelled' || status === 'canceled') return 'cancelled'
  return 'queued'
}

const localVoiceBatchView = computed<SeriesLibraryVoiceMatchBatch | null>(() => {
  const batch = localVoiceBatch.value
  if (!batch) return null
  const tasks = Object.values(batch.tasks ?? {})
  if (!tasks.length) return null
  const succeeded = tasks.filter((t) => t.status === 'succeeded').length
  const failed = tasks.filter((t) => t.status === 'failed' || t.status === 'cancelled').length
  const running = tasks.filter((t) => t.status === 'running').length
  const queued = tasks.filter((t) => t.status === 'queued').length
  return {
    batch_id: batch.batch_id ?? '',
    total: Math.max(batch.total || 0, tasks.length),
    done: succeeded + failed,
    succeeded,
    failed,
    running,
    queued,
    active: running + queued > 0,
  }
})

const voiceBatch = computed<SeriesLibraryVoiceMatchBatch | null>(() => {
  const backend = libraryQuery.data.value?.voice_match_batch ?? null
  const local = localVoiceBatchView.value
  if (backend?.active) return backend
  if (local?.active) return local
  return backend ?? local
})
const voiceBatchActive = computed(() => Boolean(voiceBatch.value?.active))
const voiceBatchPercent = computed(() => {
  const b = voiceBatch.value
  if (!b || b.total <= 0) return 0
  return Math.min(100, Math.round((b.done / b.total) * 100))
})
const showVoiceBatchBanner = computed(() =>
  Boolean(voiceBatch.value && (voiceBatch.value.active || voiceBatchJustFinished.value)),
)
const voiceMatchBusy = computed(
  () => voiceMatchMutation.isPending.value || voiceMatchPolling.value || voiceBatchActive.value,
)

function stopVoiceMatchPolling() {
  voiceMatchPollToken += 1
  voiceMatchPolling.value = false
}

function localTaskForItem(item: SeriesLibraryItem): StoredVoiceTask | null {
  const task = localVoiceBatch.value?.tasks?.[item.id]
  if (!task) return null
  const voice = item.voice
  if (!voice || voice.mode !== 'design') return null
  if (task.design_prompt && voice.design_prompt !== task.design_prompt) return null
  if (task.language && (voice.language ?? '') !== task.language) return null
  if (task.seed != null && voice.seed !== task.seed) return null
  return task
}

function effectiveVoiceGeneration(item: SeriesLibraryItem): SeriesLibraryVoiceGeneration | null {
  const backend = item.voice_generation ?? null
  if (backend && (backend.status === 'queued' || backend.status === 'running')) return backend
  const local = localTaskForItem(item)
  if (local && (local.status === 'queued' || local.status === 'running')) {
    return { status: local.status, job_id: local.job_id, error: local.error ?? null }
  }
  if (backend) return backend
  if (!local) return null
  return { status: local.status, job_id: local.job_id, error: local.error ?? null }
}

async function pollVoiceMatchBatch() {
  if (voiceMatchPolling.value) return
  const token = ++voiceMatchPollToken
  voiceMatchPolling.value = true
  let attempts = 0
  let sawActive = false
  try {
    while (voiceMatchPollToken === token) {
      await refreshLibrary()
      if (voiceMatchPollToken !== token) return
      const batch = libraryQuery.data.value?.voice_match_batch
      if (!batch) break
      if (batch.active) sawActive = true
      if (!batch.active) break
      if (attempts >= 600) {
        message.warning('音色/试听音频仍在后台生成，稍后刷新页面可查看进度')
        return
      }
      attempts += 1
      await new Promise((resolve) => setTimeout(resolve, 2000))
    }
    if (voiceMatchPollToken !== token) return
    const batch = libraryQuery.data.value?.voice_match_batch
    if (!sawActive || !batch) return
    voiceBatchJustFinished.value = true
    if (batch.failed > 0) {
      message.warning(
        `音色生成完成：${batch.succeeded} 个成功、${batch.failed} 个失败；可进入对应角色「设音色」重新生成试听`,
      )
    } else {
      message.success(`已为 ${batch.total} 个角色生成音色与试听音频，并同步到各集角色`)
    }
  } finally {
    if (voiceMatchPollToken === token) voiceMatchPolling.value = false
  }
}

/** 轮询本批次各任务的 Job 状态，并同步刷新公共库里的音色与试听音频 */
async function pollLocalVoiceTasks() {
  if (!localVoiceBatch.value) return
  const token = ++voiceMatchPollToken
  voiceMatchPolling.value = true
  let attempts = 0
  let sawActive = false
  try {
    while (voiceMatchPollToken === token) {
      const batch = localVoiceBatch.value
      if (!batch) break
      const activeTasks = Object.entries(batch.tasks).filter(
        ([, task]) => task.status === 'queued' || task.status === 'running',
      )
      if (activeTasks.length) {
        sawActive = true
        const results = await Promise.all(
          activeTasks.map(async ([itemId, task]) => {
            try {
              const job = await getJob(task.job_id)
              return {
                itemId,
                status: normalizeLocalJobStatus(job.status),
                error: job.error_msg ?? null,
              }
            } catch {
              return null
            }
          }),
        )
        if (voiceMatchPollToken !== token) return
        const current = localVoiceBatch.value
        if (!current) break
        let changed = false
        const nextTasks = { ...current.tasks }
        for (const result of results) {
          if (!result) continue
          const task = nextTasks[result.itemId]
          if (!task) continue
          if (task.status !== result.status || (result.error && task.error !== result.error)) {
            nextTasks[result.itemId] = {
              ...task,
              status: result.status,
              error: result.error ?? task.error ?? null,
            }
            changed = true
          }
        }
        if (changed) persistLocalVoiceBatch({ ...current, tasks: nextTasks })
      }
      await refreshLibrary()
      if (voiceMatchPollToken !== token) return
      const current = localVoiceBatch.value
      if (!current) break
      const stillActive = Object.values(current.tasks).some(
        (task) => task.status === 'queued' || task.status === 'running',
      )
      if (!stillActive) break
      if (attempts >= 600) {
        message.warning('音色/试听音频仍在后台生成，稍后刷新页面可查看进度')
        return
      }
      attempts += 1
      await new Promise((resolve) => setTimeout(resolve, 2000))
    }
    if (voiceMatchPollToken !== token) return
    if (!sawActive) return
    const view = localVoiceBatchView.value
    if (!view) return
    voiceBatchJustFinished.value = true
    if (view.failed > 0) {
      message.warning(
        `音色生成完成：${view.succeeded} 个成功、${view.failed} 个失败；可进入对应角色「设音色」重新生成试听`,
      )
    } else {
      message.success(`已为 ${view.total} 个角色生成音色与试听音频，并同步到各集角色`)
    }
  } finally {
    if (voiceMatchPollToken === token) voiceMatchPolling.value = false
  }
}

const voiceMatchMutation = useMutation({
  mutationFn: () => matchSeriesLibraryVoices(seriesId.value),
  onSuccess: (result) => {
    voiceBatchJustFinished.value = false
    if (result.total === 0) {
      void refreshLibrary()
      message.info(
        result.skipped.length
          ? '角色都已设置音色，已跳过'
          : '暂无可生成音色的角色',
      )
      return
    }
    const skipped = result.skipped.length
      ? `，跳过 ${result.skipped.length} 个已设置音色的角色`
      : ''
    message.info(`已为 ${result.total} 个角色生成音色，正在生成试听音频${skipped}`)
    const jobs = result.jobs ?? {}
    if (!Object.keys(jobs).length) {
      void refreshLibrary()
      message.warning('音色已保存，但未找到试听音频任务')
      return
    }
    const tasks: Record<string, StoredVoiceTask> = {}
    for (const match of result.matched) {
      const jobId = jobs[match.item_id] ?? match.job_id
      if (!jobId) continue
      tasks[match.item_id] = {
        job_id: jobId,
        status: 'queued',
        design_prompt: match.design_prompt ?? null,
        language: match.language ?? null,
        seed: match.seed ?? null,
      }
    }
    persistLocalVoiceBatch({ batch_id: result.batch_id ?? null, total: result.total, tasks })
    void pollLocalVoiceTasks()
  },
  onError: (err: any) => message.error(err?.message ?? '自动生成音色失败'),
})

function startVoiceMatch() {
  voiceBatchJustFinished.value = false
  voiceMatchMutation.mutate()
}

const voiceMatchButtonText = computed(() => {
  if (voiceMatchMutation.isPending.value) return '生成音色中…'
  const batch = voiceBatch.value
  if (batch?.active) {
    return `音色生成中 ${Math.min(batch.done, batch.total)}/${batch.total}`
  }
  return '一键自动生成音色'
})

// 切换系列或刷新页面时从本地缓存恢复本批任务；若仍在生成则继续轮询
watch(
  seriesId,
  () => {
    stopVoiceMatchPolling()
    voiceBatchJustFinished.value = false
    loadStoredVoiceBatch()
    if (localVoiceBatchView.value?.active) void pollLocalVoiceTasks()
  },
  { immediate: true },
)

// 新后端返回整体批次状态时（例如换设备/清除了本地缓存），按列表状态恢复轮询
watch(
  () => [activeTab.value, voiceBatchActive.value] as const,
  ([tab, active]) => {
    if (tab === 'character' && active && !voiceMatchPolling.value) {
      void pollVoiceMatchBatch()
    }
  },
  { immediate: true },
)

type VoiceStateTone = 'queued' | 'running' | 'done' | 'failed' | 'idle'

function voiceGenerationState(item: SeriesLibraryItem): {
  label: string
  tone: VoiceStateTone
  spinning: boolean
  title: string
} {
  const generation = effectiveVoiceGeneration(item)
  const status = generation?.status
  if (status === 'queued') {
    return { label: '排队中', tone: 'queued', spinning: false, title: '等待后台任务调度' }
  }
  if (status === 'running') {
    return { label: '处理中', tone: 'running', spinning: true, title: '正在生成音色试听音频' }
  }
  if (status === 'failed' || status === 'cancelled') {
    return {
      label: '生成失败',
      tone: 'failed',
      spinning: false,
      title: generation?.error || '试听音频生成失败，可进入「设音色」重新生成试听',
    }
  }
  if (item.voice) {
    return { label: '已完成', tone: 'done', spinning: false, title: '音色已设置' }
  }
  return { label: '未设置', tone: 'idle', spinning: false, title: '尚未设置音色' }
}

async function onVoiceRefPicked(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  const item = voiceTarget.value
  if (!file || !item) return
  cloneUploading.value = true
  try {
    const draft = await uploadSeriesLibraryVoiceReference(seriesId.value, item.id, file)
    cloneRefToken.value = draft.token
    cloneRefName.value = draft.original_name
    cloneRefDurationMs.value = draft.duration_ms
    message.success(`已上传参考音频（${(draft.duration_ms / 1000).toFixed(1)} 秒）`)
  } catch (err: any) {
    message.error(err?.message ?? '上传参考音频失败')
  } finally {
    cloneUploading.value = false
  }
}

const playingCode = ref<string | null>(null)
const previewingCodes = ref<Set<string>>(new Set())
let currentAudio: HTMLAudioElement | null = null

function stopPreview() {
  currentAudio?.pause()
  currentAudio = null
  playingCode.value = null
}

function playPreview(key: string, url: string) {
  currentAudio?.pause()
  const sourceUrl = url.startsWith('/api/') ? apiUrl(url.slice(4)) : url
  const audio = new Audio(sourceUrl)
  currentAudio = audio
  playingCode.value = key
  audio.onended = () => {
    if (currentAudio === audio) currentAudio = null
    playingCode.value = null
  }
  audio.play().catch(() => {
    if (currentAudio === audio) currentAudio = null
    playingCode.value = null
    message.error('音频播放失败')
  })
}

function auditionKey(itemId: string) {
  return `audition-${itemId}`
}

function toggleSavedAudition(item: SeriesLibraryItem) {
  const url = item.voice?.audition_audio_url
  if (!url) return
  const key = auditionKey(item.id)
  if (playingCode.value === key && currentAudio) {
    stopPreview()
    return
  }
  playPreview(key, url)
}

function playSavedReference() {
  const url = savedCloneRef.value
  if (!url) return
  if (playingCode.value === PREVIEW_KEY_CLONE_REF && currentAudio) {
    stopPreview()
    return
  }
  playPreview(PREVIEW_KEY_CLONE_REF, url)
}

async function togglePreview(voice: SystemVoice) {
  const code = voice.voice_code
  if (playingCode.value === code && currentAudio) {
    stopPreview()
    return
  }
  previewingCodes.value.add(code)
  try {
    const r = await previewSystemVoice(code)
    if (r.cached && r.audio_url) {
      playPreview(code, r.asset_id ? getAudioAssetUrl(r.asset_id) : apiUrl(r.audio_url))
      return
    }
    if (r.job_id) {
      message.info('试听音频生成中，请稍候…')
      await pollPreviewJob(code, r.job_id, 0)
    }
  } catch (err: any) {
    message.error(`试听失败：${err?.message ?? '未知错误'}`)
  } finally {
    previewingCodes.value.delete(code)
  }
}

async function toggleCustomPreview(forceRegenerate = false) {
  const item = voiceTarget.value
  const source = voiceSource.value
  if (!item || source === 'preset') return
  const key = customPreviewKey.value
  if (playingCode.value === key && currentAudio) {
    stopPreview()
    if (!forceRegenerate) return
  }
  if (!canPreviewCustomVoice.value || voicePreviewing.value) return
  // 表单与已保存快照一致时优先播放已保存试听；仅「重新生成试听」才重新调用工作流
  if (!forceRegenerate && source === 'design' && savedDesignAuditionUrl.value) {
    playPreview(key, savedDesignAuditionUrl.value)
    return
  }
  voicePreviewing.value = true
  try {
    const r = await previewSeriesLibraryVoice(seriesId.value, item.id, {
      mode: source,
      text: voicePreviewText.value.trim() || null,
      language: voiceLanguage.value,
      design_prompt: source === 'design' ? designPrompt.value.trim() : null,
      seed: source === 'design' ? (designSeed.value ?? 42) : null,
      reference_audio_token: source === 'clone' ? cloneRefToken.value : null,
      reference_text: source === 'clone' ? cloneRefText.value.trim() || null : null,
    })
    message.info('试听音频生成中，请稍候…')
    const result = await pollPreviewJob(key, r.job_id, 0)
    if (result === 'succeeded' && source === 'design') {
      await refreshLibrary()
    }
  } catch (err: any) {
    message.error(`试听失败：${err?.message ?? '未知错误'}`)
  } finally {
    voicePreviewing.value = false
  }
}

async function pollPreviewJob(
  key: string,
  jobId: string,
  attempt: number,
): Promise<'succeeded' | 'failed' | 'timeout' | 'closed' | 'no_asset'> {
  if (attempt > 60) {
    message.warning('试听任务耗时较长，请稍后再试')
    return 'timeout'
  }
  await new Promise((resolve) => setTimeout(resolve, 3000))
  if (!voiceModalVisible.value) return 'closed'
  try {
    const job = await getJob(jobId)
    if (job.status === 'succeeded') {
      const assets =
        ((job.result as { assets?: Array<{ asset_id?: string; asset_type?: string }> } | null)
          ?.assets) ?? []
      const assetId = (assets.find((a) => a.asset_type === 'audio') ?? assets[0])?.asset_id
      if (assetId) {
        playPreview(key, getAudioAssetUrl(assetId))
        return 'succeeded'
      }
      message.warning('试听任务完成但未找到音频资产')
      return 'no_asset'
    }
    if (job.status === 'failed' || job.status === 'lost' || job.status === 'cancelled') {
      message.error(
        job.error_msg ? `试听音频生成失败：${job.error_msg}` : '试听音频生成失败，请稍后重试',
      )
      return 'failed'
    }
    return await pollPreviewJob(key, jobId, attempt + 1)
  } catch {
    return await pollPreviewJob(key, jobId, attempt + 1)
  }
}

onBeforeUnmount(() => {
  stopVoiceMatchPolling()
  stopPreview()
})

/* ---------------- 重新生成 ---------------- */
const regenVisible = ref(false)
const regenItem = ref<SeriesLibraryItem | null>(null)
const regenAsset = computed<Asset | null>(() => regenItem.value?.source_asset ?? null)

function openRegen(item: SeriesLibraryItem) {
  if (!item.source_asset) {
    message.warning('这条素材没有可重新生成的源资产，请使用「替换」上传新图')
    return
  }
  regenItem.value = item
  regenVisible.value = true
}

async function refreshLibrary() {
  await Promise.all([
    libraryQuery.refetch(),
    workspaceQuery.refetch(),
  ])
  const target = voiceTarget.value
  if (target) {
    const latest = (libraryQuery.data.value?.items ?? []).find((i) => i.id === target.id)
    if (latest) voiceTarget.value = latest
  }
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="library">
    <n-spin :show="libraryLoading">
      <header class="page-head">
        <div class="head-text">
          <h2 class="page-title">公共资产</h2>
          <p class="sub">
            在「公共资产出图」出图并存入公共资产库的角色 / 场景 / 道具会汇总到这里；后续集解析完成时按同名自动引入一张独立快照。
          </p>
        </div>
        <div class="head-meta">
          <span class="meta-chip">公共素材 <b>{{ totalCount }}</b></span>
        </div>
      </header>

      <n-tabs v-model:value="activeTab" type="line" animated>
        <n-tab-pane
          v-for="tab in (['character', 'scene', 'prop'] as const)"
          :key="tab"
          :name="tab"
          :tab="TYPE_LABEL[tab]"
        >
          <div class="toolbar">
            <n-input
              v-model:value="keywordInput"
              size="small"
              clearable
              placeholder="搜索名称"
              class="search"
            />
            <n-button
              v-if="tab === 'character'"
              size="small"
              secondary
              :loading="voiceMatchBusy"
              :disabled="!items.length || voiceMatchBusy"
              @click="startVoiceMatch"
            >
              {{ voiceMatchButtonText }}
            </n-button>
            <span class="hint">
              {{ items.length }} 个{{ TYPE_LABEL[tab] }}
              <template v-if="libraryQuery.isFetching.value"> · 加载中…</template>
            </span>
          </div>

          <div v-if="tab === 'character' && showVoiceBatchBanner" class="voice-batch-panel">
            <div class="voice-batch-head">
              <span class="voice-batch-title">
                {{ voiceBatch?.active ? '音色生成进度' : '音色生成已完成' }}
              </span>
              <span class="voice-batch-count">
                已完成 {{ voiceBatch?.done ?? 0 }} / {{ voiceBatch?.total ?? 0 }}
              </span>
            </div>
            <div class="voice-batch-track">
              <div
                class="voice-batch-fill"
                :class="{ 'is-active': voiceBatch?.active }"
                :style="{ width: `${voiceBatchPercent}%` }"
              />
            </div>
            <div class="voice-batch-stats">
              <span v-if="voiceBatch?.queued" class="batch-stat batch-stat--queued">
                排队中 {{ voiceBatch.queued }}
              </span>
              <span v-if="voiceBatch?.running" class="batch-stat batch-stat--running">
                处理中 {{ voiceBatch.running }}
              </span>
              <span v-if="voiceBatch?.succeeded" class="batch-stat batch-stat--done">
                已完成 {{ voiceBatch.succeeded }}
              </span>
              <span v-if="voiceBatch?.failed" class="batch-stat batch-stat--failed">
                生成失败 {{ voiceBatch.failed }}
              </span>
            </div>
          </div>

          <div v-if="!items.length" class="empty-block">
            <p>还没有{{ TYPE_LABEL[tab] }}素材。</p>
            <p class="hint">在「公共资产出图」完成出图并存入公共资产库后，这里会自动出现。</p>
          </div>

          <div v-else class="asset-grid">
            <article v-for="item in items" :key="item.id" class="asset-card">
              <div class="card-cover">
                <n-image
                  :src="item.thumb_url || item.file_url"
                  :alt="item.name"
                  object-fit="cover"
                  class="cover-img"
                />
                <span v-if="replaceBusyId === item.id" class="cover-busy">替换中…</span>
              </div>

              <div class="card-body">
                <template v-if="editingId === item.id">
                  <n-input
                    v-model:value="editingName"
                    size="tiny"
                    maxlength="200"
                    @keydown.enter="renameMutation.mutate(item)"
                    @keydown.esc="cancelRename"
                  />
                  <div class="edit-actions">
                    <n-button
                      size="tiny"
                      type="primary"
                      :loading="renameMutation.isPending.value"
                      @click="renameMutation.mutate(item)"
                    >
                      保存
                    </n-button>
                    <n-button size="tiny" quaternary @click="cancelRename">取消</n-button>
                  </div>
                </template>
                <template v-else>
                  <div class="name-row">
                    <b class="asset-name" :title="item.name">{{ item.name }}</b>
                    <button type="button" class="rename-link" @click="startRename(item)">改名</button>
                  </div>
                  <span class="asset-meta">{{ sourceLabel(item) }}</span>
                  <span v-if="item.asset_type === 'character'" class="asset-meta voice-meta">
                    <span class="voice-meta-text">
                      <template v-if="item.voice">
                        音色：{{ item.voice.voice_name }} · {{ voiceSourceLabel(item.voice.mode) }}
                      </template>
                      <template v-else>音色：未设置</template>
                    </span>
                    <span
                      class="voice-state"
                      :class="`voice-state--${voiceGenerationState(item).tone}`"
                      :title="voiceGenerationState(item).title"
                    >
                      <span
                        v-if="voiceGenerationState(item).spinning"
                        class="voice-state-spinner"
                        aria-hidden="true"
                      />
                      {{ voiceGenerationState(item).label }}
                    </span>
                  </span>
                  <div class="card-actions">
                    <n-button
                      v-if="item.asset_type === 'character'"
                      size="tiny"
                      quaternary
                      @click="openVoice(item)"
                    >
                      {{ item.voice ? '改音色' : '设音色' }}
                    </n-button>
                    <n-button
                      v-if="item.asset_type === 'character' && item.voice?.audition_audio_url"
                      size="tiny"
                      quaternary
                      @click="toggleSavedAudition(item)"
                    >
                      {{ playingCode === auditionKey(item.id) ? '停止' : '试听' }}
                    </n-button>
                    <n-button size="tiny" quaternary @click="pickReplace(item)">替换</n-button>
                    <n-button
                      size="tiny"
                      quaternary
                      :disabled="!item.source_asset"
                      @click="openRegen(item)"
                    >
                      重新生成
                    </n-button>
                    <n-button size="tiny" quaternary @click="confirmDelete(item)">移除</n-button>
                  </div>
                </template>
              </div>
            </article>
          </div>
        </n-tab-pane>
      </n-tabs>

      <input
        ref="fileInput"
        type="file"
        accept="image/png,image/jpeg,image/webp,image/bmp"
        class="hidden-input"
        @change="onFilePicked"
      />

      <AssetRegenDrawer
        v-model:show="regenVisible"
        :asset="regenAsset"
        @refresh="refreshLibrary"
      />

      <n-modal
        v-model:show="voiceModalVisible"
        preset="card"
        :title="voiceTarget ? `角色音色 · ${voiceTarget.name}` : '角色音色'"
        class="voice-modal"
        :style="{ width: '640px', maxWidth: '94vw' }"
        @after-leave="stopPreview"
      >
        <p class="voice-hint">
          系列内统一音色：保存或清除后会同步到本系列各集同名角色的音色，新引入的集也会自动继承。
        </p>

        <div class="voice-source-tabs" role="tablist">
          <button
            v-for="opt in VOICE_SOURCE_OPTIONS"
            :key="opt.value"
            type="button"
            class="voice-source-tab"
            :class="{ active: voiceSource === opt.value }"
            @click="selectVoiceSource(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>

        <div class="voice-body">
          <template v-if="voiceSource === 'preset'">
            <n-spin :show="systemVoicesQuery.isPending.value">
              <n-empty
                v-if="!systemVoices.length"
                description="系统音色库为空或已全部停用"
              />
              <div v-else class="voice-grid">
                <div
                  v-for="v in systemVoices"
                  :key="v.id"
                  class="voice-option"
                  :class="{ active: selectedVoiceId === v.id }"
                  role="button"
                  tabindex="0"
                  @click="selectedVoiceId = v.id"
                  @keydown.enter="selectedVoiceId = v.id"
                >
                  <div class="voice-option-main">
                    <div class="voice-option-name">
                      {{ v.name }}
                      <n-tag size="tiny" :bordered="false">
                        {{ v.gender_presentation === 'male' ? '男' : '女' }}
                      </n-tag>
                    </div>
                    <div class="voice-option-desc">{{ v.description }}</div>
                  </div>
                  <div class="voice-option-actions">
                    <n-button
                      size="tiny"
                      :loading="previewingCodes.has(v.voice_code)"
                      @click.stop="togglePreview(v)"
                    >
                      {{ playingCode === v.voice_code ? '停止' : '试听' }}
                    </n-button>
                  </div>
                </div>
              </div>
            </n-spin>
          </template>

          <template v-else-if="voiceSource === 'clone'">
            <div class="voice-field">
              <span class="field-label">参考音频</span>
              <div class="ref-row">
                <n-button size="small" :loading="cloneUploading" @click="pickVoiceRef">
                  {{ cloneRefReady ? '重新上传' : '选择音频文件' }}
                </n-button>
                <span class="field-hint">mp3 / wav / flac / m4a，3–30 秒，≤20MB</span>
              </div>
              <div v-if="cloneRefToken" class="ref-file">
                已选择：{{ cloneRefName }}
                <template v-if="cloneRefDurationMs">
                  （{{ (cloneRefDurationMs / 1000).toFixed(1) }} 秒）
                </template>
              </div>
              <div v-else-if="savedCloneRef" class="ref-file">
                当前已保存参考音频
                <n-button size="tiny" quaternary @click="playSavedReference">
                  {{ playingCode === PREVIEW_KEY_CLONE_REF ? '停止' : '播放' }}
                </n-button>
              </div>
            </div>
            <div class="voice-field">
              <span class="field-label">参考音频台词（选填）</span>
              <n-input
                v-model:value="cloneRefText"
                size="small"
                maxlength="500"
                placeholder="填写参考音频里说的内容，可提升克隆相似度"
              />
            </div>
            <div class="voice-field">
              <span class="field-label">音色名称（选填）</span>
              <n-input
                v-model:value="voiceName"
                size="small"
                maxlength="100"
                placeholder="例如：林晓专属音色"
              />
            </div>
          </template>

          <template v-else>
            <div class="voice-field">
              <span class="field-label">音色描述（提示词）</span>
              <n-input
                v-model:value="designPrompt"
                type="textarea"
                :rows="3"
                maxlength="500"
                show-count
                placeholder="例如：清澈温柔的年轻女声，语速偏慢，带一点气声"
              />
            </div>
            <div class="voice-grid-2">
              <div class="voice-field">
                <span class="field-label">音色名称（选填）</span>
                <n-input
                  v-model:value="voiceName"
                  size="small"
                  maxlength="100"
                  placeholder="例如：温柔旁白音"
                />
              </div>
              <div class="voice-field">
                <span class="field-label">随机种子</span>
                <n-input-number
                  v-model:value="designSeed"
                  size="small"
                  :min="0"
                  :max="2147483647"
                  :show-button="false"
                  placeholder="42"
                />
              </div>
            </div>
          </template>

          <template v-if="voiceSource !== 'preset'">
            <div class="voice-field">
              <span class="field-label">语言</span>
              <n-select v-model:value="voiceLanguage" size="small" :options="LANGUAGE_OPTIONS" />
            </div>
            <div class="voice-field">
              <span class="field-label">试听台词（选填）</span>
              <n-input
                v-model:value="voicePreviewText"
                size="small"
                maxlength="500"
                placeholder="留空则使用默认试听台词"
              />
            </div>
            <div class="voice-preview-row">
              <n-button
                size="small"
                :type="playingCode === customPreviewKey ? 'default' : 'primary'"
                :loading="voicePreviewing"
                :disabled="!canPreviewCustomVoice"
                @click="toggleCustomPreview()"
              >
                {{
                  playingCode === customPreviewKey
                    ? '停止试听'
                    : voicePreviewing
                      ? '生成中…'
                      : '试听当前音色'
                }}
              </n-button>
              <n-button
                v-if="voiceSource === 'design' && savedDesignAuditionUrl"
                size="small"
                quaternary
                :loading="voicePreviewing"
                :disabled="!canPreviewCustomVoice"
                @click="toggleCustomPreview(true)"
              >
                重新生成试听
              </n-button>
              <span class="field-hint">
                {{
                  voiceSource === 'clone'
                    ? '先用参考音频生成试听，再保存'
                    : savedDesignAuditionUrl
                      ? '已保存试听音频，可直接播放；重新生成后会覆盖保存'
                      : '按提示词生成试听，满意后再保存'
                }}
              </span>
            </div>
          </template>
        </div>

        <input
          ref="voiceRefInput"
          type="file"
          accept="audio/mpeg,audio/wav,audio/flac,audio/mp4,.mp3,.wav,.flac,.m4a"
          class="hidden-input"
          @change="onVoiceRefPicked"
        />

        <template #footer>
          <div class="voice-modal-foot">
            <n-button
              size="small"
              quaternary
              :disabled="!voiceTarget?.voice"
              :loading="voiceSaving"
              @click="clearVoice"
            >
              清除音色
            </n-button>
            <div class="voice-modal-foot-right">
              <n-button size="small" @click="closeVoice">取消</n-button>
              <n-button
                size="small"
                type="primary"
                :disabled="!canSaveVoice"
                :loading="voiceSaving"
                @click="saveVoice"
              >
                保存
              </n-button>
            </div>
          </div>
        </template>
      </n-modal>
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.page-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 22px;
  font-weight: 600;
  color: var(--text-primary);
}
.sub {
  margin: var(--sp-2) 0 var(--sp-5);
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-secondary);
  max-width: 720px;
}
.head-meta {
  padding-top: var(--sp-2);
}
.meta-chip {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  padding: 4px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  font-size: 12px;
  color: var(--text-tertiary);
}
.meta-chip b {
  font-family: var(--font-mono);
  font-size: 14px;
  color: var(--text-primary);
}
.toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
  flex-wrap: wrap;
}
.search {
  max-width: 280px;
}
.hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.voice-batch-panel {
  margin-bottom: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--brand-line);
  border-radius: var(--radius-lg);
  background: var(--brand-soft);
}
.voice-batch-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  margin-bottom: var(--sp-2);
  font-size: 12px;
}
.voice-batch-title {
  color: var(--text-primary);
  font-weight: 600;
}
.voice-batch-count {
  color: var(--text-secondary);
  font-family: var(--font-mono);
}
.voice-batch-track {
  height: 6px;
  border-radius: 999px;
  background: var(--border-subtle);
  overflow: hidden;
}
.voice-batch-fill {
  height: 100%;
  border-radius: inherit;
  background: linear-gradient(90deg, var(--brand-primary), var(--brand-mint));
  transition: width 320ms var(--ease-out);
}
.voice-batch-fill.is-active {
  background-image: linear-gradient(90deg, var(--brand-primary), var(--brand-mint), var(--brand-primary));
  background-size: 200% 100%;
  animation: voice-batch-flow 1.6s linear infinite;
}
.voice-batch-stats {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  margin-top: var(--sp-2);
  font-size: 11px;
  flex-wrap: wrap;
}
.batch-stat {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--text-secondary);
}
.batch-stat::before {
  content: '';
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
.batch-stat--queued {
  color: var(--state-warning);
}
.batch-stat--running {
  color: var(--brand-mint);
}
.batch-stat--done {
  color: var(--state-success);
}
.batch-stat--failed {
  color: var(--state-danger);
}
.voice-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  min-width: 0;
}
.voice-meta-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.voice-state {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 6px;
  border: 1px solid transparent;
  border-radius: 999px;
  font-size: 10px;
  line-height: 1.5;
  white-space: nowrap;
  cursor: default;
}
.voice-state--queued {
  color: var(--state-warning);
  border-color: var(--warning-line);
  background: var(--warning-soft);
}
.voice-state--running {
  color: var(--brand-mint);
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.voice-state--done {
  color: var(--state-success);
  border-color: var(--success-line);
  background: var(--success-soft);
}
.voice-state--failed {
  color: var(--state-danger);
  border-color: var(--danger-line);
  background: var(--danger-soft);
}
.voice-state--idle {
  color: var(--text-tertiary);
  border-color: var(--neutral-line);
  background: var(--neutral-soft);
}
.voice-state-spinner {
  width: 8px;
  height: 8px;
  border: 1.5px solid currentColor;
  border-right-color: transparent;
  border-radius: 50%;
  animation: voice-spin 0.8s linear infinite;
}
@keyframes voice-spin {
  to {
    transform: rotate(360deg);
  }
}
@keyframes voice-batch-flow {
  to {
    background-position: -200% 0;
  }
}
@media (prefers-reduced-motion: reduce) {
  .voice-batch-fill,
  .voice-batch-fill.is-active,
  .voice-state-spinner {
    animation: none;
    transition: none;
  }
}
.asset-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: var(--sp-5) var(--sp-3);
}
.asset-card {
  min-width: 0;
  background: transparent;
}
.card-cover {
  position: relative;
  aspect-ratio: 3 / 4;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  overflow: hidden;
}
.asset-card:hover .card-cover,
.asset-card:focus-within .card-cover {
  border-color: var(--border-strong);
}
.cover-img {
  width: 100%;
  height: 100%;
  display: block;
}
.cover-img :deep(img) {
  width: 100%;
  height: 100%;
  object-fit: cover;
  cursor: zoom-in;
  transition: transform 160ms var(--ease-out);
}
.asset-card:hover .cover-img :deep(img) {
  transform: scale(1.02);
}
@media (prefers-reduced-motion: reduce) {
  .cover-img :deep(img) {
    transition: none;
  }
  .asset-card:hover .cover-img :deep(img) {
    transform: none;
  }
}
.cover-busy {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  color: var(--text-primary);
  background: var(--overlay-scrim);
}
.card-body {
  padding: var(--sp-2) 2px 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.name-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
}
.asset-name {
  font-size: 13.5px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rename-link {
  flex: none;
  padding: 0;
  border: none;
  background: none;
  font-size: 11px;
  color: var(--text-tertiary);
  cursor: pointer;
}
.rename-link:hover {
  color: var(--brand-hover);
}
.asset-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.card-actions {
  display: flex;
  gap: var(--sp-2);
  margin-top: var(--sp-1);
  padding-top: var(--sp-1);
  border-top: 1px solid var(--border-subtle);
  flex-wrap: wrap;
}
.edit-actions {
  display: flex;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.empty-block {
  padding: var(--sp-10) var(--sp-4);
  text-align: center;
  color: var(--text-secondary);
  font-size: 13px;
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-lg);
}
.empty-block p {
  margin: 0 0 var(--sp-2);
}
.hidden-input {
  display: none;
}
.voice-hint {
  margin: 0 0 var(--sp-3);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.voice-source-tabs {
  display: flex;
  gap: 4px;
  padding: 4px;
  margin-bottom: var(--sp-3);
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
}
.voice-source-tab {
  flex: 1;
  padding: 7px 10px;
  border: none;
  border-radius: calc(var(--radius) - 2px);
  background: transparent;
  font-size: 12.5px;
  color: var(--text-secondary);
  cursor: pointer;
  transition: background 120ms var(--ease-out), color 120ms var(--ease-out);
}
.voice-source-tab:hover {
  color: var(--text-primary);
}
.voice-source-tab.active {
  background: var(--brand-soft);
  color: var(--brand-hover, var(--text-primary));
  font-weight: 600;
}
.voice-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  max-height: 56vh;
  overflow-y: auto;
  padding-right: 2px;
}
.voice-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.field-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.field-hint {
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-tertiary);
}
.ref-row {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.ref-file {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 12px;
  color: var(--text-secondary);
}
.voice-grid-2 {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 160px;
  gap: var(--sp-3);
}
.voice-preview-row {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
  padding-top: var(--sp-1);
}
.voice-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--sp-2);
  max-height: 52vh;
  overflow-y: auto;
}
.voice-option {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: 10px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  cursor: pointer;
  transition: border-color 120ms var(--ease-out), background 120ms var(--ease-out);
}
.voice-option:hover {
  border-color: var(--border-strong);
}
.voice-option.active {
  border-color: var(--brand);
  background: var(--brand-soft);
}
.voice-option-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.voice-option-name {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.voice-option-desc {
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-tertiary);
}
.voice-option-actions {
  flex: none;
}
.voice-modal-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
}
.voice-modal-foot-right {
  display: flex;
  gap: var(--sp-2);
}
@media (max-width: 480px) {
  .voice-grid {
    grid-template-columns: 1fr;
  }
  .voice-grid-2 {
    grid-template-columns: 1fr;
  }
}
</style>
