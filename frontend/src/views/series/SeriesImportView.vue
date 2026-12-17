<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NIcon, NInput, NSelect, useMessage } from 'naive-ui'
import { ArrowForwardOutline, CloudUploadOutline } from '@vicons/ionicons5'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import { buildSeriesFlowSteps } from '@/components/series/seriesFlow'
import StatusTag from '@/components/ui/StatusTag.vue'
import {
  importChapters,
  listNovelEpisodes,
  patchEpisodeChapter,
  previewChapters,
} from '@/api/seriesV3'
import type { ChapterPreview, ChapterPreviewItem, ChapterWarning, NovelEpisode } from '@/types/seriesV3'

/** 01 导入与章节：上传/粘贴 → 预览切章 → 导入 → 原地逐章编辑。 */
const props = defineProps<{ seriesId: string }>()
const router = useRouter()
const message = useMessage()
const queryClient = useQueryClient()

const fileInput = ref<HTMLInputElement | null>(null)
const selectedFile = ref<File | null>(null)
const pastedText = ref('')
const splitRule = ref<'auto' | 'budget' | 'heading'>('auto')
const preview = ref<ChapterPreview | null>(null)
const edits = ref<ChapterPreviewItem[]>([])
const loading = ref(false)
const importing = ref(false)
const dragOver = ref(false)
const showImport = ref(true)
let importInitialized = false

const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const episodes = computed(() => episodesQuery.data.value?.items ?? [])

const railSteps = computed(() => buildSeriesFlowSteps({ import: episodes.value.length }))
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.entities = '请先导入并保存章节'
    locks.scripts = '请先导入并保存章节'
    locks.production = '请先导入并保存章节'
  }
  return locks
})

const splitOptions = [
  { label: '自动识别章节标题', value: 'auto' },
  { label: '按模型预算切分', value: 'budget' },
  { label: '仅按章节标题', value: 'heading' },
]
const totalPreviewChars = computed(() => edits.value.reduce((sum, c) => sum + (c.text?.length ?? 0), 0))
const overallWarnings = computed<ChapterWarning[]>(() => preview.value?.warnings ?? [])

/* ---------------- 导入与切章预览 ---------------- */
function pickFile() {
  fileInput.value?.click()
}
function onFileChange(ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  if (file) selectedFile.value = file
}
function onDrop(ev: DragEvent) {
  dragOver.value = false
  const file = ev.dataTransfer?.files?.[0] ?? null
  if (file) selectedFile.value = file
}
async function onPreview() {
  if (!selectedFile.value && !pastedText.value.trim()) {
    message.warning('请上传文件或粘贴小说文本')
    return
  }
  loading.value = true
  try {
    const data = await previewChapters(props.seriesId, {
      file: selectedFile.value,
      text: selectedFile.value ? undefined : pastedText.value,
      splitRule: splitRule.value,
    })
    preview.value = data
    edits.value = (data.chapters ?? []).map((c) => ({ ...c, warnings: [...(c.warnings ?? [])] }))
    if (!edits.value.length) message.warning('没有识别到可导入的章节，请调整切分方式')
  } catch (e) {
    message.error(e instanceof Error ? e.message : '切章预览失败')
  } finally {
    loading.value = false
  }
}
function updateEdit(index: number, patch: Partial<ChapterPreviewItem>) {
  const target = edits.value[index]
  if (!target) return
  edits.value[index] = { ...target, ...patch, char_count: (patch.text ?? target.text).length }
}
function mergeNext(index: number) {
  const cur = edits.value[index]
  const next = edits.value[index + 1]
  if (!cur || !next) return
  const merged: ChapterPreviewItem = {
    ...cur,
    text: `${cur.text}\n${next.text}`,
    char_count: cur.text.length + next.text.length + 1,
    warnings: [...(cur.warnings ?? []), { code: 'merged_by_user', message: `已合并「${next.title}」` }],
  }
  edits.value.splice(index, 2, merged)
  renumber()
}
function splitAtCursor(index: number, ev: MouseEvent) {
  const target = edits.value[index]
  if (!target) return
  const textarea = (ev.currentTarget as HTMLElement | null)?.parentElement?.querySelector('textarea') as HTMLTextAreaElement | null
  const cursor = textarea?.selectionStart ?? Math.floor(target.text.length / 2)
  if (cursor <= 0 || cursor >= target.text.length) {
    message.info('请先把光标放在章节正文中间再拆分')
    return
  }
  const before = target.text.slice(0, cursor)
  const after = target.text.slice(cursor)
  const first: ChapterPreviewItem = {
    ...target,
    text: before,
    char_count: before.length,
    title: `${target.title}（上）`,
    warnings: [...(target.warnings ?? []), { code: 'split_by_user', message: '已按光标拆分' }],
  }
  const second: ChapterPreviewItem = {
    ...target,
    index: index + 1,
    text: after,
    char_count: after.length,
    title: `${target.title}（下）`,
    warnings: [...(target.warnings ?? []), { code: 'split_by_user', message: '已按光标拆分' }],
  }
  edits.value.splice(index, 1, first, second)
  renumber()
}
function removeChapter(index: number) {
  edits.value.splice(index, 1)
  renumber()
}
function renumber() {
  edits.value = edits.value.map((c, i) => ({ ...c, index: i }))
}
async function onImport() {
  if (!edits.value.length) {
    message.warning('没有可导入的章节')
    return
  }
  importing.value = true
  try {
    const res = await importChapters(props.seriesId, {
      chapters: edits.value.map((c) => ({ title: c.title, text: c.text })),
      filename: selectedFile.value?.name ?? preview.value?.filename ?? null,
      encoding: preview.value?.encoding ?? null,
      split_rule: splitRule.value,
      raw_text: selectedFile.value ? undefined : pastedText.value || null,
    })
    message.success(`已按确认结果导入 ${res.episodes.length} 章，追加在系列末尾`)
    preview.value = null
    edits.value = []
    selectedFile.value = null
    pastedText.value = ''
    showImport.value = false
    await queryClient.invalidateQueries({ queryKey: ['series-novel-episodes'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '导入失败')
  } finally {
    importing.value = false
  }
}
function confidenceLabel(c: string) {
  if (c === 'high') return '高置信'
  if (c === 'medium') return '中置信'
  return '低置信'
}
function sourceLabel(kind: string) {
  if (kind === 'import') return '导入'
  if (kind === 'manual') return '手写'
  return '旧剧本'
}
function contentLabel(kind: string | null) {
  if (kind === 'outline') return '大纲'
  if (kind === 'script') return '剧本'
  return '小说'
}
function displayChapterTitle(title: string | null | undefined) {
  const value = title || ''
  const stripped = value.replace(/^\s*第[0-9０-９零〇一二两三四五六七八九十百千万]+集\s*[：:、.．\-]?\s*/, '')
  return stripped || value
}

/* ---------------- 章节编辑 ---------------- */
const selectedId = ref<string | null>(null)
const draftTitle = ref('')
const draftText = ref('')
const saving = ref(false)
const staleNote = ref('')
const saveError = ref('')
const savedEpisodeId = ref<string | null>(null)
const savedAt = ref('')

const selected = computed(() => episodes.value.find((e) => e.id === selectedId.value) ?? null)
const locked = computed(
  () => Boolean(selected.value && selected.value.generation_status === 'confirmed'),
)
const dirty = computed(() => {
  const ep = selected.value
  if (!ep) return false
  return (
    draftTitle.value.trim() !== displayChapterTitle(ep.chapter_title || ep.title || '') ||
    draftText.value !== (ep.chapter_text || '')
  )
})
const saveStatus = computed(() => {
  if (!selected.value) return ''
  if (dirty.value) return '有未保存修改'
  if (savedEpisodeId.value === selected.value.id && savedAt.value) return `已保存 ${savedAt.value}`
  return ''
})

watch(
  episodes,
  (list) => {
    if (!importInitialized && episodesQuery.data.value) {
      importInitialized = true
      showImport.value = list.length === 0
    }
    if (!list.length) {
      selectedId.value = null
      return
    }
    if (!selectedId.value || !list.some((e) => e.id === selectedId.value)) {
      selectedId.value = list[0].id
    }
  },
  { immediate: true },
)
watch(
  selected,
  (ep) => {
    draftTitle.value = displayChapterTitle(ep?.chapter_title || ep?.title || '')
    draftText.value = ep?.chapter_text || ''
    staleNote.value = ''
    saveError.value = ''
  },
  { immediate: true },
)
function selectEpisode(ep: NovelEpisode) {
  selectedId.value = ep.id
  staleNote.value = ''
}
async function saveChapter() {
  if (!selected.value) return
  if (!draftText.value.trim()) {
    message.warning('章节正文不能为空')
    return
  }
  saving.value = true
  saveError.value = ''
  const episodeId = selected.value.id
  try {
    const res = await patchEpisodeChapter(episodeId, {
      title: draftTitle.value.trim() || undefined,
      text: draftText.value,
    })
    staleNote.value = res.stale_affected.length
      ? `已标记 ${res.stale_affected.length} 集为过期（含本集）；已分析的集只提示，不会改动分析结果`
      : ''
    savedEpisodeId.value = episodeId
    savedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    message.success('章节已保存')
    await queryClient.invalidateQueries({ queryKey: ['series-novel-episodes'] })
  } catch (e) {
    const text = e instanceof Error ? e.message : '保存失败'
    saveError.value = text
    message.error(text)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="production" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="import" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <header class="page-head">
          <div class="head-copy">
            <h2 class="section-title">导入与章节</h2>
          </div>
          <div class="head-actions">
            <n-button
              v-if="episodes.length"
              size="small"
              secondary
              :aria-expanded="showImport"
              @click="showImport = !showImport"
            >
              {{ showImport ? '收起导入' : '导入新章节' }}
            </n-button>
            <n-button
              v-if="episodes.length"
              size="small"
              secondary
              type="primary"
              @click="router.push({ name: 'series-entities', params: { id: seriesId } })"
            >
              下一步：实体与资产
              <n-icon :component="ArrowForwardOutline" :size="14" />
            </n-button>
          </div>
        </header>

        <section v-if="showImport" class="panel-card upload-card">
          <div class="upload-grid">
            <div
              class="dropzone"
              :class="{ 'is-over': dragOver, 'is-selected': Boolean(selectedFile) }"
              role="button"
              tabindex="0"
              aria-label="上传小说文件"
              @click="pickFile"
              @keydown.enter.prevent="pickFile"
              @keydown.space.prevent="pickFile"
              @dragover.prevent="dragOver = true"
              @dragleave.prevent="dragOver = false"
              @drop.prevent="onDrop"
            >
              <input
                ref="fileInput"
                type="file"
                accept=".txt,.md,.markdown,.docx"
                class="file-input"
                aria-hidden="true"
                tabindex="-1"
                @change="onFileChange"
              />
              <n-icon class="drop-icon" :component="CloudUploadOutline" :size="22" aria-hidden="true" />
              <p class="drop-title">
                {{ selectedFile ? selectedFile.name : '拖拽文件到此处，或点击选择' }}
              </p>
              <p class="drop-sub">
                {{ selectedFile ? '点击可重新选择文件' : '支持 txt / md / docx' }}
              </p>
            </div>
            <div class="paste-pane">
              <label class="field-label" for="paste-text-input">或粘贴文本</label>
              <n-input
                id="paste-text-input"
                v-model:value="pastedText"
                type="textarea"
                :autosize="{ minRows: 8, maxRows: 12 }"
                placeholder="把小说正文粘贴到这里"
                :disabled="Boolean(selectedFile)"
              />
            </div>
          </div>

          <div class="upload-actions">
            <div class="split-field">
              <label class="field-label" for="split-rule">切章方式</label>
              <n-select
                id="split-rule"
                v-model:value="splitRule"
                :options="splitOptions"
                size="small"
                style="width: 200px"
              />
            </div>
            <n-button size="small" type="primary" :loading="loading" @click="onPreview">
              预览切章
            </n-button>
          </div>
        </section>

        <section v-if="preview" class="panel-card preview-card" aria-label="切章预览">
          <header class="preview-head">
            <div>
              <h3 class="block-title">切章预览</h3>
              <p class="muted">
                共 {{ preview.chapter_count }} 章 · {{ preview.total_chars }} 字
                <template v-if="preview.encoding"> · 编码 {{ preview.encoding }}</template>
              </p>
            </div>
            <span class="muted">清洗：换行 {{ preview.cleaning_log?.newlines_normalized ?? 0 }} · 缩进 {{ preview.cleaning_log?.removed_indent_chars ?? 0 }}</span>
          </header>

          <ul v-if="overallWarnings.length" class="warn-list">
            <li v-for="(w, idx) in overallWarnings" :key="idx" class="warn-item">
              {{ w.code }}：{{ w.message }}
            </li>
          </ul>

          <ul class="chapter-edit-list">
            <li v-for="(c, idx) in edits" :key="idx" class="chapter-edit-item">
              <div class="chapter-edit-head">
                <span class="chapter-no">#{{ idx + 1 }}</span>
                <n-input
                  :value="c.title"
                  size="small"
                  placeholder="章节标题"
                  @update:value="(v: string) => updateEdit(idx, { title: v })"
                />
                <span class="confidence" :class="`is-${c.confidence}`">{{ confidenceLabel(c.confidence) }}</span>
                <span class="muted">{{ c.text.length }} 字</span>
              </div>
              <textarea
                class="chapter-textarea"
                :value="c.text"
                rows="3"
                aria-label="章节正文"
                @input="(ev: Event) => updateEdit(idx, { text: (ev.target as HTMLTextAreaElement).value })"
              />
              <ul v-if="c.warnings?.length" class="chapter-warnings">
                <li v-for="(w, wi) in c.warnings" :key="wi">{{ w.message }}</li>
              </ul>
              <div class="chapter-actions">
                <n-button size="small" secondary :disabled="idx === edits.length - 1" @click="mergeNext(idx)">
                  合并下一章
                </n-button>
                <n-button size="small" secondary @click="splitAtCursor(idx, $event)">光标处拆分</n-button>
                <n-button size="small" secondary type="error" @click="removeChapter(idx)">删除</n-button>
              </div>
            </li>
          </ul>

          <footer class="preview-foot">
            <span class="muted">
              导入后共 {{ episodes.length + edits.length }} 集 · 总字数 {{ totalPreviewChars }}
            </span>
            <n-button size="small" type="primary" :loading="importing" :disabled="!edits.length" @click="onImport">
              确认切章（{{ edits.length }} 章）
            </n-button>
          </footer>
        </section>

        <div v-if="episodes.length" class="chapter-grid">
          <aside class="chapter-list panel-card" aria-label="章节列表">
            <h3 class="block-title">
              已导入章节 <span class="count-chip">{{ episodes.length }}</span>
            </h3>
            <button
              v-for="ep in episodes"
              :key="ep.id"
              type="button"
              class="chapter-row"
              :class="{ 'is-active': ep.id === selectedId }"
              @click="selectEpisode(ep)"
            >
              <span class="row-main">
                <span class="row-title">{{ displayChapterTitle(ep.chapter_title || ep.title || `第 ${ep.episode_number} 集`) }}</span>
                <span class="row-meta">
                  {{ (ep.chapter_text || '').length }} 字 · {{ contentLabel(ep.content_kind) }} · {{ sourceLabel(ep.source_kind) }}
                </span>
              </span>
              <StatusTag v-if="ep.is_stale" status="stale" label="已过期" />
            </button>
          </aside>

          <section v-if="selected" class="chapter-detail panel-card" aria-label="章节编辑">
            <header class="detail-head">
              <div class="detail-title">
                <h3 class="block-title">第 {{ selected.episode_number }} 集</h3>
                <span v-if="selected.is_stale && selected.stale_reason" class="muted">
                  过期原因：{{ selected.stale_reason }}
                </span>
              </div>
              <div class="detail-actions">
                <span
                  class="save-status"
                  :class="{ 'is-dirty': dirty, 'is-error': Boolean(saveError) }"
                  aria-live="polite"
                >
                  {{ saveError ? '保存失败' : saveStatus }}
                </span>
                <n-button
                  size="small"
                  type="primary"
                  :loading="saving"
                  :disabled="locked || saving"
                  @click="saveChapter"
                >
                  保存章节
                </n-button>
              </div>
            </header>
            <div class="detail-body">
              <p v-if="staleNote" class="stale-note">{{ staleNote }}</p>
              <p v-if="saveError" class="save-error" role="alert">{{ saveError }}</p>
              <label class="field-label" for="chapter-title-input">章节标题</label>
              <n-input
                id="chapter-title-input"
                v-model:value="draftTitle"
                :disabled="locked"
                placeholder="章节标题"
              />
              <label class="field-label" for="chapter-text-input">章节原文</label>
              <n-input
                id="chapter-text-input"
                v-model:value="draftText"
                type="textarea"
                :disabled="locked"
                :autosize="{ minRows: 12, maxRows: 28 }"
              />
            </div>
          </section>
        </div>
      </main>
    </div>
  </SeriesShell>
</template>

<style scoped>
.flow-layout {
  display: grid;
  grid-template-columns: 216px minmax(0, 1fr);
  gap: var(--sp-5);
  align-items: start;
}
.flow-main {
  min-width: 0;
}
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
}
.head-copy {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  min-width: 0;
}
.head-copy .section-title {
  margin: 0;
}
.head-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.upload-card,
.preview-card {
  margin-bottom: var(--sp-4);
}
.upload-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.25fr);
  gap: var(--sp-4);
  align-items: stretch;
}
.dropzone {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--sp-2);
  min-height: 196px;
  padding: var(--sp-5) var(--sp-4);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-lg);
  background: var(--bg-sunken);
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast);
}
.dropzone:hover,
.dropzone.is-over {
  border-color: var(--brand-primary);
  background: var(--brand-soft);
}
.dropzone.is-selected {
  border-style: solid;
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.dropzone:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.drop-icon {
  color: var(--text-tertiary);
  transition: color var(--transition-fast);
}
.dropzone:hover .drop-icon,
.dropzone.is-over .drop-icon,
.dropzone.is-selected .drop-icon {
  color: var(--brand-hover);
}
.file-input {
  display: none;
}
.drop-title {
  margin: 0;
  max-width: 100%;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
  text-align: center;
  overflow-wrap: anywhere;
}
.drop-sub {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.paste-pane {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
.upload-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-top: var(--sp-4);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
.split-field {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}
.field-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.block-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0;
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.count-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  padding: 0 6px;
  line-height: 18px;
  border-radius: var(--radius-pill);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 500;
  color: var(--text-secondary);
}
.muted {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.preview-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}
.warn-list,
.chapter-warnings {
  margin: var(--sp-2) 0 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.warn-item,
.chapter-warnings li {
  font-size: 12px;
  color: var(--state-warning);
}
.chapter-edit-list {
  list-style: none;
  margin: var(--sp-3) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  max-height: 420px;
  overflow-y: auto;
}
.chapter-edit-item {
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  transition: border-color var(--transition-fast);
}
.chapter-edit-item:focus-within {
  border-color: var(--border-strong);
}
.chapter-edit-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.chapter-no {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-tertiary);
}
.confidence {
  font-size: 11px;
  padding: 1px 8px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border-subtle);
  color: var(--text-secondary);
}
.confidence.is-low {
  color: var(--state-warning);
  border-color: var(--warning-line);
  background: var(--warning-soft);
}
.chapter-textarea {
  width: 100%;
  margin-top: var(--sp-2);
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-panel);
  color: var(--text-primary);
  font-family: var(--font-ui);
  font-size: 12px;
  line-height: 1.6;
  resize: vertical;
  transition: border-color var(--transition-fast);
}
.chapter-textarea:focus {
  outline: none;
  border-color: var(--brand-primary);
}
.chapter-actions,
.preview-foot {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.preview-foot {
  justify-content: space-between;
  margin-top: var(--sp-4);
}
.chapter-grid {
  display: grid;
  grid-template-columns: minmax(220px, 300px) minmax(0, 1fr);
  gap: var(--sp-4);
  align-items: start;
}
.chapter-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  max-height: 640px;
  overflow-y: auto;
  padding: var(--sp-3);
}
.chapter-list .block-title {
  padding: var(--sp-1) var(--sp-2) var(--sp-2);
}
.chapter-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid transparent;
  border-radius: var(--radius);
  background: transparent;
  color: var(--text-secondary);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    background var(--transition-fast),
    border-color var(--transition-fast);
}
.chapter-row:hover {
  background: var(--overlay-hover);
  border-color: var(--border-subtle);
}
.chapter-row:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.chapter-row.is-active {
  background: var(--brand-soft);
  border-color: var(--brand-line);
}
.row-main {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.row-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition: color var(--transition-fast);
}
.chapter-row.is-active .row-title {
  color: var(--brand-hover);
}
.row-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.chapter-detail {
  min-width: 0;
  padding: 0;
}
.detail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
  padding: var(--sp-3) var(--sp-5);
  border-bottom: 1px solid var(--border-subtle);
}
.detail-title {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: var(--sp-2);
  min-width: 0;
}
.detail-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--sp-4) var(--sp-5) var(--sp-5);
  min-width: 0;
}
.detail-body .field-label {
  margin-top: var(--sp-1);
}
.stale-note {
  margin: 0;
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--text-secondary);
  background: var(--muted-soft);
  border: 1px solid var(--muted-line);
}
.detail-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.save-status {
  font-size: 12px;
  color: var(--text-tertiary);
}
.save-status.is-dirty {
  color: var(--state-warning);
}
.save-status.is-error {
  color: var(--danger-text);
}
.save-error {
  margin: 0;
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--danger-text);
  background: var(--danger-soft);
  border: 1px solid var(--danger-line);
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
  .chapter-list {
    max-height: 260px;
  }
}
@media (max-width: 768px) {
  .upload-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .dropzone {
    min-height: 132px;
  }
  .upload-actions {
    align-items: stretch;
    flex-direction: column;
  }
  .split-field {
    justify-content: space-between;
  }
  .chapter-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .detail-head {
    padding: var(--sp-3) var(--sp-4);
  }
  .detail-body {
    padding: var(--sp-3) var(--sp-4) var(--sp-4);
  }
  .chapter-textarea {
    min-height: 84px;
  }
}
@media (max-width: 480px) {
  .dropzone {
    padding: var(--sp-5) var(--sp-3);
  }
  .chapter-actions .n-button,
  .chapter-row {
    min-height: 28px;
  }
}
</style>
