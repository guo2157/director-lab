<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, NIcon, NSpin, useMessage } from 'naive-ui'
import { ArrowForwardOutline } from '@vicons/ionicons5'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import { buildSeriesFlowSteps } from '@/components/series/seriesFlow'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { batchAnalyzeSeries, getWorkspaceSummary, listNovelEpisodes } from '@/api/seriesV3'
import type {
  BatchJobPayload,
  EpisodeWorkspaceItem,
  NovelEpisode,
  WorkspaceSummary,
} from '@/types/seriesV3'

/**
 * 04 分析与制作：批量分析 + 单集制作入口合并为一页。
 * 只接受已确认剧本的集；解析完成后直接进入该集项目继续制作。
 */
const props = defineProps<{ seriesId: string }>()
const router = useRouter()
const message = useMessage()
const queryClient = useQueryClient()

const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const episodes = computed(() => episodesQuery.data.value?.items ?? [])
const workspaceQuery = useQuery<WorkspaceSummary>({
  queryKey: ['series-workspace', computed(() => props.seriesId)],
  queryFn: () => getWorkspaceSummary(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})
const data = computed(() => workspaceQuery.data.value)
const workspaceEpisodes = computed<Record<string, EpisodeWorkspaceItem>>(() => {
  const map: Record<string, EpisodeWorkspaceItem> = {}
  for (const ep of data.value?.episodes ?? []) map[ep.episode_id] = ep
  return map
})
const loading = computed(
  () => (episodesQuery.isFetching.value || workspaceQuery.isFetching.value) && !episodes.value.length,
)
const nextNumber = computed(() => data.value?.next_episode_number ?? episodes.value.length + 1)

function wsOf(ep: NovelEpisode): EpisodeWorkspaceItem | undefined {
  return workspaceEpisodes.value[ep.id]
}
function hasScript(ep: NovelEpisode): boolean {
  return Boolean(wsOf(ep)?.series_script_version_id) || ep.generation_status === 'confirmed'
}
function parseStatusOf(ep: NovelEpisode): string {
  return wsOf(ep)?.project_parse_status ?? 'not_started'
}
function productionOf(ep: NovelEpisode): string {
  return wsOf(ep)?.production_status ?? 'not_started'
}

/** 点击「分析」后、后端状态尚未回写前的本地乐观分析中状态（记录提交时刻） */
const optimisticSince = ref<Record<string, number>>({})
function isEpisodeAnalyzing(ep: NovelEpisode): boolean {
  return parseStatusOf(ep) === 'analyzing' || Boolean(optimisticSince.value[ep.id])
}

const isAnalyzing = computed(() => episodes.value.some((e) => isEpisodeAnalyzing(e)))
watch(workspaceEpisodes, (map) => {
  const keys = Object.keys(optimisticSince.value)
  if (!keys.length) return
  const next = { ...optimisticSince.value }
  let changed = false
  for (const ep of episodes.value) {
    if (!(ep.id in next)) continue
    const status = map[ep.id]?.project_parse_status
    if (status && status !== 'review' && status !== 'not_started') {
      delete next[ep.id]
      changed = true
    }
  }
  if (changed) optimisticSince.value = next
})
const tick = ref(Date.now())
let analysisTimer: number | null = null
let tickTimer: number | null = null
watch(
  isAnalyzing,
  (running) => {
    if (analysisTimer) {
      window.clearInterval(analysisTimer)
      analysisTimer = null
    }
    if (tickTimer) {
      window.clearInterval(tickTimer)
      tickTimer = null
    }
    if (running) {
      tick.value = Date.now()
      analysisTimer = window.setInterval(() => void workspaceQuery.refetch(), 3000)
      tickTimer = window.setInterval(() => {
        tick.value = Date.now()
      }, 1000)
    }
  },
  { immediate: true },
)
onUnmounted(() => {
  if (analysisTimer) window.clearInterval(analysisTimer)
  if (tickTimer) window.clearInterval(tickTimer)
})
function elapsedSecondsOf(ep: NovelEpisode): number {
  if (parseStatusOf(ep) !== 'analyzing') {
    const since = optimisticSince.value[ep.id]
    if (since) return Math.max(0, Math.floor((tick.value - since) / 1000))
  }
  const base = Number(wsOf(ep)?.analysis_elapsed_seconds ?? 0)
  const stamp = Number(workspaceQuery.dataUpdatedAt?.value ?? 0)
  const drift = stamp ? Math.max(0, Math.floor((tick.value - stamp) / 1000)) : 0
  return Math.max(0, base + drift)
}
function formatElapsed(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const sec = total % 60
  const mm = String(m).padStart(2, '0')
  const ss = String(sec).padStart(2, '0')
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`
}
const analyzingEpisode = computed(
  () => episodes.value.find((e) => isEpisodeAnalyzing(e)) ?? null,
)
const analyzedCount = computed(
  () =>
    episodes.value.filter((e) => ['review', 'confirmed'].includes(parseStatusOf(e))).length,
)
const submittedCount = computed(() => episodes.value.filter(hasScript).length)
const sharedAssetTotal = computed(() => {
  const c = data.value?.shared_asset_counts
  return c ? c.characters + c.scenes + c.props : 0
})
const assetReadiness = computed(() => data.value?.asset_readiness ?? null)
const assetGateReason = computed(() => {
  if (!episodes.value.length) return ''
  const r = assetReadiness.value
  // 基线门通过后永久解锁：增量实体不阻塞分析与制作
  if (r?.gate_passed) return ''
  if (!r || (r.baseline_total ?? r.total) === 0) return '系统正在自动提取实体表，请稍候（可在「公共资产出图」查看进度）'
  if (r.pending_merges > 0 || !r.entities_confirmed) return '系统正在自动确认实体表，请稍候（可在「公共资产出图」查看进度）'
  if (!r.ready) {
    return `请先在「公共资产出图」完成全部出图并存入公共资产库（已入库 ${r.baseline_approved}/${r.baseline_total}）`
  }
  return ''
})
const assetGate = computed(() => Boolean(assetGateReason.value))
const assetsStepCount = computed(() => {
  const r = assetReadiness.value
  if (!r) return undefined
  if (r.gate_passed && !r.baseline_total) return '已完成'
  return r.baseline_total ? `${r.baseline_approved}/${r.baseline_total}` : undefined
})

const railSteps = computed<FlowStep[]>(() =>
  buildSeriesFlowSteps({
    import: episodes.value.length,
    scripts: episodes.value.filter((e) => e.generation_status === 'confirmed').length,
    assets: assetsStepCount.value,
    production: analyzedCount.value,
  }),
)
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.scripts = '请先导入章节'
    locks.assets = '请先导入章节'
    locks.production = '请先导入章节'
    return locks
  }
  const r = assetReadiness.value
  if (!episodes.value.some((e) => e.generation_status === 'confirmed')) {
    locks.production = '请先确认剧本'
  } else if (!r || (!r.gate_passed && !r.entities_confirmed)) {
    locks.production = '请先完成公共资产出图（实体表自动确认后全部入库）'
  } else if (!r.gate_passed && !r.ready) {
    locks.production = '请先完成公共资产出图并存入公共资产库'
  }
  return locks
})

/* ---------------- 筛选 ---------------- */
type FilterKey = 'all' | 'unsubmitted' | 'to_parse' | 'producing' | 'done'
const activeFilter = ref<FilterKey>('all')

const PRODUCTION_LABEL: Record<string, string> = {
  not_started: '未开始',
  queued: '排队中',
  running: '制作中',
  reviewing: '待审核',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

function productionKind(s: string): 'pending' | 'running' | 'succeeded' | 'failed' | 'locked' {
  if (s === 'failed') return 'failed'
  if (s === 'running' || s === 'queued') return 'running'
  if (s === 'completed') return 'succeeded'
  if (s === 'reviewing') return 'pending'
  return 'locked'
}

function matchFilter(ep: NovelEpisode, f: FilterKey): boolean {
  const parse = parseStatusOf(ep)
  const production = productionOf(ep)
  switch (f) {
    case 'unsubmitted':
      return !hasScript(ep)
    case 'to_parse':
      return hasScript(ep) && parse !== 'confirmed'
    case 'producing':
      return ['queued', 'running', 'reviewing'].includes(production)
    case 'done':
      return production === 'completed'
    default:
      return true
  }
}

const filters = computed(() => {
  const all = episodes.value
  return [
    { key: 'all' as FilterKey, label: '全部', count: all.length },
    {
      key: 'unsubmitted' as FilterKey,
      label: '未提交剧本',
      count: all.filter((e) => matchFilter(e, 'unsubmitted')).length,
    },
    {
      key: 'to_parse' as FilterKey,
      label: '待解析',
      count: all.filter((e) => matchFilter(e, 'to_parse')).length,
    },
    {
      key: 'producing' as FilterKey,
      label: '制作中',
      count: all.filter((e) => matchFilter(e, 'producing')).length,
    },
    {
      key: 'done' as FilterKey,
      label: '已完成',
      count: all.filter((e) => matchFilter(e, 'done')).length,
    },
  ]
})

const visibleEpisodes = computed(() =>
  episodes.value.filter((ep) => matchFilter(ep, activeFilter.value)),
)

/* ---------------- 批量分析选择 ---------------- */
function isSelectable(ep: NovelEpisode): boolean {
  return !assetGate.value && ep.generation_status === 'confirmed' && !isEpisodeAnalyzing(ep)
}
function disabledReason(ep: NovelEpisode): string {
  if (assetGate.value) return assetGateReason.value
  if (isEpisodeAnalyzing(ep)) return '本集正在分析中，请等待完成'
  if (ep.generation_status === 'confirmed') return ''
  if (ep.generation_status === 'passed') return '剧本待确认，需先在「剧本」确认保存后再分析'
  if (ep.generation_status === 'failed') return '剧本校验失败，需先通过检查并确认'
  return '章节尚未生成剧本，需先生成、检查并确认'
}

const selectedIds = ref<string[]>([])
const selectedSet = computed(() => new Set(selectedIds.value))
const selectableEpisodes = computed(() => episodes.value.filter(isSelectable))
const allSelected = computed(
  () =>
    selectableEpisodes.value.length > 0 &&
    selectableEpisodes.value.every((e) => selectedSet.value.has(e.id)),
)

function toggle(id: string, checked: boolean) {
  if (checked) {
    if (!selectedSet.value.has(id)) selectedIds.value = [...selectedIds.value, id]
  } else {
    selectedIds.value = selectedIds.value.filter((x) => x !== id)
  }
}
function toggleAll(checked: boolean) {
  selectedIds.value = checked ? selectableEpisodes.value.map((e) => e.id) : []
}

const jobId = ref<string | null>(null)
const submitting = ref(false)

async function onAnalyze() {
  if (!selectedIds.value.length) return
  submitting.value = true
  try {
    const ids = [...selectedIds.value]
    const res = await batchAnalyzeSeries(props.seriesId, ids)
    const now = Date.now()
    const next = { ...optimisticSince.value }
    for (const id of ids) next[id] = now
    optimisticSince.value = next
    tick.value = now
    jobId.value = res.job_id
    selectedIds.value = []
    message.info(`已提交 ${ids.length} 集分析任务，正在解析制作数据`)
    await queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '启动分析失败')
  } finally {
    submitting.value = false
  }
}

async function onJobDone(job: BatchJobPayload) {
  await queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
  const skipped = job.items.filter((i) => i.status === 'skipped')
  if (skipped.length) {
    message.info(`有 ${skipped.length} 集被跳过：${skipped[0]?.reason || '未确认剧本'}`)
  }
}

function onRetried(job: BatchJobPayload) {
  jobId.value = job.id
}

/* ---------------- 单集制作入口 ---------------- */
function submitEpisode(ep: NovelEpisode) {
  void router.push({
    name: 'series-episode-submit',
    params: { id: props.seriesId },
    query: { episodeId: ep.id, number: String(ep.episode_number) },
  })
}
function openEpisode(ep: NovelEpisode) {
  const projectId = wsOf(ep)?.project_id
  if (projectId) {
    void router.push(`/project/${projectId}/parse`)
    return
  }
  submitEpisode(ep)
}
function actionLabel(ep: NovelEpisode): string {
  if (!hasScript(ep)) return '提交本集剧本'
  if (isEpisodeAnalyzing(ep)) return '分析中…'
  return '进入制作'
}
function runNext(ep: NovelEpisode) {
  if (!hasScript(ep)) {
    submitEpisode(ep)
    return
  }
  if (isEpisodeAnalyzing(ep)) return
  if (assetGate.value) {
    message.warning(assetGateReason.value)
    goAssets()
    return
  }
  openEpisode(ep)
}
function submitNext() {
  void router.push({ name: 'series-episode-submit', params: { id: props.seriesId } })
}
function goLibrary() {
  void router.push({ name: 'series-library', params: { id: props.seriesId } })
}
function goAssets() {
  void router.push({ name: 'series-assets', params: { id: props.seriesId } })
}

function episodeScore(ep: NovelEpisode): { done: number; total: number } {
  const checks = [
    hasScript(ep),
    parseStatusOf(ep) === 'confirmed',
    productionOf(ep) === 'completed',
  ]
  return { done: checks.filter(Boolean).length, total: checks.length }
}

function stateLabel(ep: NovelEpisode): {
  status: 'succeeded' | 'running' | 'pending' | 'failed' | 'locked'
  label: string
} {
  const parse = parseStatusOf(ep)
  if (isEpisodeAnalyzing(ep)) {
    return { status: 'running', label: `分析中 ${formatElapsed(elapsedSecondsOf(ep))}` }
  }
  if (parse === 'failed') return { status: 'failed', label: '分析失败' }
  if (parse === 'review') return { status: 'pending', label: '待分析' }
  if (parse === 'confirmed') return { status: 'succeeded', label: '已解析' }
  if (ep.generation_status === 'confirmed') return { status: 'pending', label: '待分析' }
  return { status: 'locked', label: '未就绪' }
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="episodes" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="production" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <n-spin :show="loading">
          <header class="page-head">
            <div class="head-copy">
              <h2 class="section-title">分析与制作</h2>
            </div>
            <div class="head-actions">
              <n-button
                size="small"
                type="primary"
                :loading="submitting"
                :disabled="!selectedIds.length || assetGate"
                :title="assetGate ? assetGateReason : undefined"
                @click="onAnalyze"
              >
                分析（{{ selectedIds.length }}）
              </n-button>
            </div>
          </header>

          <section v-if="assetGate && episodes.length" class="panel-card gate-card" aria-label="前置条件">
            <p class="gate-line">{{ assetGateReason }}</p>
            <n-button size="small" type="primary" @click="goAssets">
              前往公共资产出图
              <n-icon :component="ArrowForwardOutline" :size="14" />
            </n-button>
          </section>

          <BatchJobPanel
            v-if="jobId"
            :series-id="seriesId"
            :job-id="jobId"
            @done="onJobDone"
            @retried="onRetried"
            @close="jobId = null"
          />

          <p v-if="isAnalyzing && analyzingEpisode" class="analyzing-note" role="status">
            正在分析第 {{ analyzingEpisode.episode_number }} 集，已用时
            <strong class="elapsed">{{ formatElapsed(elapsedSecondsOf(analyzingEpisode)) }}</strong>
          </p>

          <div class="episodes-toolbar">
            <div class="filter-row" role="tablist" aria-label="剧集筛选">
              <button
                v-for="f in filters"
                :key="f.key"
                type="button"
                class="filter-chip"
                :class="{ 'is-active': f.key === activeFilter }"
                role="tab"
                :aria-selected="f.key === activeFilter"
                @click="activeFilter = f.key"
              >
                {{ f.label }}
                <span class="chip-count">{{ f.count }}</span>
              </button>
            </div>

            <div class="toolbar-aside">
              <span class="aside-meta">
                <span class="series-meta">已提交 <b>{{ submittedCount }}/{{ episodes.length }}</b></span>
                <button type="button" class="series-meta series-meta-link" @click="goLibrary">
                  公共资产 <b>{{ sharedAssetTotal }}</b>
                </button>
              </span>
              <n-button size="small" secondary @click="submitNext">
                提交第 {{ nextNumber }} 集剧本
              </n-button>
            </div>
          </div>

          <EmptyState
            v-if="!episodes.length"
            title="还没有章节"
            description="请先完成章节导入与剧本确认。"
          />

          <div v-else-if="!visibleEpisodes.length" class="empty-filter">
            该筛选下没有剧集，换个条件看看。
          </div>

          <section v-else class="episode-card panel-card" aria-label="分析与制作集列表">
            <header class="list-head">
              <n-checkbox
                :checked="allSelected"
                :indeterminate="selectedIds.length > 0 && !allSelected"
                :disabled="!selectableEpisodes.length || assetGate"
                @update:checked="toggleAll"
              >
                全选已确认剧本的集（{{ selectableEpisodes.length }}）
              </n-checkbox>
              <span class="muted">共 {{ episodes.length }} 集</span>
            </header>

            <ul class="episode-list">
              <li
                v-for="(ep, idx) in visibleEpisodes"
                :key="ep.id"
                class="episode-row"
                :class="{ 'is-selected': selectedSet.has(ep.id), 'is-disabled': !isSelectable(ep) }"
                :style="{ animationDelay: `${Math.min(idx, 12) * 35}ms` }"
              >
                <n-checkbox
                  :checked="selectedSet.has(ep.id)"
                  :disabled="!isSelectable(ep)"
                  :aria-label="isSelectable(ep) ? `选择第 ${ep.episode_number} 集` : `第 ${ep.episode_number} 集不可分析：${disabledReason(ep)}`"
                  :title="isSelectable(ep) ? undefined : disabledReason(ep)"
                  @update:checked="(v: boolean) => toggle(ep.id, v)"
                />

                <div class="ep-index" aria-hidden="true">
                  <span class="ep-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
                  <span class="ep-total">集</span>
                </div>

                <div class="ep-main">
                  <div class="ep-title-row">
                    <b class="ep-title">{{ ep.chapter_title || ep.title || `第 ${ep.episode_number} 集` }}</b>
                    <span v-if="!hasScript(ep)" class="ep-tag muted">待提交剧本</span>
                  </div>
                  <div class="ep-status-row">
                    <StatusTag
                      :status="stateLabel(ep).status"
                      :label="stateLabel(ep).label"
                      :pulse="isEpisodeAnalyzing(ep)"
                    />
                    <StatusTag
                      :status="productionKind(productionOf(ep))"
                      :label="`制作：${PRODUCTION_LABEL[productionOf(ep)] ?? productionOf(ep)}`"
                    />
                    <span v-if="!assetGate && !isSelectable(ep) && disabledReason(ep)" class="row-reason">
                      {{ disabledReason(ep) }}
                    </span>
                  </div>
                  <div class="ep-progress" :aria-label="`完成 ${episodeScore(ep).done} / ${episodeScore(ep).total} 步`">
                    <span
                      v-for="i in episodeScore(ep).total"
                      :key="i"
                      class="step-dot"
                      :class="{ 'is-done': i <= episodeScore(ep).done }"
                    />
                  </div>
                </div>

                <div class="ep-ops">
                  <n-button
                    size="small"
                    secondary
                    :disabled="isEpisodeAnalyzing(ep)"
                    @click="runNext(ep)"
                  >
                    {{ actionLabel(ep) }}
                  </n-button>
                </div>
              </li>
            </ul>
          </section>
        </n-spin>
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
  gap: var(--sp-2);
  min-width: 0;
}
.head-copy .section-title {
  margin: 0;
}
.head-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.gate-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
}
.gate-line {
  margin: 0;
  color: var(--state-warning);
  font-size: 12px;
}
.analyzing-note {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0 0 var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--brand-hover);
  background: var(--brand-soft);
  border: 1px solid var(--brand-line);
}
.analyzing-note::before {
  content: '';
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--brand-primary);
  animation: status-tag-pulse 1.6s ease-in-out infinite;
}
.elapsed {
  font-family: var(--font-mono);
  font-weight: 600;
  color: var(--text-primary);
}
.episodes-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin: 0 0 var(--sp-4);
}
.filter-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.toolbar-aside {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin-left: auto;
}
.aside-meta {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.series-meta {
  display: inline-flex;
  align-items: baseline;
  gap: var(--sp-1);
  font-size: 12px;
  color: var(--text-tertiary);
}
.series-meta b {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}
.series-meta-link {
  padding: 0;
  border: none;
  background: none;
  font-family: inherit;
  cursor: pointer;
  transition: color var(--transition-fast);
}
.series-meta-link:hover {
  color: var(--brand-hover);
}
.series-meta-link:hover b {
  color: var(--brand-hover);
}
.series-meta-link:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: var(--sp-1) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  background: none;
  font-size: 12.5px;
  color: var(--text-secondary);
  cursor: pointer;
  transition:
    color var(--transition-fast),
    border-color var(--transition-fast),
    background var(--transition-fast);
}
.filter-chip:hover {
  color: var(--text-primary);
  border-color: var(--border-strong);
}
.filter-chip:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.filter-chip.is-active {
  color: var(--brand-hover);
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.chip-count {
  font-family: var(--font-mono);
  font-size: 11px;
  opacity: 0.8;
}
.filter-chip.is-active .chip-count {
  opacity: 1;
}
.episode-card {
  padding: var(--sp-3);
}
.list-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  padding: 0 var(--sp-1) var(--sp-3);
  border-bottom: 1px solid var(--border-subtle);
}
.muted {
  font-size: 12px;
  color: var(--text-tertiary);
}
.episode-list {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.episode-row {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-3);
  border: 1px solid transparent;
  border-radius: var(--radius);
  animation: row-in 0.34s var(--ease-out) both;
  transition:
    background var(--transition-fast),
    border-color var(--transition-fast);
}
@keyframes row-in {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}
.episode-row:hover {
  background: var(--overlay-hover);
  border-color: var(--border-subtle);
}
.episode-row.is-selected {
  background: var(--overlay-selected);
  border-color: var(--brand-line);
}
.episode-row.is-disabled {
  opacity: 0.72;
}
.episode-row.is-disabled:hover {
  background: transparent;
  border-color: transparent;
}
.episode-row.is-selected .ep-no {
  color: var(--brand-hover);
}
@media (prefers-reduced-motion: reduce) {
  .episode-row {
    animation: none;
  }
}
.ep-index {
  flex: none;
  display: flex;
  align-items: baseline;
  gap: 2px;
  width: 46px;
  font-family: var(--font-mono);
  color: var(--text-disabled);
}
.ep-no {
  font-size: 20px;
  font-weight: 600;
  color: var(--text-tertiary);
  transition: color var(--transition-fast);
}
.ep-total {
  font-size: 11px;
}
.ep-main {
  flex: 1 1 auto;
  min-width: 0;
}
.ep-title-row {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.ep-title {
  font-size: 14px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ep-tag {
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
}
.ep-tag.muted {
  color: var(--text-tertiary);
  background: var(--muted-soft);
}
.ep-status-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-2);
}
.row-reason {
  font-size: 11px;
  color: var(--text-tertiary);
}
.ep-progress {
  display: flex;
  gap: 4px;
  margin-top: var(--sp-2);
}
.step-dot {
  width: 24px;
  height: 4px;
  border-radius: var(--radius-pill);
  background: var(--border-strong);
  transition: background var(--transition-fast);
}
.step-dot.is-done {
  background: var(--state-success);
}
.ep-ops {
  flex: none;
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.empty-filter {
  padding: var(--sp-10) var(--sp-6);
  text-align: center;
  font-size: 13px;
  color: var(--text-secondary);
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
@media (prefers-reduced-motion: reduce) {
  .analyzing-note::before {
    animation: none;
  }
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 768px) {
  .toolbar-aside {
    width: 100%;
    margin-left: 0;
    justify-content: space-between;
  }
  .episode-row {
    display: grid;
    grid-template-columns: auto auto minmax(0, 1fr);
    gap: var(--sp-2);
    align-items: center;
  }
  .episode-row > .n-checkbox {
    grid-column: 1;
    grid-row: 1;
  }
  .ep-index {
    grid-column: 2;
    grid-row: 1;
    width: auto;
  }
  .ep-main {
    grid-column: 1 / -1;
    grid-row: 2;
  }
  .ep-ops {
    grid-column: 1 / -1;
    grid-row: 3;
    width: 100%;
  }
  .ep-ops :deep(.n-button) {
    flex: 1 1 auto;
  }
}
@media (max-width: 480px) {
  .ep-title {
    white-space: normal;
  }
}
</style>
