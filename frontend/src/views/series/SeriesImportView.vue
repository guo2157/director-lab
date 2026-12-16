<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NInput, NSelect, useMessage } from 'naive-ui'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import {
  createManualChapter,
  importChapters,
  listImportBatches,
  listNovelEpisodes,
  previewChapters,
} from '@/api/seriesV3'
import type { ChapterPreview, ChapterPreviewItem, ChapterWarning } from '@/types/seriesV3'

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
const manualTitle = ref('')
const manualText = ref('')
const loading = ref(false)
const importing = ref(false)
const manualSaving = ref(false)
const dragOver = ref(false)

const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const batchesQuery = useQuery({
  queryKey: ['series-import-batches', computed(() => props.seriesId)],
  queryFn: () => listImportBatches(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})

const episodes = computed(() => episodesQuery.data.value?.items ?? [])
const batches = computed(() => batchesQuery.data.value?.items ?? [])

const railSteps = computed<FlowStep[]>(() => [
  { key: 'import', no: '01', label: '导入', routeName: 'series-import', count: episodes.value.filter((e) => e.source_kind === 'import').length },
  { key: 'chapters', no: '02', label: '切章', routeName: 'series-chapters', count: episodes.value.length },
  { key: 'entities', no: '03', label: '实体表', routeName: 'series-entities' },
  { key: 'scripts', no: '04', label: '剧本', routeName: 'series-scripts' },
  { key: 'analysis', no: '05', label: '分析', routeName: 'series-analysis' },
  { key: 'assets', no: '06', label: '资产', routeName: 'series-assets' },
  { key: 'production', no: '07', label: '单集制作', routeName: 'series-episodes' },
])
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.chapters = '请先导入或手写至少一章'
    locks.entities = '请先导入或手写至少一章'
    locks.scripts = '请先导入或手写至少一章'
    locks.analysis = '请先导入或手写至少一章'
    locks.assets = '请先导入或手写至少一章'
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
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['series-novel-episodes'] }),
      queryClient.invalidateQueries({ queryKey: ['series-import-batches'] }),
    ])
    void router.push({ name: 'series-chapters', params: { id: props.seriesId } })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '导入失败')
  } finally {
    importing.value = false
  }
}

async function onManualSave() {
  if (!manualText.value.trim()) {
    message.warning('请填写章节正文')
    return
  }
  manualSaving.value = true
  try {
    const ep = await createManualChapter(props.seriesId, {
      title: manualTitle.value.trim() || undefined,
      text: manualText.value,
    })
    message.success(`已追加为第 ${ep.episode_number} 集`)
    manualTitle.value = ''
    manualText.value = ''
    await queryClient.invalidateQueries({ queryKey: ['series-novel-episodes'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '保存失败')
  } finally {
    manualSaving.value = false
  }
}

function confidenceLabel(c: string) {
  if (c === 'high') return '高置信'
  if (c === 'medium') return '中置信'
  return '低置信'
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="production" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="import" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <h2 class="section-title">01 导入小说</h2>
        <p class="lead">拖拽上传 txt / md / docx，或粘贴小说文本；也可以直接手写一集（正文或大纲自动识别）。原文只做换行与缩进清洗，不改写正文。</p>

        <section class="panel-card upload-card">
          <div
            class="dropzone"
            :class="{ 'is-over': dragOver }"
            role="button"
            tabindex="0"
            aria-label="上传小说文件"
            @click="pickFile"
            @keydown.enter="pickFile"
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
            <p class="drop-title">
              {{ selectedFile ? `已选择：${selectedFile.name}` : '拖拽文件到此处，或点击选择 txt / md / docx' }}
            </p>
            <p class="drop-sub">docx 需环境安装 python-docx；未安装时请转 txt / md 上传</p>
          </div>

          <div class="or-row">或粘贴文本</div>
          <n-input
            v-model:value="pastedText"
            type="textarea"
            :autosize="{ minRows: 6, maxRows: 14 }"
            placeholder="把小说正文粘贴到这里（内容较长时建议上传 txt 文件）"
            :disabled="Boolean(selectedFile)"
          />

          <div class="upload-actions">
            <label class="field-label" for="split-rule">切章方式</label>
            <n-select
              id="split-rule"
              v-model:value="splitRule"
              :options="splitOptions"
              style="max-width: 220px"
            />
            <n-button type="primary" :loading="loading" @click="onPreview">
              上传小说并预览切章
            </n-button>
          </div>
        </section>

        <section v-if="preview" class="panel-card preview-card" aria-label="切章预览">
          <header class="preview-head">
            <div>
              <h3 class="block-title">02 切章预览</h3>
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
            <span class="muted">确认后将按当前顺序追加到系列末尾（当前 {{ episodes.length }} 集，导入后共 {{ episodes.length + edits.length }} 集），总字数 {{ totalPreviewChars }}。</span>
            <n-button type="primary" :loading="importing" :disabled="!edits.length" @click="onImport">
              确认切章（{{ edits.length }} 章）
            </n-button>
          </footer>
        </section>

        <section class="panel-card manual-card">
          <h3 class="block-title">手写一集</h3>
          <p class="muted">可写正文或大纲，系统会自动识别内容类型；新章节只能追加到末尾。</p>
          <div class="manual-grid">
            <n-input v-model:value="manualTitle" placeholder="章节标题（可选）" />
            <n-input
              v-model:value="manualText"
              type="textarea"
              :autosize="{ minRows: 4, maxRows: 10 }"
              placeholder="粘贴正文或大纲…"
            />
          </div>
          <div class="manual-actions">
            <n-button secondary :loading="manualSaving" @click="onManualSave">保存手写章节</n-button>
          </div>
        </section>

        <section class="panel-card batches-card">
          <h3 class="block-title">导入批次</h3>
          <p v-if="!batches.length" class="muted">暂无导入批次</p>
          <ul v-else class="batch-list">
            <li v-for="b in batches" :key="b.id" class="batch-row">
              <span>{{ b.filename || '粘贴文本' }}</span>
              <span class="muted">{{ b.chapter_count }} 章 · {{ b.encoding || '—' }} · {{ b.split_rule || 'auto' }}</span>
              <span class="muted">{{ b.created_at }}</span>
            </li>
          </ul>
        </section>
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
.lead {
  margin: 0 0 var(--sp-4);
  color: var(--text-secondary);
  font-size: 13px;
}
.upload-card,
.preview-card,
.manual-card,
.batches-card {
  margin-bottom: var(--sp-4);
}
.dropzone {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--sp-1);
  padding: var(--sp-8) var(--sp-4);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-lg);
  background: var(--bg-sunken);
  cursor: pointer;
  transition: border-color var(--transition-fast), background var(--transition-fast);
}
.dropzone:hover,
.dropzone.is-over {
  border-color: var(--brand-primary);
  background: var(--brand-soft);
}
.file-input {
  display: none;
}
.drop-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.drop-sub {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.or-row {
  margin: var(--sp-3) 0 var(--sp-2);
  font-size: 12px;
  color: var(--text-tertiary);
  text-align: center;
}
.upload-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-top: var(--sp-3);
}
.field-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.block-title {
  margin: 0 0 var(--sp-1);
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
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
  max-height: 480px;
  overflow-y: auto;
}
.chapter-edit-item {
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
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
}
.chapter-actions,
.preview-foot,
.manual-actions {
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
.manual-grid {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.batch-list {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.batch-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-3);
  font-size: 12px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  color: var(--text-secondary);
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 768px) {
  .upload-actions {
    align-items: stretch;
    flex-direction: column;
  }
  .chapter-textarea {
    min-height: 84px;
  }
}
@media (max-width: 480px) {
  .dropzone {
    padding: var(--sp-5) var(--sp-3);
  }
  .chapter-actions .n-button {
    min-height: 28px;
  }
}
</style>
