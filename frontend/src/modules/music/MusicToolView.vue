<script setup lang="ts">
/**
 * 音乐创作小工具（V1）
 *
 * 输入歌词 + 风格描述 → 生成一首歌 → 试听/下载。
 * 与作品流程完全解耦：不写资产库、不参与审核与版本化；
 * 历史记录保存在后端独立表，最多保留 N 条（超出需确认覆盖最旧记录）。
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
  NInputNumber,
  NProgress,
  NSelect,
  NSpin,
  NTag,
  useMessage,
} from 'naive-ui'
import { ArrowBackOutline, DownloadOutline, MusicalNotesOutline, RefreshOutline } from '@vicons/ionicons5'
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

function errMsg(e: unknown): string {
  if (e instanceof ApiError) return e.message
  return e instanceof Error ? e.message : '操作失败'
}

function progressPercent(task: MusicTask): number {
  return Math.round(Math.max(0, Math.min(1, task.progress)) * 100)
}

function tagType(status: MusicTask['status']): 'default' | 'info' | 'success' | 'error' {
  if (status === 'running') return 'info'
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'error'
  return 'default'
}

function formatTime(value: string | null): string {
  if (!value) return '—'
  return new Date(value).toLocaleString('zh-CN')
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
    impact: [task.lyrics.split('\n')[0]?.slice(0, 40) || task.id],
    confirmText: '删除',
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
  <section class="music-page">
    <header class="music-head">
      <div class="head-main">
        <NButton quaternary circle size="small" aria-label="返回" @click="router.back()">
          <template #icon><NIcon :component="ArrowBackOutline" :size="18" /></template>
        </NButton>
        <h1 class="page-title">
          <NIcon :component="MusicalNotesOutline" :size="20" aria-hidden="true" />
          音乐创作
        </h1>
        <NTag v-if="meta" size="small" :type="meta.enabled ? 'success' : 'warning'" round>
          {{ meta.enabled ? '已启用' : '未启用' }}
        </NTag>
      </div>
      <p class="head-desc">输入歌词与风格描述，生成一首歌并试听/下载。独立小工具，不进入作品资产与审核流程。</p>
    </header>

    <NSpin :show="metaLoading">
      <NAlert v-if="meta && !meta.enabled" type="warning" class="mb-16" title="音乐工具已关闭">
        音乐工具当前处于关闭状态（后端 `music_tool_enabled`）。请联系管理员开启后再使用。
      </NAlert>

      <div class="music-layout">
        <NCard class="panel" title="创作参数" :bordered="true" size="small">
          <NForm label-placement="top" label-width="auto" :disabled="!meta?.enabled">
            <div class="form-row">
              <NFormItem label="风格">
                <NSelect v-model:value="form.style" :options="styleOptions" placeholder="选择风格" />
              </NFormItem>
              <NFormItem label="情绪">
                <NSelect
                  v-model:value="form.mood"
                  :options="moodOptions"
                  placeholder="选择情绪"
                />
              </NFormItem>
            </div>
            <div class="form-row">
              <NFormItem label="人声">
                <NSelect v-model:value="form.vocal_gender" :options="vocalOptions" placeholder="选择人声" />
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

            <NFormItem label="风格/编曲描述（自由文本）">
              <div class="input-with-action">
                <NInput
                  v-model:value="form.free_text"
                  type="textarea"
                  :autosize="{ minRows: 2, maxRows: 4 }"
                  placeholder="例如：副歌加入弦乐与和声，整体温暖有力量"
                />
                <NButton
                  class="input-action"
                  size="tiny"
                  secondary
                  :loading="expanding"
                  @click="expandFreeText"
                >
                  AI 扩写
                </NButton>
              </div>
            </NFormItem>

            <NFormItem label="歌曲名称">
              <NInput
                v-model:value="form.title"
                maxlength="80"
                placeholder="给这首歌起个名字（可留空）"
              />
            </NFormItem>

            <NFormItem label="歌词" class="lyrics-item">
              <NInput
                :value="form.lyrics"
                type="textarea"
                :autosize="{ minRows: 8, maxRows: 16 }"
                placeholder="粘贴歌词，自动识别段落并添加 [Verse] / [Chorus] 等结构标签"
                @update:value="onLyricsUpdate"
                @blur="onLyricsBlur"
              />
            </NFormItem>

            <div class="structure-card">
              <div class="structure-head">
                <div class="structure-heading">
                  <span class="structure-title">歌曲结构</span>
                  <span v-if="tagging" class="structure-tip">正在识别段落…</span>
                </div>
                <div class="structure-actions">
                  <NButton size="tiny" secondary :disabled="!form.lyrics.trim()" @click="rebuildStructure">
                    重新分析
                  </NButton>
                </div>
              </div>
              <div v-if="structure.length" class="structure-list">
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
              <div v-if="structure.length" class="structure-foot">
                预计总时长 {{ structureTotal }} 秒
              </div>
            </div>

            <NButton type="primary" block :loading="submitting" @click="submit">开始生成</NButton>
            <p v-if="meta" class="sensitive-note">{{ meta.sensitive_notice }}</p>
          </NForm>
        </NCard>

        <div class="right-column">
          <NCard v-if="activeTask" class="panel" title="当前任务" :bordered="true" size="small">
            <div class="task-status">
              <NTag :type="tagType(activeTask.status)" size="small">{{ activeTask.status_label }}</NTag>
              <span class="task-id">{{ activeTask.id }}</span>
              <span class="task-seed">seed {{ activeTask.seed }}</span>
              <span
                v-if="activeTask.status === 'queued' || activeTask.status === 'running'"
                class="task-progress-text"
              >
                {{ progressPercent(activeTask) }}%
              </span>
            </div>
            <NProgress
              v-if="activeTask.status === 'queued' || activeTask.status === 'running'"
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
            <template v-if="activeTask.has_audio">
              <img
                v-if="activeTask.waveform_url"
                class="waveform"
                :src="musicWaveformUrl(activeTask.id)"
                alt="音频波形"
              />
              <audio class="audio-player" controls preload="none" :src="musicAudioUrl(activeTask.id)" />
              <div class="task-actions">
                <NButton
                  tag="a"
                  size="small"
                  secondary
                  :href="musicAudioUrl(activeTask.id, true)"
                  target="_blank"
                >
                  <template #icon><NIcon :component="DownloadOutline" :size="14" /></template>
                  下载
                </NButton>
                <NButton size="small" secondary @click="retry(activeTask)">
                  <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
                  换 seed 重新生成
                </NButton>
              </div>
            </template>
          </NCard>

          <NCard class="panel history-panel" title="历史记录" :bordered="true" size="small">
            <NSpin :show="historyLoading">
              <NEmpty v-if="!history.length" description="还没有生成记录" />
              <ul v-else class="history-list">
                <li v-for="task in history" :key="task.id" class="history-item">
                  <div class="history-main">
                    <div class="history-title">
                      <NTag :type="tagType(task.status)" size="small">{{ task.status_label }}</NTag>
                      <span class="history-lyrics">{{ task.title || (task.lyrics || '').split('\n')[0] || task.id }}</span>
                    </div>
                    <div class="history-meta">
                      {{ formatTime(task.created_at) }} · {{ task.duration_seconds }} 秒 · seed {{ task.seed }}
                      <template v-if="task.status === 'queued' || task.status === 'running'">
                        · {{ progressPercent(task) }}%
                      </template>
                    </div>
                    <NProgress
                      v-if="task.status === 'queued' || task.status === 'running'"
                      type="line"
                      :percentage="progressPercent(task)"
                      :show-indicator="false"
                      :height="3"
                      class="history-progress"
                    />
                  </div>
                  <div class="history-actions">
                    <NButton size="tiny" quaternary @click="restoreTask(task)">回显参数</NButton>
                    <NButton
                      v-if="task.has_audio"
                      size="tiny"
                      quaternary
                      @click="playTask(task)"
                    >
                      试听
                    </NButton>
                    <NButton
                      v-if="task.can_resume_remote"
                      size="tiny"
                      quaternary
                      @click="resumeRemote(task)"
                    >
                      继续等待
                    </NButton>
                    <NButton
                      v-if="task.can_cancel_remote"
                      size="tiny"
                      quaternary
                      @click="cancelRemote(task)"
                    >
                      取消远端
                    </NButton>
                    <NButton
                      v-if="task.is_retryable && task.status !== 'running'"
                      size="tiny"
                      quaternary
                      @click="retry(task)"
                    >
                      重试
                    </NButton>
                    <NButton size="tiny" quaternary type="error" @click="remove(task)">删除</NButton>
                  </div>
                </li>
              </ul>
            </NSpin>
          </NCard>
        </div>
      </div>
    </NSpin>
  </section>
</template>

<style scoped>
.music-page {
  min-height: calc(100vh - var(--app-header-height, 64px));
  padding: var(--sp-6) var(--sp-6) var(--sp-16);
  background: var(--bg-base);
  color: var(--text-primary);
}

.music-head {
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
}

.head-desc {
  margin: var(--sp-2) 0 0;
  color: var(--text-secondary);
  font-size: 13px;
}

.music-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.1fr) minmax(0, 0.9fr);
  gap: var(--sp-4);
  align-items: start;
}

@media (max-width: 1100px) {
  .music-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}

.panel {
  border-radius: var(--radius-lg, 12px);
}

.right-column {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}

.form-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--sp-3);
}

.input-with-action {
  position: relative;
  width: 100%;
}

/* 给输入框底部留出按钮空间，避免文字压在按钮下方 */
.input-with-action :deep(.n-input__textarea-el) {
  padding-bottom: 34px;
}

.input-action {
  position: absolute;
  right: 8px;
  bottom: 8px;
  z-index: 2;
}

.lyrics-item {
  margin-top: var(--sp-2);
}

.structure-card {
  margin: 0 0 var(--sp-4);
  padding: var(--sp-3);
  border: 1px solid var(--border-color, rgba(255, 255, 255, 0.08));
  border-radius: 10px;
  background: var(--bg-elevated, rgba(255, 255, 255, 0.02));
}

.structure-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-2);
}

.structure-heading {
  min-width: 0;
}

.structure-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.structure-tip {
  margin-left: 6px;
  font-size: 11px;
  color: var(--text-tertiary, var(--text-secondary));
}

.structure-actions {
  display: flex;
  flex: 0 0 auto;
  gap: 6px;
}

.structure-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 10px;
}

.structure-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 84px 118px;
  align-items: center;
  gap: 8px;
}

.structure-name {
  overflow: hidden;
  font-size: 12px;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.structure-emotion {
  min-width: 0;
}

.structure-foot {
  margin-top: 8px;
  font-size: 11px;
  color: var(--text-secondary);
}

@media (max-width: 520px) {
  .structure-row {
    grid-template-columns: minmax(0, 1fr) 82px;
  }

  .structure-emotion {
    grid-column: 1 / -1;
  }
}

.sensitive-note {
  margin: var(--sp-2) 0 0;
  color: var(--text-tertiary, var(--text-secondary));
  font-size: 12px;
  line-height: 1.6;
}

.task-status {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--text-secondary);
}

.task-id {
  font-family: var(--font-mono, monospace);
}

.waveform {
  display: block;
  width: 100%;
  height: 72px;
  object-fit: cover;
  margin-top: var(--sp-3);
  border-radius: 8px;
  background: var(--bg-elevated, transparent);
}

.audio-player {
  width: 100%;
  margin-top: var(--sp-2);
}

.task-actions {
  display: flex;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
  flex-wrap: wrap;
}

.history-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  max-height: 560px;
  overflow-y: auto;
}

.history-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-2);
  border-radius: 8px;
  background: var(--bg-elevated, rgba(255, 255, 255, 0.03));
}

.history-main {
  min-width: 0;
}

.history-title {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.history-lyrics {
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-meta {
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-tertiary, var(--text-secondary));
}

.history-progress {
  margin-top: 6px;
}

.history-actions {
  display: flex;
  gap: 2px;
  flex-shrink: 0;
}

.mt-8 {
  margin-top: var(--sp-2);
}

.mb-16 {
  margin-bottom: var(--sp-4);
}
</style>
