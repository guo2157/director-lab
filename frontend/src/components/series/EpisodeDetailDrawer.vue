<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { NButton, NInput, NSpin, NTabPane, NTabs, useMessage } from 'naive-ui'
import { getEpisodeGeneration, saveSeriesScriptDraft } from '@/api/seriesV3'
import type {
  EpisodeGeneration,
  NovelEpisode,
  ScriptCheckIssue,
  ScriptDraftPayload,
} from '@/types/seriesV3'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'

/** 单集详情抽屉：原文 / 剧本（各轮稿切换与对比、手改只检查）/ 检查报告 */
const props = defineProps<{
  show: boolean
  seriesId: string
  episode: NovelEpisode | null
}>()
const emit = defineEmits<{
  'update:show': [boolean]
  updated: []
}>()

const message = useMessage()
const generation = ref<EpisodeGeneration | null>(null)
const loading = ref(false)
const saving = ref(false)
const loadError = ref('')
const activeTab = ref<'original' | 'script' | 'check'>('original')
const selectedDraftId = ref<string | null>(null)
const editedContent = ref('')
const compareMode = ref(false)
const initialContent = ref('')

const selectedDraft = computed<ScriptDraftPayload | null>(() => {
  const drafts = generation.value?.drafts ?? []
  return drafts.find((d) => d.id === selectedDraftId.value) ?? drafts[drafts.length - 1] ?? null
})
const adaptDraft = computed<ScriptDraftPayload | null>(
  () => (generation.value?.drafts ?? []).find((d) => d.kind === 'adapt') ?? null,
)
const canCompare = computed(
  () =>
    Boolean(adaptDraft.value?.content) &&
    Boolean(selectedDraft.value?.content) &&
    selectedDraft.value?.id !== adaptDraft.value?.id && !editedContent.value,
)

const report = computed(() => generation.value?.report ?? null)
const budget = computed(() => generation.value?.budget_report ?? null)
const issues = computed<ScriptCheckIssue[]>(() => report.value?.issues ?? [])
const warnings = computed<ScriptCheckIssue[]>(() => report.value?.warnings ?? [])
const evaluateScore = computed(() => {
  const ref = report.value?.evaluate_ref
  if (!ref || typeof ref !== 'object') return ''
  const score = (ref as Record<string, unknown>).overall_score
  return score == null ? '' : String(score)
})

function draftLabel(d: ScriptDraftPayload) {
  if (d.round === 0) return '改写稿'
  const kind = d.kind === 'manual' ? '手改' : d.kind === 'upload' ? '上传' : `第 ${d.round} 轮`
  return kind
}

async function loadGeneration() {
  if (!props.episode) return
  loading.value = true
  loadError.value = ''
  try {
    const data = await getEpisodeGeneration(props.episode.id)
    generation.value = data
    const drafts = data.drafts ?? []
    const preferred =
      drafts.find((d) => d.round === data.generation_round && d.content) ??
      drafts[drafts.length - 1] ??
      null
    if (!selectedDraftId.value || !drafts.some((d) => d.id === selectedDraftId.value)) {
      selectedDraftId.value = preferred?.id ?? null
    }
    syncEditor()
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : '生成记录读取失败'
  } finally {
    loading.value = false
  }
}

function syncEditor() {
  const content = selectedDraft.value?.content ?? ''
  editedContent.value = content
  initialContent.value = content
}

function selectDraft(id: string) {
  selectedDraftId.value = id
  compareMode.value = false
  syncEditor()
}

async function saveDraft() {
  if (!props.episode) return
  const text = editedContent.value.trim()
  if (!text) {
    message.warning('剧本正文不能为空')
    return
  }
  saving.value = true
  try {
    const res = await saveSeriesScriptDraft(props.episode.id, text)
    message.success(
      res.generation_status === 'passed' ? '已保存并检查通过' : '已保存，代码检查未通过',
    )
    selectedDraftId.value = null
    await loadGeneration()
    emit('updated')
  } catch (e) {
    message.error(e instanceof Error ? e.message : '保存失败')
  } finally {
    saving.value = false
  }
}

function close() {
  emit('update:show', false)
}

watch(
  () => [props.show, props.episode?.id],
  ([show]) => {
    if (show) {
      selectedDraftId.value = null
      compareMode.value = false
      void loadGeneration()
    }
  },
  { immediate: true },
)
</script>

<template>
  <div v-if="show" class="drawer-layer">
    <div class="drawer-backdrop" aria-hidden="true" @click="close" />
    <aside class="detail-drawer" role="dialog" aria-modal="true" aria-label="单集详情">
      <header class="drawer-head">
        <div class="drawer-title">
          <h2 v-if="episode">
            第 {{ episode.episode_number }} 集
            <span class="title-sub">{{ episode.chapter_title || episode.title || '未命名' }}</span>
          </h2>
          <h2 v-else>单集详情</h2>
          <StatusTag
            v-if="episode"
            :status="episode.is_stale ? 'stale' : episode.generation_status === 'passed' ? 'pending' : episode.generation_status === 'failed' ? 'failed' : episode.generation_status === 'confirmed' ? 'succeeded' : 'running'"
            :label="episode.is_stale ? '已过期' : episode.generation_status === 'passed' ? '待确认' : episode.generation_status === 'failed' ? '校验失败' : episode.generation_status === 'confirmed' ? '已确认' : episode.generation_status === 'checking' ? `优化第 ${episode.generation_round || 1} 轮` : episode.generation_status === 'generating' ? '改写中' : '待生成'"
          />
        </div>
        <n-button size="small" quaternary @click="close">关闭</n-button>
      </header>

      <p v-if="loadError" class="drawer-error">{{ loadError }}</p>

      <n-spin :show="loading">
        <n-tabs v-model:value="activeTab" type="line" size="small" animated>
          <n-tab-pane name="original" tab="原文">
            <p v-if="!episode" class="muted">请选择一集</p>
            <template v-else>
              <div class="meta-row">
                <span>来源：{{ episode.source_kind === 'import' ? '导入' : episode.source_kind === 'manual' ? '手写' : '旧剧本' }}</span>
                <span>类型：{{ episode.content_kind === 'outline' ? '大纲' : episode.content_kind === 'script' ? '剧本' : '小说' }}</span>
                <span>{{ (episode.chapter_text ?? '').length }} 字</span>
              </div>
              <p v-if="episode.is_stale && episode.stale_reason" class="stale-note">
                已过期：{{ episode.stale_reason }}
              </p>
              <pre class="text-block">{{ episode.chapter_text || '（无章节原文）' }}</pre>
            </template>
          </n-tab-pane>

          <n-tab-pane name="script" tab="剧本">
            <EmptyState
              v-if="!generation?.drafts?.length"
              title="还没有剧本稿"
              description="在剧本页选择本集并点击「生成剧本」，或手写后保存检查。"
              compact
            />
            <template v-else>
              <div class="draft-bar">
                <div class="draft-list" role="tablist" aria-label="版本切换">
                  <button
                    v-for="d in generation?.drafts ?? []"
                    :key="d.id"
                    type="button"
                    class="draft-chip"
                    :class="{ 'is-active': selectedDraft?.id === d.id }"
                    :aria-pressed="selectedDraft?.id === d.id"
                    @click="selectDraft(d.id)"
                  >
                    {{ draftLabel(d) }}
                    <StatusTag
                      v-if="d.check_report"
                      :status="d.check_report.passed ? 'succeeded' : 'failed'"
                      :label="d.check_report.passed ? '通过' : '未通过'"
                    />
                  </button>
                </div>
                <label v-if="canCompare" class="compare-toggle">
                  <input v-model="compareMode" type="checkbox" />
                  对比改写稿
                </label>
              </div>

              <div v-if="compareMode && canCompare" class="compare-grid">
                <div>
                  <div class="compare-title">改写稿</div>
                  <pre class="text-block">{{ adaptDraft?.content }}</pre>
                </div>
                <div>
                  <div class="compare-title">{{ selectedDraft ? draftLabel(selectedDraft) : '当前稿' }}</div>
                  <pre class="text-block">{{ selectedDraft?.content }}</pre>
                </div>
              </div>
              <template v-else>
                <p class="muted">
                  当前版本：{{ selectedDraft ? draftLabel(selectedDraft) : '无' }}；手改保存后只重新跑代码检查，不调用 LLM。
                </p>
                <n-input
                  v-model:value="editedContent"
                  type="textarea"
                  :autosize="{ minRows: 12, maxRows: 24 }"
                  placeholder="编辑本集剧本正文…"
                />
                <div class="edit-actions">
                  <n-button
                    size="small"
                    secondary
                    :disabled="editedContent === initialContent"
                    @click="syncEditor"
                  >
                    还原
                  </n-button>
                  <n-button
                    type="primary"
                    size="small"
                    :loading="saving"
                    :disabled="!editedContent.trim() || editedContent === initialContent"
                    @click="saveDraft"
                  >
                    保存并检查
                  </n-button>
                </div>
              </template>
            </template>
          </n-tab-pane>

          <n-tab-pane name="check" tab="检查">
            <EmptyState
              v-if="!report"
              title="还没有检查报告"
              description="生成或保存检查后，这里会列出问题清单、预算报告与可制作性参考分。"
              compact
            />
            <template v-else>
              <section class="check-block">
                <div class="check-head">
                  <strong>结果</strong>
                  <StatusTag
                    :status="report.passed ? 'succeeded' : 'failed'"
                    :label="report.passed ? '通过' : '未通过'"
                  />
                  <span v-if="report.stop_reason" class="muted">停止原因：{{ report.stop_reason }}</span>
                </div>
                <div class="stats-row">
                  <span>预估时长 {{ report.stats?.est_seconds ?? '-' }}s</span>
                  <span>预估镜头 {{ report.stats?.est_shots ?? '-' }}</span>
                  <span>对白 {{ report.stats?.dialogue_count ?? '-' }} 条</span>
                  <span v-if="evaluateScore">
                    可制作性参考分 {{ evaluateScore }} / 10（仅展示，不阻断）
                  </span>
                </div>
              </section>

              <section v-if="issues.length" class="check-block">
                <div class="check-head"><strong>阻断问题（{{ issues.length }}）</strong></div>
                <ul class="issue-list">
                  <li v-for="(it, idx) in issues" :key="`${it.id}-${idx}`" class="issue-item is-error">
                    <div class="issue-top">
                      <span class="issue-id">{{ it.id }} · {{ it.rule }}</span>
                      <span v-if="it.scene" class="issue-scene">{{ it.scene }}</span>
                    </div>
                    <div class="issue-evidence">{{ it.evidence }}</div>
                    <div class="issue-fix">应：{{ it.expected }}；修正：{{ it.fix_hint }}</div>
                    <div v-if="it.suggested_segments" class="issue-fix">
                      建议拆成 {{ it.suggested_segments }} 集
                    </div>
                  </li>
                </ul>
              </section>

              <section v-if="warnings.length" class="check-block">
                <div class="check-head"><strong>警告（{{ warnings.length }}）</strong></div>
                <ul class="issue-list">
                  <li v-for="(it, idx) in warnings" :key="`w-${idx}`" class="issue-item is-warning">
                    <div class="issue-evidence">{{ it.evidence }}</div>
                    <div class="issue-fix">{{ it.fix_hint }}</div>
                    <div v-if="it.suggested_segments" class="issue-fix">
                      建议拆成 {{ it.suggested_segments }} 集
                    </div>
                  </li>
                </ul>
              </section>

              <section v-if="report.new_entity_candidates?.length" class="check-block">
                <div class="check-head"><strong>新实体候选</strong></div>
                <ul class="plain-list">
                  <li v-for="c in report.new_entity_candidates" :key="c.name">
                    <code>{{ c.name }}</code>（{{ c.asset_type }}）— {{ c.evidence }}
                  </li>
                </ul>
              </section>

              <section v-if="budget" class="check-block">
                <div class="check-head"><strong>预算报告</strong></div>
                <div class="stats-row">
                  <span>预算 {{ budget.budget_tokens }} token</span>
                  <span>估算 {{ budget.estimated_tokens }} token</span>
                  <span>窗口 {{ budget.effective_window }}（{{ budget.source }}）</span>
                  <span v-if="budget.over_budget" class="danger-text">
                    本章原文超预算，建议拆成 {{ budget.suggested_segments }} 集
                  </span>
                </div>
                <ul v-if="budget.trims.length" class="plain-list">
                  <li v-for="(t, idx) in budget.trims" :key="idx">{{ t.step }}：{{ t.detail }}</li>
                </ul>
              </section>

              <section v-if="(generation?.drafts?.length ?? 0) > 0" class="check-block">
                <div class="check-head"><strong>各轮记录</strong></div>
                <ul class="plain-list">
                  <li v-for="d in generation?.drafts ?? []" :key="d.id">
                    {{ draftLabel(d) }}：{{ d.content_hash?.slice(0, 10) ?? '—' }}
                    <template v-if="d.check_report">
                      · {{ d.check_report.passed ? '通过' : `未通过（${d.check_report.issues.filter((x) => x.severity === 'error').length} 项）` }}
                    </template>
                  </li>
                </ul>
              </section>
            </template>
          </n-tab-pane>
        </n-tabs>
      </n-spin>
    </aside>
  </div>
</template>

<style scoped>
.drawer-layer {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  justify-content: flex-end;
}
.drawer-backdrop {
  position: absolute;
  inset: 0;
  background: var(--scrim);
}
.detail-drawer {
  position: relative;
  width: min(720px, 96vw);
  height: 100%;
  overflow-y: auto;
  padding: var(--sp-5);
  background: var(--bg-panel);
  border-left: 1px solid var(--border-subtle);
  box-shadow: var(--shadow-lg);
}
.drawer-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-3);
}
.drawer-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.drawer-title h2 {
  margin: 0;
  font-family: var(--font-display);
  font-size: 18px;
  color: var(--text-primary);
}
.title-sub {
  margin-left: var(--sp-2);
  font-size: 13px;
  font-weight: 400;
  color: var(--text-secondary);
}
.drawer-error {
  color: var(--danger-text);
  font-size: 12px;
}
.muted {
  color: var(--text-tertiary);
  font-size: 12px;
}
.meta-row,
.stats-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-4);
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: var(--sp-2);
}
.stale-note {
  margin: var(--sp-2) 0;
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--muted-soft);
  border: 1px solid var(--muted-line);
  color: var(--text-tertiary);
  font-size: 12px;
}
.text-block {
  margin: 0;
  padding: var(--sp-3);
  max-height: 420px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  color: var(--text-primary);
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.7;
}
.draft-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}
.draft-list {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.draft-chip {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-1);
  padding: 4px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  background: var(--bg-sunken);
  color: var(--text-secondary);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}
.draft-chip.is-active {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}
.compare-toggle {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-1);
  font-size: 12px;
  color: var(--text-secondary);
}
.compare-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--sp-3);
}
.compare-title {
  font-size: 12px;
  color: var(--text-tertiary);
  margin-bottom: var(--sp-1);
}
.edit-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.check-block {
  margin-bottom: var(--sp-4);
}
.check-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
  font-size: 13px;
}
.issue-list,
.plain-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.issue-item {
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-sunken);
  font-size: 12px;
}
.issue-item.is-error {
  border-color: var(--danger-line);
  background: var(--danger-soft);
}
.issue-item.is-warning {
  border-color: var(--warning-line);
  background: var(--warning-soft);
}
.issue-top {
  display: flex;
  gap: var(--sp-2);
  color: var(--text-tertiary);
  margin-bottom: 2px;
}
.issue-evidence {
  color: var(--text-primary);
  margin-bottom: 2px;
}
.issue-fix {
  color: var(--text-secondary);
}
.plain-list li {
  font-size: 12px;
  color: var(--text-secondary);
}
.danger-text {
  color: var(--danger-text);
}
@media (max-width: 768px) {
  .detail-drawer {
    width: 100vw;
    padding: var(--sp-3);
  }
  .compare-grid {
    grid-template-columns: 1fr;
  }
}
</style>
