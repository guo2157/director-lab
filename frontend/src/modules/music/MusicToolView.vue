<script setup lang="ts">
/**
 * 音乐创作小工具（V1）
 *
 * 输入歌词 + 风格描述 → 生成一首歌 → 试听/下载。
 * 与作品流程完全解耦：不写资产库、不参与审核与版本化；
 * 历史记录保存在后端独立表，最多保留 N 条（超出需确认覆盖最旧记录）。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NDropdown,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NInputNumber,
  NProgress,
  NSelect,
  NSpin,
  useMessage,
} from 'naive-ui'
import type { DropdownOption } from 'naive-ui'
import {
  ArrowBackOutline,
  ChevronDownOutline,
  ChevronUpOutline,
  DownloadOutline,
  EllipsisHorizontalOutline,
  MusicalNotesOutline,
  PlayOutline,
  RefreshOutline,
  SparklesOutline,
} from '@vicons/ionicons5'
import { ApiError } from '@/api/client'
import {
  cancelRemoteMusicTask,
  createMusicTask,
  deleteMusicTask,
  expandMusicCaption,
  getMusicMeta,
  getMusicTask,
  insertMusicLyricsTags,
  listMusicTasks,
  musicAudioUrl,
  musicWaveformUrl,
  resumeMusicTask,
  retryMusicTask,
} from '@/api/music'
import type { MusicMeta, MusicTask } from '@/api/music'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const router = useRouter()
const message = useMessage()
const confirm = useConfirmDialog()

const SESSION_KEY = 'director-lab.music.session'
const sessionId = (() => {
  let value = localStorage.getItem(SESSION_KEY)
  if (!value) {
    value = `mss_${Math.random().toString(36).slice(2, 10)}${Date.now().toString(36)}`
    localStorage.setItem(SESSION_KEY, value)
  }
  return value
})()

const meta = ref<MusicMeta | null>(null)
const metaLoading = ref(true)
const history = ref<MusicTask[]>([])
const historyLoading = ref(false)
const activeTask = ref<MusicTask | null>(null)
const submitting = ref(false)
const expanding = ref(false)
const tagging = ref(false)
const structureExpanded = ref(false)

const playerRef = ref<HTMLElement | null>(null)
const audioRef = ref<HTMLAudioElement | null>(null)

const form = reactive({
  title: '',
  lyrics: '',
  style: 'pop',
  mood: 'healing',
  vocal_gender: 'female',
  language: 'mandarin',
  free_text: '',
})

let pollTimer: ReturnType<typeof setInterval> | null = null
let autoTagTimer: ReturnType<typeof setTimeout> | null = null

const styleOptions = computed(() => meta.value?.styles ?? [])
const moodOptions = computed(() => meta.value?.moods ?? [])
const vocalOptions = computed(() => meta.value?.vocal_genders ?? [])
const languageOptions = computed(() => meta.value?.languages ?? [])
const emotionOptions = computed(() =>
  moodOptions.value.map((item) => ({ label: item.label, value: item.value })),
)
const isInstrumental = computed(() => form.vocal_gender === 'instrumental')

interface StructureRow {
  key: string
  name: string
  seconds: number
  emotion: string
}

interface ParsedSection {
  name: string
  text: string
}

const structure = ref<StructureRow[]>([])

const SECTION_TAG_RE = /^\s*\[([^\]]+)\]\s*$/

function parseSections(lyrics: string): ParsedSection[] {
  const raw: { name: string; lines: string[] }[] = []
  for (const line of lyrics.split('\n')) {
    const match = line.trim().match(SECTION_TAG_RE)
    if (match) {
      raw.push({ name: match[1].trim().slice(0, 24), lines: [] })
    } else if (raw.length) {
      raw[raw.length - 1].lines.push(line)
    }
  }
  const totals = new Map<string, number>()
  for (const section of raw) totals.set(section.name, (totals.get(section.name) || 0) + 1)
  const seen = new Map<string, number>()
  return raw.map((section) => {
    const index = (seen.get(section.name) || 0) + 1
    seen.set(section.name, index)
    const name = (totals.get(section.name) || 0) > 1 ? `${section.name} ${index}` : section.name
    return { name, text: section.lines.join('\n') }
  })
}

/** 按歌词字数估算演唱时长：中文约 3.2 字/秒，英文约 2.6 词/秒，另加段落起唱/收尾停顿。 */
function estimateSeconds(text: string): number {
  const cjkCount = (text.match(/[\u3400-\u9fff]/g) || []).length
  const englishWords = (text.replace(/[\u3400-\u9fff]/g, ' ').match(/[A-Za-z]+/g) || []).length
  return Math.max(2, Math.round(cjkCount / 3.2 + englishWords * 0.38 + 2))
}

/** 根据歌词段落自动分析每段时长；用户仍可手动微调。 */
function rebuildStructure(): void {
  structure.value = parseSections(form.lyrics).map((section, index) => ({
    key: `${section.name}@${index}`,
    name: section.name,
    seconds: estimateSeconds(section.text),
    emotion: form.mood,
  }))
}

function hasSectionTags(lyrics: string): boolean {
  return lyrics.split('\n').some((line) => SECTION_TAG_RE.test(line))
}

/** LLM 不可用时按空行切段，本地补上结构标签。 */
function localTagLyrics(lyrics: string): string {
  const blocks = lyrics.split(/\n\s*\n/).map((block) => block.trim()).filter(Boolean)
  if (blocks.length < 2 || blocks.some((block) => SECTION_TAG_RE.test(block))) return lyrics
  const normalized = blocks.map((block) => block.replace(/\s+/g, ''))
  const counts = new Map<string, number>()
  for (const key of normalized) counts.set(key, (counts.get(key) || 0) + 1)
  const isShortBlock = (block: string) =>
    block.startsWith('（') || block.startsWith('(') || block.replace(/\s+/g, '').length <= 10
  let verseIndex = 0
  return blocks
    .map((block, index) => {
      let name: string
      if (index === 0 && isShortBlock(block)) name = 'Intro'
      else if ((counts.get(normalized[index]) || 0) > 1) name = 'Chorus'
      else if (index === blocks.length - 1 && isShortBlock(block)) name = 'Outro'
      else {
        verseIndex += 1
        name = `Verse ${verseIndex}`
      }
      return `[${name}]\n${block}`
    })
    .join('\n\n')
}

function needsAutoTag(): boolean {
  const lyrics = form.lyrics.trim()
  return lyrics.length >= 12 && !hasSectionTags(lyrics)
}

/** 歌词粘贴或输入完成后自动补结构标签，无需用户点击。 */
async function autoTagLyrics(): Promise<void> {
  if (tagging.value || !needsAutoTag()) return
  tagging.value = true
  const source = form.lyrics
  try {
    const data = await insertMusicLyricsTags(source)
    if (form.lyrics !== source) return
    form.lyrics = hasSectionTags(data.lyrics) ? data.lyrics : localTagLyrics(source)
  } catch {
    if (form.lyrics !== source) return
    form.lyrics = localTagLyrics(source)
  } finally {
    tagging.value = false
    rebuildStructure()
  }
}

function onLyricsUpdate(value: string): void {
  const added = value.length - form.lyrics.length
  form.lyrics = value
  rebuildStructure()
  if (autoTagTimer) {
    clearTimeout(autoTagTimer)
    autoTagTimer = null
  }
  // 一次输入量较大通常是粘贴：稍等后自动识别段落，避免逐字编辑时反复请求
  if (added > 30 && needsAutoTag()) {
    autoTagTimer = setTimeout(() => {
      autoTagTimer = null
      void autoTagLyrics()
    }, 800)
  }
}

function onLyricsBlur(): void {
  rebuildStructure()
  void autoTagLyrics()
}

const structureTotal = computed(() =>
  structure.value.reduce((sum, row) => sum + (Number(row.seconds) || 0), 0),
)

const plannedDurationSeconds = computed(() => {
  const total = structure.value.length
    ? structureTotal.value
    : estimateSeconds(form.lyrics.replace(/^\s*\[[^\]]+\]\s*$/gm, ''))
  return Math.max(10, Math.round(total))
})

const lyricCharCount = computed(() => form.lyrics.replace(/\s/g, '').length)

const hasLyrics = computed(() => form.lyrics.trim().length > 0)

const canGenerate = computed(() => Boolean(meta.value?.enabled) && hasLyrics.value)

const generateSummary = computed(() => {
  if (!hasLyrics.value) return '填写歌词后即可生成'
  const parts = [`${lyricCharCount.value} 字`]
  if (structure.value.length) parts.push(`${structure.value.length} 段`)
  parts.push(`约 ${formatDuration(plannedDurationSeconds.value)}`)
  return parts.join(' · ')
})

function formatDuration(total: number): string {
  const seconds = Math.max(0, Math.round(Number(total) || 0))
  const minutes = Math.floor(seconds / 60)
  return `${minutes}:${String(seconds % 60).padStart(2, '0')}`
}

function errMsg(e: unknown): string {
  if (e instanceof ApiError) return e.message
  return e instanceof Error ? e.message : '操作失败'
}

function progressPercent(task: MusicTask): number {
  return Math.round(Math.max(0, Math.min(1, task.progress)) * 100)
}

function isTaskRunning(task: MusicTask): boolean {
  return task.status === 'running' || task.status === 'queued'
}

function canRetry(task: MusicTask): boolean {
  return task.is_retryable && !isTaskRunning(task)
}

function statusTagClass(status: MusicTask['status']): string {
  if (status === 'running') return 'is-running'
  if (status === 'succeeded') return 'is-succeeded'
  if (status === 'failed') return 'is-failed'
  return 'is-pending'
}

function isHookSection(name: string): boolean {
  return /chorus|副歌|hook/i.test(name)
}

function taskTitle(task: MusicTask): string {
  const title = (task.title || '').trim()
  if (title) return title
  const firstLine = (task.lyrics || '')
    .split('\n')
    .map((line) => line.trim())
    .find((line) => line && !SECTION_TAG_RE.test(line))
  if (!firstLine) return '未命名歌曲'
  return firstLine.length > 28 ? `${firstLine.slice(0, 28)}…` : firstLine
}

function formatTime(value: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '—'
  const pad = (n: number) => String(n).padStart(2, '0')
  const year = date.getFullYear() === new Date().getFullYear() ? '' : `${date.getFullYear()}-`
  return `${year}${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function historyMenu(task: MusicTask): DropdownOption[] {
  const items: DropdownOption[] = [{ label: '回显参数', key: 'restore' }]
  if (task.has_audio) items.push({ label: '下载音频', key: 'download' })
  if (canRetry(task)) items.push({ label: '重新生成', key: 'retry' })
  if (task.can_resume_remote) items.push({ label: '继续等待', key: 'resume' })
  if (task.can_cancel_remote) items.push({ label: '取消远端', key: 'cancel' })
  items.push({ label: '删除记录', key: 'remove' })
  return items
}

function onHistoryAction(task: MusicTask, key: string | number): void {
  if (key === 'restore') restoreTask(task)
  else if (key === 'download') window.open(musicAudioUrl(task.id, true), '_blank', 'noopener')
  else if (key === 'retry') retry(task)
  else if (key === 'resume') resumeRemote(task)
  else if (key === 'cancel') cancelRemote(task)
  else if (key === 'remove') remove(task)
}

function loadMeta(): void {
  metaLoading.value = true
  void getMusicMeta()
    .then((data) => {
      meta.value = data
      rebuildStructure()
    })
    .catch((e) => message.error(errMsg(e)))
    .finally(() => {
      metaLoading.value = false
    })
}

function upsertHistory(task: MusicTask): void {
  const idx = history.value.findIndex((t) => t.id === task.id)
  if (idx >= 0) history.value.splice(idx, 1, task)
  else history.value.unshift(task)
}

async function loadHistory(): Promise<void> {
  historyLoading.value = true
  try {
    const data = await listMusicTasks({ limit: meta.value?.history_limit })
    history.value = data.items
    const pending = data.items.find((t) => t.status === 'running' || t.status === 'queued')
    if (pending) {
      activeTask.value = pending
      startPolling(pending.id)
    }
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    historyLoading.value = false
  }
}

function stopPolling(): void {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function startPolling(taskId: string): void {
  stopPolling()
  pollTimer = setInterval(() => {
    void getMusicTask(taskId)
      .then((task) => {
        upsertHistory(task)
        const wasRunning = activeTask.value?.status === 'running' || activeTask.value?.status === 'queued'
        activeTask.value = task
        if (task.status === 'succeeded' || task.status === 'failed') {
          stopPolling()
          if (wasRunning && task.status === 'succeeded') message.success('歌曲生成完成')
          if (wasRunning && task.status === 'failed') message.error(task.error_message || '歌曲生成失败')
          void loadHistory()
        }
      })
      .catch(() => {
        // 轮询失败不打断：下一轮继续，避免网络抖动导致 UI 卡死
      })
  }, 2000)
}

async function doSubmit(overwriteOldest = false): Promise<void> {
  submitting.value = true
  try {
    const task = await createMusicTask({
      title: form.title.trim(),
      lyrics: form.lyrics.trim(),
      style: form.style,
      mood: form.mood,
      vocal_gender: form.vocal_gender,
      language: isInstrumental.value ? undefined : form.language,
      structure: structure.value.map((row) => ({
        name: row.name,
        seconds: Number(row.seconds) || 0,
        emotion: row.emotion,
      })),
      free_text: form.free_text.trim(),
      duration_seconds: plannedDurationSeconds.value,
      session_id: sessionId,
      overwrite_oldest: overwriteOldest,
    })
    upsertHistory(task)
    activeTask.value = task
    startPolling(task.id)
    message.success('已加入生成队列')
  } finally {
    submitting.value = false
  }
}

async function submit(): Promise<void> {
  if (!form.lyrics.trim()) {
    message.warning('请先填写歌词')
    return
  }
  // 若尚未识别出标签，提交前先用本地规则补上，保证结构与歌词一致
  if (needsAutoTag()) {
    const tagged = localTagLyrics(form.lyrics)
    if (tagged !== form.lyrics) {
      form.lyrics = tagged
      rebuildStructure()
    }
  }
  try {
    await doSubmit()
  } catch (e) {
    if (e instanceof ApiError && e.code === 'history_limit_reached') {
      const detail = (e.detail && typeof e.detail === 'object' ? e.detail : {}) as Record<string, unknown>
      const oldest = typeof detail.oldest_lyrics === 'string' ? detail.oldest_lyrics : '最旧记录'
      confirm({
        title: '历史记录已满',
        message: `最多保留 ${meta.value?.history_limit ?? 20} 条记录。是否覆盖最旧记录「${oldest}」并继续生成？`,
        confirmText: '覆盖并生成',
        danger: true,
        onConfirm: () => doSubmit(true),
      })
      return
    }
    message.error(errMsg(e))
  }
}

async function expandFreeText(): Promise<void> {
  if (!form.free_text.trim()) {
    message.warning('请先填写风格/编曲描述')
    return
  }
  expanding.value = true
  try {
    const data = await expandMusicCaption({
      free_text: form.free_text.trim(),
      style: form.style,
      mood: form.mood,
    })
    form.free_text = data.caption
    message.success('已扩写风格描述')
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    expanding.value = false
  }
}

function playTask(task: MusicTask): void {
  activeTask.value = task
  if (!task.has_audio) return
  void nextTick(() => {
    if (window.matchMedia('(max-width: 1100px)').matches) {
      playerRef.value?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    }
    const audio = audioRef.value
    if (!audio) return
    audio.load()
    void audio.play().catch(() => {
      // 浏览器未授权自动播放时忽略，用户仍可手动点击播放
    })
  })
}

/** 把历史记录里的创作参数填回表单，便于在此基础上修改后重新生成。 */
function restoreTask(task: MusicTask): void {
  form.title = task.title || ''
  form.lyrics = task.lyrics || ''
  form.style = task.style || form.style
  form.mood = task.mood || form.mood
  form.vocal_gender = task.vocal_gender || form.vocal_gender
  form.free_text = task.free_text || ''
  // 历史表未单独存演唱语言，从 Caption 的 Vocal Details 段落还原
  const caption = (task.caption || '').toLowerCase()
  if (caption.includes('cantonese lyrics')) form.language = 'cantonese'
  else if (caption.includes('english lyrics')) form.language = 'english'
  else if (caption.includes('mandarin lyrics')) form.language = 'mandarin'
  rebuildStructure()
  if (needsAutoTag()) void autoTagLyrics()
  window.scrollTo({ top: 0, behavior: 'smooth' })
  message.success('已回显创作参数，可修改后重新生成')
}

function retry(task: MusicTask): void {
  void retryMusicTask(task.id)
    .then((next) => {
      upsertHistory(next)
      activeTask.value = next
      startPolling(next.id)
      message.success('已重新加入队列')
    })
    .catch((e) => message.error(errMsg(e)))
}

function resumeRemote(task: MusicTask): void {
  void resumeMusicTask(task.id)
    .then((next) => {
      upsertHistory(next)
      activeTask.value = next
      startPolling(next.id)
      message.success('已继续等待远端任务')
    })
    .catch((e) => message.error(errMsg(e)))
}

function cancelRemote(task: MusicTask): void {
  confirm({
    title: '取消远端任务',
    message: '将中断 ComfyUI 上仍在执行的生成，已完成的进度会丢弃。',
    confirmText: '取消任务',
    danger: true,
    onConfirm: async () => {
      try {
        const next = await cancelRemoteMusicTask(task.id)
        upsertHistory(next)
        if (activeTask.value?.id === task.id) activeTask.value = null
        stopPolling()
        message.success('已取消远端任务')
      } catch (e) {
        message.error(errMsg(e))
      }
    },
  })
}

function remove(task: MusicTask): void {
  confirm({
    title: '删除音乐记录',
    message: '删除后音频文件与历史记录都不可恢复。',
    impact: [taskTitle(task)],
    confirmText: '删除记录',
    danger: true,
    onConfirm: async () => {
      try {
        await deleteMusicTask(task.id)
        history.value = history.value.filter((t) => t.id !== task.id)
        if (activeTask.value?.id === task.id) activeTask.value = null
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
})

onBeforeUnmount(() => {
  stopPolling()
  if (autoTagTimer) clearTimeout(autoTagTimer)
})
</script>

<template>
  <section class="page music-page">
    <header class="music-head">
      <div class="head-title">
        <NButton class="back-button" quaternary circle aria-label="返回" @click="router.back()">
          <template #icon><NIcon :component="ArrowBackOutline" :size="18" /></template>
        </NButton>
        <h1 class="page-title">音乐创作</h1>
      </div>
      <span v-if="meta" class="status-tag" :class="meta.enabled ? 'is-succeeded' : 'is-pending'">
        {{ meta.enabled ? '已启用' : '未启用' }}
      </span>
    </header>

    <NSpin :show="metaLoading">
      <NAlert v-if="meta && !meta.enabled" type="warning" class="music-alert" title="音乐工具已关闭">
        音乐工具当前处于关闭状态（后端 `music_tool_enabled`）。请联系管理员开启后再使用。
      </NAlert>

      <div class="music-layout">
        <section class="panel-card compose-card" aria-label="创作参数">
          <header class="card-head">
            <h2 class="card-title">创作参数</h2>
            <span v-if="hasLyrics" class="card-meta">预计 {{ formatDuration(plannedDurationSeconds) }}</span>
          </header>

          <NForm
            class="compose-form"
            label-placement="top"
            label-width="auto"
            :show-feedback="false"
            :disabled="!meta?.enabled"
          >
            <section class="form-section" aria-labelledby="music-section-basic">
              <div class="section-heading">
                <h3 id="music-section-basic">歌曲设定</h3>
              </div>
              <NFormItem label="歌曲名称">
                <NInput
                  v-model:value="form.title"
                  maxlength="80"
                  placeholder="给这首歌起个名字（可留空）"
                />
              </NFormItem>

              <div class="sound-grid">
                <NFormItem label="风格">
                  <NSelect v-model:value="form.style" :options="styleOptions" placeholder="选择风格" />
                </NFormItem>
                <NFormItem label="情绪">
                  <NSelect v-model:value="form.mood" :options="moodOptions" placeholder="选择情绪" />
                </NFormItem>
                <NFormItem label="人声">
                  <NSelect
                    v-model:value="form.vocal_gender"
                    :options="vocalOptions"
                    placeholder="选择人声"
                  />
                </NFormItem>
                <NFormItem label="演唱语言">
                  <NSelect
                    v-model:value="form.language"
                    :options="languageOptions"
                    :disabled="isInstrumental"
                    placeholder="选择演唱语言"
                  />
                </NFormItem>
              </div>
            </section>

            <section class="form-section" aria-labelledby="music-section-caption">
              <div class="section-heading">
                <h3 id="music-section-caption">编曲描述</h3>
                <span class="section-meta">可留空</span>
              </div>
              <div class="caption-field">
                <NInput
                  v-model:value="form.free_text"
                  type="textarea"
                  :autosize="{ minRows: 2, maxRows: 4 }"
                  aria-label="风格与编曲描述"
                  placeholder="例如：副歌加入弦乐与和声，整体温暖有力量"
                />
                <div class="caption-bar">
                  <span class="caption-hint">一句话描述氛围，AI 可扩写为完整编曲说明</span>
                  <NButton
                    size="tiny"
                    secondary
                    :loading="expanding"
                    :disabled="!form.free_text.trim()"
                    @click="expandFreeText"
                  >
                    <template #icon><NIcon :component="SparklesOutline" :size="13" /></template>
                    AI 扩写
                  </NButton>
                </div>
              </div>
            </section>

            <section class="form-section" aria-labelledby="music-section-lyrics">
              <div class="section-heading">
                <h3 id="music-section-lyrics">歌词与结构</h3>
                <span class="section-meta">
                  <template v-if="tagging">正在识别段落…</template>
                  <template v-else-if="lyricCharCount">
                    {{ lyricCharCount }} 字 · {{ structure.length }} 段
                  </template>
                </span>
              </div>
              <NInput
                :value="form.lyrics"
                type="textarea"
                :autosize="{ minRows: 10, maxRows: 20 }"
                aria-label="歌词"
                placeholder="粘贴歌词，自动识别段落并添加 [Verse] / [Chorus] 等标签"
                @update:value="onLyricsUpdate"
                @blur="onLyricsBlur"
              />

              <div v-if="structure.length" class="arrangement">
                <div class="arrangement-head">
                  <div class="arrangement-title">
                    <span class="arrangement-label">段落编排</span>
                    <span class="arrangement-total">
                      {{ structure.length }} 段 · {{ formatDuration(structureTotal) }}
                    </span>
                  </div>
                  <div class="arrangement-actions">
                    <NButton size="tiny" quaternary @click="rebuildStructure">重新分析</NButton>
                    <NButton size="tiny" quaternary @click="structureExpanded = !structureExpanded">
                      <template #icon>
                        <NIcon
                          :component="structureExpanded ? ChevronUpOutline : ChevronDownOutline"
                          :size="13"
                        />
                      </template>
                      {{ structureExpanded ? '收起' : '调整' }}
                    </NButton>
                  </div>
                </div>

                <div class="arrangement-track" role="list" aria-label="各段落时长分布">
                  <div
                    v-for="row in structure"
                    :key="row.key"
                    role="listitem"
                    class="arrangement-seg"
                    :class="{ 'is-hook': isHookSection(row.name) }"
                    :style="{ flexGrow: Math.max(row.seconds, 1) }"
                    :title="`${row.name} · ${row.seconds} 秒`"
                  >
                    <span class="seg-name">{{ row.name }}</span>
                    <span class="seg-seconds">{{ row.seconds }}s</span>
                  </div>
                </div>

                <div v-if="structureExpanded" class="structure-list">
                  <div v-for="row in structure" :key="row.key" class="structure-row">
                    <span class="structure-name">{{ row.name }}</span>
                    <NInputNumber
                      v-model:value="row.seconds"
                      size="small"
                      :min="1"
                      :max="600"
                      :precision="0"
                      :show-button="false"
                      class="structure-seconds"
                    >
                      <template #suffix>秒</template>
                    </NInputNumber>
                    <NSelect
                      v-model:value="row.emotion"
                      size="small"
                      :options="emotionOptions"
                      class="structure-emotion"
                      placeholder="段落情绪"
                    />
                  </div>
                </div>
              </div>
            </section>
          </NForm>

          <p v-if="meta" class="compose-note">{{ meta.sensitive_notice }}</p>
        </section>

        <aside class="deck-column">
          <section ref="playerRef" class="panel-card player-card" aria-label="生成与试听">
            <header class="card-head">
              <div class="card-head-main">
                <h2 class="card-title">{{ activeTask ? taskTitle(activeTask) : '生成与试听' }}</h2>
                <span
                  v-if="activeTask"
                  class="status-tag"
                  :class="statusTagClass(activeTask.status)"
                >
                  {{ activeTask.status_label }}
                </span>
              </div>
              <span v-if="activeTask?.duration_seconds" class="card-meta">
                {{ formatDuration(activeTask.duration_seconds) }}
              </span>
            </header>

            <div v-if="!activeTask" class="player-idle">
              <span class="player-idle-icon" aria-hidden="true">
                <NIcon :component="MusicalNotesOutline" :size="24" />
              </span>
              <p class="player-idle-title">生成完成的歌曲会在这里播放</p>
              <p class="player-idle-hint">填好歌词并点击「开始生成」，波形与试听会出现在这里。</p>
            </div>

            <div v-else class="player-body">
              <div class="player-meta">
                <span class="player-meta-item">seed <strong>{{ activeTask.seed }}</strong></span>
                <span v-if="activeTask.duration_seconds" class="player-meta-item">
                  {{ formatDuration(activeTask.duration_seconds) }}
                </span>
                <span class="player-meta-item">{{ formatTime(activeTask.created_at) }}</span>
              </div>

              <div v-if="isTaskRunning(activeTask)" class="player-progress">
                <div class="progress-line">
                  <span>{{ activeTask.status === 'queued' ? '排队中' : '生成中' }}</span>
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
                type="error"
                :title="activeTask.error_code || '生成失败'"
              >
                {{ activeTask.error_message || '未知错误' }}
              </NAlert>

              <div v-if="activeTask.has_audio" class="player-media">
                <img
                  v-if="activeTask.waveform_url"
                  class="waveform"
                  :src="musicWaveformUrl(activeTask.id)"
                  alt="音频波形"
                />
                <audio
                  ref="audioRef"
                  class="audio-player"
                  controls
                  preload="none"
                  :src="musicAudioUrl(activeTask.id)"
                />
              </div>

              <div
                v-if="
                  activeTask.has_audio ||
                  canRetry(activeTask) ||
                  activeTask.can_resume_remote ||
                  activeTask.can_cancel_remote
                "
                class="player-actions"
              >
                <NButton
                  v-if="activeTask.has_audio"
                  tag="a"
                  size="small"
                  secondary
                  :href="musicAudioUrl(activeTask.id, true)"
                  target="_blank"
                >
                  <template #icon><NIcon :component="DownloadOutline" :size="14" /></template>
                  下载音频
                </NButton>
                <NButton
                  v-if="activeTask.has_audio || canRetry(activeTask)"
                  size="small"
                  secondary
                  @click="retry(activeTask)"
                >
                  <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                  重新生成
                </NButton>
                <NButton
                  v-if="activeTask.can_resume_remote"
                  size="small"
                  secondary
                  @click="resumeRemote(activeTask)"
                >
                  继续等待
                </NButton>
                <NButton
                  v-if="activeTask.can_cancel_remote"
                  size="small"
                  secondary
                  @click="cancelRemote(activeTask)"
                >
                  取消远端
                </NButton>
              </div>
            </div>

            <div class="generate-bar">
              <div class="generate-readout">
                <span class="generate-readout-label">本次生成</span>
                <p class="generate-summary" :class="{ 'is-empty': !hasLyrics }">{{ generateSummary }}</p>
              </div>
              <NButton
                type="primary"
                :class="{ 'btn-brand': canGenerate }"
                :loading="submitting"
                :disabled="!canGenerate"
                @click="submit"
              >
                开始生成
              </NButton>
            </div>
          </section>

          <section class="panel-card history-card" aria-label="历史记录">
            <header class="card-head">
              <h2 class="card-title">历史记录</h2>
              <span v-if="meta" class="card-meta">
                {{ history.length }}/{{ meta.history_limit }}
              </span>
            </header>

            <NSpin :show="historyLoading">
              <div v-if="!history.length" class="history-empty">
                <span class="history-empty-icon" aria-hidden="true">
                  <NIcon :component="MusicalNotesOutline" :size="20" />
                </span>
                <p class="history-empty-title">还没有生成记录</p>
                <p class="history-empty-hint">填好歌词后点击「开始生成」，成品会出现在这里。</p>
              </div>

              <ul v-else class="history-list">
                <li
                  v-for="task in history"
                  :key="task.id"
                  class="history-item"
                  :class="{ 'is-active': activeTask?.id === task.id }"
                  :aria-current="activeTask?.id === task.id ? 'true' : undefined"
                >
                  <div class="history-main">
                    <div class="history-title-row">
                      <span class="status-tag" :class="statusTagClass(task.status)">
                        {{ task.status_label }}
                      </span>
                      <span class="history-title">{{ taskTitle(task) }}</span>
                    </div>
                    <div class="history-meta">
                      {{ formatTime(task.created_at) }}
                      <template v-if="task.duration_seconds">
                        · {{ formatDuration(task.duration_seconds) }}
                      </template>
                      <template v-if="isTaskRunning(task)">
                        · {{ progressPercent(task) }}%
                      </template>
                    </div>
                    <NProgress
                      v-if="isTaskRunning(task)"
                      type="line"
                      :percentage="progressPercent(task)"
                      :show-indicator="false"
                      :height="3"
                      class="history-progress"
                    />
                  </div>

                  <div class="history-actions">
                    <NButton
                      v-if="task.has_audio"
                      size="small"
                      quaternary
                      circle
                      aria-label="试听"
                      @click="playTask(task)"
                    >
                      <template #icon><NIcon :component="PlayOutline" :size="15" /></template>
                    </NButton>
                    <NDropdown
                      trigger="click"
                      :options="historyMenu(task)"
                      @select="(key) => onHistoryAction(task, key)"
                    >
                      <NButton size="small" quaternary circle aria-label="更多操作">
                        <template #icon>
                          <NIcon :component="EllipsisHorizontalOutline" :size="15" />
                        </template>
                      </NButton>
                    </NDropdown>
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
.music-page {
  min-height: calc(100vh - var(--app-header-height, 64px));
}

.music-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  margin-bottom: var(--sp-6);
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

.music-alert {
  margin-bottom: var(--sp-4);
}

.music-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.12fr) minmax(0, 0.88fr);
  align-items: start;
  gap: var(--sp-4);
}

.compose-card {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  min-width: 0;
  margin-bottom: var(--sp-4);
}

.card-head-main {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}

.card-title {
  margin: 0;
  overflow: hidden;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.008em;
  line-height: 1.4;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.card-meta {
  flex: none;
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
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

.sound-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--sp-3);
  margin-top: var(--sp-3);
}

.caption-field {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  width: 100%;
}

.caption-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}

.caption-hint {
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-tertiary);
}

.arrangement {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  margin-top: var(--sp-4);
  padding: var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.arrangement-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}

.arrangement-title {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  min-width: 0;
}

.arrangement-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  white-space: nowrap;
}

.arrangement-total {
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
  white-space: nowrap;
}

.arrangement-actions {
  display: flex;
  align-items: center;
  flex: none;
  gap: var(--sp-1);
}

.arrangement-track {
  display: flex;
  gap: 3px;
  overflow-x: auto;
  padding-bottom: 2px;
}

.arrangement-seg {
  display: flex;
  flex: 1 1 0;
  flex-direction: column;
  gap: 2px;
  min-width: 58px;
  padding: 8px 10px;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-top: 2px solid var(--border-strong);
  border-radius: var(--radius);
  background: var(--bg-elevated);
}

.arrangement-seg.is-hook {
  border-color: var(--brand-line);
  border-top-color: var(--brand-primary);
  background: var(--brand-soft);
}

.seg-name {
  overflow: hidden;
  font-size: 11px;
  font-weight: 500;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.seg-seconds {
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.arrangement-seg.is-hook .seg-seconds {
  color: var(--brand-hover);
}

.structure-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}

.structure-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 88px 120px;
  align-items: center;
  gap: var(--sp-2);
}

.structure-name {
  overflow: hidden;
  font-size: 12px;
  color: var(--text-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.structure-seconds,
.structure-emotion {
  min-width: 0;
}

.compose-note {
  margin: var(--sp-4) 0 0;
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-tertiary);
}

.deck-column {
  display: flex;
  flex-direction: column;
  align-self: stretch;
  gap: var(--sp-4);
  min-width: 0;
}

.player-card {
  position: sticky;
  top: calc(var(--app-header-height, 64px) + var(--sp-4));
  z-index: 1;
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
  min-width: 0;
}

.player-idle {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--sp-1);
  min-height: 188px;
  padding: var(--sp-5) var(--sp-4);
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  text-align: center;
}

.player-idle-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  margin-bottom: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: 50%;
  background: var(--bg-elevated);
  color: var(--text-tertiary);
}

.player-idle-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.008em;
  color: var(--text-primary);
}

.player-idle-hint {
  max-width: 42ch;
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}

.player-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  min-width: 0;
}

.player-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-1) var(--sp-3);
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.player-meta-item strong {
  font-weight: 500;
  color: var(--text-secondary);
}

.player-progress {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}

.progress-line {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-secondary);
}

.progress-value {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
}

.player-media {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}

.waveform {
  display: block;
  width: 100%;
  height: 72px;
  object-fit: cover;
  border-radius: var(--radius);
  background: var(--bg-elevated);
}

.audio-player {
  display: block;
  width: 100%;
}

.player-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
}

.generate-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-top: auto;
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}

.generate-readout {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.generate-readout-label {
  font-size: 10px;
  letter-spacing: 0.04em;
  color: var(--text-tertiary);
}

.generate-summary {
  margin: 0;
  font-family: var(--font-mono);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  line-height: 1.5;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}

.generate-summary.is-empty {
  font-family: var(--font-ui);
  color: var(--text-tertiary);
}

.generate-bar :deep(.n-button) {
  flex: none;
  min-width: 108px;
}

.history-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
  min-width: 0;
}

.history-card .card-head {
  margin-bottom: 0;
}

.history-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-6) var(--sp-3);
  text-align: center;
  color: var(--text-tertiary);
}

.history-empty-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border: 1px solid var(--border-subtle);
  border-radius: 50%;
  background: var(--bg-sunken);
  color: var(--text-tertiary);
}

.history-empty-title {
  margin: 0;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-secondary);
}

.history-empty-hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-tertiary);
}

.history-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  max-height: 560px;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  list-style: none;
}

.history-item {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-2) var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  transition: border-color var(--transition-fast), background var(--transition-fast);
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
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: var(--sp-1);
  min-width: 0;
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

.history-title {
  overflow: hidden;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-meta {
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}

.history-progress {
  margin-top: var(--sp-1);
}

.history-actions {
  display: flex;
  align-items: center;
  flex: none;
  gap: var(--sp-1);
}

@media (max-width: 1100px) {
  .sound-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 768px) {
  .music-layout {
    grid-template-columns: minmax(0, 1fr);
  }

  .player-card {
    position: static;
  }

  .compose-card,
  .player-card,
  .history-card {
    padding: var(--sp-4);
  }

  .history-list {
    max-height: none;
  }
}

@media (max-width: 480px) {
  .music-head {
    margin-bottom: var(--sp-5);
  }

  .head-title .page-title {
    font-size: 24px;
  }

  .sound-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .caption-bar {
    flex-direction: column;
    align-items: flex-start;
  }

  .structure-row {
    grid-template-columns: minmax(0, 1fr) 88px;
  }

  .structure-emotion {
    grid-column: 1 / -1;
  }

  .generate-bar {
    flex-direction: column;
    align-items: stretch;
  }

  .generate-bar :deep(.n-button) {
    width: 100%;
  }
}

@media (prefers-reduced-motion: reduce) {
  .history-item {
    transition: none;
  }
}
</style>
