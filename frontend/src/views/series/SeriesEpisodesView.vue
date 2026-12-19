<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, NIcon, NSpin, useMessage } from 'naive-ui'
import { AddOutline, ArrowForwardOutline } from '@vicons/ionicons5'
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
const confirmedCount = computed(
  () => episodes.value.filter((e) => parseStatusOf(e) === 'confirmed').length,
)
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
watch(selectableEpisodes, (list) => {
  if (!selectedIds.value.length) return
  const valid = new Set(list.map((e) => e.id))
  const next = selectedIds.value.filter((id) => valid.has(id))
  if (next.length !== selectedIds.value.length) selectedIds.value = next
})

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
  const parse = parseStatusOf(ep)
  if (parse !== 'confirmed') return '查看解析'
  return '进入制作'
}
function isReadyToProduce(ep: NovelEpisode): boolean {
  return hasScript(ep) && !isEpisodeAnalyzing(ep) && parseStatusOf(ep) === 'confirmed'
}
function rowHint(ep: NovelEpisode): string {
  if (assetGate.value || isEpisodeAnalyzing(ep) || isSelectable(ep)) return ''
  return disabledReason(ep)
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

/** 每集只保留一个综合状态：先看解析，再看制作阶段 */
function stateLabel(ep: NovelEpisode): {
  status: 'succeeded' | 'running' | 'pending' | 'failed' | 'locked' | 'stale'
  label: string
} {
  const parse = parseStatusOf(ep)
  if (isEpisodeAnalyzing(ep)) {
    return { status: 'running', label: `分析中 ${formatElapsed(elapsedSecondsOf(ep))}` }
  }
  if (parse === 'failed') return { status: 'failed', label: '分析失败' }
  if (parse === 'confirmed') {
    const production = productionOf(ep)
    if (production === 'running') return { status: 'running', label: '制作中' }
    if (production === 'queued') return { status: 'pending', label: '制作排队中' }
    if (production === 'reviewing') return { status: 'pending', label: '制作待审核' }
    if (production === 'completed') return { status: 'succeeded', label: '制作完成' }
    if (production === 'failed') return { status: 'failed', label: '制作失败' }
    if (production === 'cancelled') return { status: 'stale', label: '制作已取消' }
    return { status: 'succeeded', label: '已解析' }
  }
  if (parse === 'review' || hasScript(ep) || ep.generation_status === 'confirmed') {
    return { status: 'pending', label: '待分析' }
  }
  return { status: 'locked', label: '未提交剧本' }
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
              <h2 class="page-title">分析与制作</h2>
              <div class="head-glance" aria-label="当前进度">
                <span class="glance-item">
                  已提交剧本 <b>{{ submittedCount }}/{{ episodes.length }}</b>
                </span>
                <span class="glance-item">
                  已解析 <b>{{ confirmedCount }}/{{ episodes.length }}</b>
                </span>
                <button type="button" class="glance-item glance-link" @click="goLibrary">
                  公共资产 <b>{{ sharedAssetTotal }}</b>
                </button>
              </div>
            </div>
            <div class="head-actions">
              <n-button size="small" type="primary" @click="submitNext">
                <template #icon>
                  <n-icon :component="AddOutline" :size="14" />
                </template>
                提交第 {{ nextNumber }} 集剧本
              </n-button>
            </div>
          </header>

          <section v-if="assetGate && episodes.length" class="gate-callout" role="status" aria-label="前置条件">
            <span class="gate-mark" aria-hidden="true" />
            <p class="gate-line">{{ assetGateReason }}</p>
            <n-button size="small" secondary @click="goAssets">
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

          <div class="filter-tabs" role="group" aria-label="剧集筛选">
            <button
              v-for="f in filters"
              :key="f.key"
              type="button"
              class="filter-tab"
              :aria-pressed="f.key === activeFilter"
              @click="activeFilter = f.key"
            >
              {{ f.label }}
              <span class="filter-count">{{ f.count }}</span>
            </button>
          </div>

          <EmptyState
            v-if="!episodes.length"
            title="还没有章节"
            description="请先完成章节导入与剧本确认。"
          />

          <div v-else-if="!visibleEpisodes.length" class="empty-filter">
            <p class="empty-filter-copy">该筛选下没有剧集</p>
            <button type="button" class="empty-filter-reset" @click="activeFilter = 'all'">
              查看全部 {{ episodes.length }} 集
            </button>
          </div>

          <section v-else class="episode-board" aria-label="分析与制作集列表">
            <header class="board-head">
              <n-checkbox
                :checked="allSelected"
                :indeterminate="selectedIds.length > 0 && !allSelected"
                :disabled="!selectableEpisodes.length || assetGate"
                @update:checked="toggleAll"
              >
                全选可分析的集（{{ selectableEpisodes.length }}）
              </n-checkbox>
              <span class="board-total">共 {{ visibleEpisodes.length }} 集</span>
            </header>

            <ul class="episode-list">
              <li
                v-for="(ep, idx) in visibleEpisodes"
                :key="ep.id"
                class="episode-row"
                :class="{ 'is-selected': selectedSet.has(ep.id), 'is-blocked': !isSelectable(ep) }"
                :style="{ animationDelay: `${Math.min(idx, 8) * 30}ms` }"
              >
                <div class="ep-select">
                  <n-checkbox
                    :checked="selectedSet.has(ep.id)"
                    :disabled="!isSelectable(ep)"
                    :aria-label="isSelectable(ep) ? `选择第 ${ep.episode_number} 集` : `第 ${ep.episode_number} 集不可分析：${disabledReason(ep)}`"
                    :title="isSelectable(ep) ? undefined : disabledReason(ep)"
                    @update:checked="(v: boolean) => toggle(ep.id, v)"
                  />
                </div>

                <div class="ep-index" aria-hidden="true">
                  <span class="ep-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
                  <span class="ep-total">集</span>
                </div>

                <div class="ep-main">
                  <div class="ep-title-row">
                    <b class="ep-title">{{ ep.chapter_title || ep.title || `第 ${ep.episode_number} 集` }}</b>
                    <StatusTag
                      :status="stateLabel(ep).status"
                      :label="stateLabel(ep).label"
                      :pulse="isEpisodeAnalyzing(ep)"
                    />
                  </div>
                  <p v-if="rowHint(ep)" class="ep-hint">{{ rowHint(ep) }}</p>
                </div>

                <div class="ep-ops">
                  <n-button
                    class="ep-action"
                    size="small"
                    secondary
                    :type="isReadyToProduce(ep) ? 'primary' : 'default'"
                    :disabled="isEpisodeAnalyzing(ep)"
                    :title="assetGate && isReadyToProduce(ep) ? assetGateReason : undefined"
                    @click="runNext(ep)"
                  >
                    {{ actionLabel(ep) }}
                    <n-icon v-if="isReadyToProduce(ep)" :component="ArrowForwardOutline" :size="14" />
                  </n-button>
                </div>
              </li>
            </ul>

            <Transition name="dock">
              <div v-if="selectedIds.length" class="selection-dock" role="region" aria-label="批量分析">
                <div class="dock-info">
                  <span class="dock-count">已选 <b>{{ selectedIds.length }}</b> 集</span>
                  <button type="button" class="dock-clear" @click="selectedIds = []">取消选择</button>
                </div>
                <n-button type="primary" size="small" :loading="submitting" :disabled="assetGate" @click="onAnalyze">
                  开始分析
                  <n-icon :component="ArrowForwardOutline" :size="14" />
                </n-button>
              </div>
            </Transition>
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
  gap: var(--sp-4);
  margin-bottom: var(--sp-5);
}
.head-copy {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
.page-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 24px;
  line-height: 1.15;
  font-weight: 600;
  letter-spacing: -0.015em;
  color: var(--text-primary);
}
.head-glance {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  row-gap: var(--sp-1);
}
.glance-item {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  padding: 0 var(--sp-3);
  border-left: 1px solid var(--border-subtle);
  font-size: 12px;
  line-height: 18px;
  color: var(--text-tertiary);
}
.glance-item:first-child {
  padding-left: 0;
  border-left: none;
}
.glance-item b {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}
.glance-link {
  border-top: none;
  border-right: none;
  border-bottom: none;
  background: none;
  font-family: inherit;
  cursor: pointer;
  transition: color var(--transition-fast);
}
.glance-link:hover,
.glance-link:hover b {
  color: var(--brand-hover);
}
.glance-link:focus-visible {
  outline: none;
  border-radius: var(--radius-sm);
  box-shadow: var(--focus-ring);
}
.head-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.gate-callout {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-bottom: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  background: var(--warning-soft);
  border: 1px solid var(--warning-line);
  border-radius: var(--radius-md);
}
.gate-mark {
  flex: none;
  width: 3px;
  height: 18px;
  border-radius: var(--radius-pill);
  background: var(--state-warning);
}
.gate-line {
  flex: 1 1 240px;
  margin: 0;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--state-warning);
}
.analyzing-note {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0 0 var(--sp-4);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-md);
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
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
}
.filter-tabs {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  max-width: 100%;
  margin: 0 0 var(--sp-4);
  padding: 3px;
  overflow-x: auto;
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  scrollbar-width: none;
}
.filter-tabs::-webkit-scrollbar {
  display: none;
}
.filter-tab {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  flex: none;
  padding: 5px 11px;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: none;
  font-family: inherit;
  font-size: 12.5px;
  line-height: 20px;
  color: var(--text-secondary);
  white-space: nowrap;
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background var(--transition-fast),
    border-color var(--transition-fast);
}
.filter-tab:hover {
  color: var(--text-primary);
  background: var(--overlay-hover);
}
.filter-tab[aria-pressed='true'] {
  color: var(--brand-hover);
  background: var(--brand-soft);
  border-color: var(--brand-line);
  box-shadow: var(--card-sheen);
}
.filter-tab:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.filter-count {
  min-width: 18px;
  padding: 0 5px;
  border-radius: var(--radius-pill);
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 17px;
  font-variant-numeric: tabular-nums;
  text-align: center;
  color: var(--text-tertiary);
  background: var(--neutral-soft);
  transition:
    color var(--transition-fast),
    background var(--transition-fast);
}
.filter-tab[aria-pressed='true'] .filter-count {
  color: var(--brand-hover);
  background: var(--bg-elevated);
}
.empty-filter {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-10) var(--sp-6);
  text-align: center;
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.empty-filter-copy {
  margin: 0;
  font-size: 13px;
  color: var(--text-secondary);
}
.empty-filter-reset {
  padding: 5px 12px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  background: none;
  font-family: inherit;
  font-size: 12px;
  color: var(--brand-hover);
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast);
}
.empty-filter-reset:hover {
  background: var(--brand-soft);
  border-color: var(--brand-line);
}
.empty-filter-reset:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.episode-board {
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  box-shadow: var(--card-sheen);
}
.board-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  min-height: 44px;
  padding: 10px var(--sp-4);
  background: var(--bg-sunken);
  border-bottom: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg) var(--radius-lg) 0 0;
}
.board-head :deep(.n-checkbox__label) {
  font-size: 12.5px;
  color: var(--text-secondary);
}
.board-total {
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}
.episode-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.episode-row {
  position: relative;
  display: grid;
  grid-template-columns: auto 48px minmax(0, 1fr) auto;
  align-items: center;
  column-gap: var(--sp-4);
  padding: 14px var(--sp-4);
  border-bottom: 1px solid var(--border-subtle);
  animation: row-in 0.28s var(--ease-out) both;
  transition: background var(--transition-fast);
}
.episode-row:last-child {
  border-bottom: none;
  border-radius: 0 0 var(--radius-lg) var(--radius-lg);
}
.episode-row::before {
  content: '';
  position: absolute;
  left: 0;
  top: 10px;
  bottom: 10px;
  width: 2px;
  border-radius: 0 2px 2px 0;
  background: var(--brand-primary);
  opacity: 0;
  transform: scaleY(0.35);
  transition:
    opacity var(--transition-fast),
    transform var(--transition-base);
}
@keyframes row-in {
  from {
    opacity: 0;
    transform: translateY(4px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}
.episode-row:hover {
  background: var(--overlay-hover);
}
.episode-row:hover::before {
  opacity: 0.55;
  transform: scaleY(1);
}
.episode-row.is-selected {
  background: var(--overlay-selected);
}
.episode-row.is-selected::before {
  opacity: 1;
  transform: scaleY(1);
}
.episode-row.is-blocked:not(.is-selected) .ep-title {
  color: var(--text-secondary);
}
.ep-select {
  display: flex;
  align-items: center;
}
.ep-index {
  display: flex;
  align-items: baseline;
  gap: 3px;
  font-family: var(--font-display);
  line-height: 1;
  color: var(--text-tertiary);
}
.ep-no {
  font-size: 25px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
  transition: color var(--transition-fast);
}
.ep-total {
  font-family: var(--font-ui);
  font-size: 11px;
  color: var(--text-disabled);
}
.episode-row:hover .ep-no,
.episode-row.is-selected .ep-no {
  color: var(--brand-hover);
}
.ep-main {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.ep-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  min-width: 0;
}
.ep-title {
  font-size: 14.5px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}
.ep-title-row :deep(.status-tag) {
  flex: none;
}
.ep-hint {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--text-tertiary);
}
.ep-ops {
  display: flex;
  align-items: center;
  justify-content: flex-end;
}
.ep-action {
  min-width: 96px;
}
.selection-dock {
  position: sticky;
  bottom: var(--sp-4);
  z-index: 3;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin: var(--sp-3);
  padding: 10px 12px 10px 16px;
  background: var(--bg-elevated);
  border: 1px solid var(--brand-line);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-lg), var(--card-sheen);
}
.dock-info {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.dock-count {
  font-size: 12.5px;
  color: var(--text-secondary);
}
.dock-count b {
  font-family: var(--font-mono);
  font-size: 14px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
}
.dock-clear {
  padding: 0;
  border: none;
  background: none;
  font-family: inherit;
  font-size: 12px;
  color: var(--text-tertiary);
  cursor: pointer;
  transition: color var(--transition-fast);
}
.dock-clear:hover {
  color: var(--brand-hover);
}
.dock-clear:focus-visible {
  outline: none;
  border-radius: var(--radius-sm);
  box-shadow: var(--focus-ring);
}
.dock-enter-active,
.dock-leave-active {
  transition:
    opacity var(--transition-fast),
    transform var(--transition-fast);
}
.dock-enter-from,
.dock-leave-to {
  opacity: 0;
  transform: translateY(6px);
}
@media (prefers-reduced-motion: reduce) {
  .episode-row {
    animation: none;
  }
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
  .page-head {
    gap: var(--sp-3);
    margin-bottom: var(--sp-4);
  }
  .page-title {
    font-size: 22px;
  }
  .filter-tabs {
    display: flex;
    width: 100%;
  }
  .board-head {
    padding: 10px var(--sp-3);
  }
  .episode-row {
    grid-template-columns: auto 42px minmax(0, 1fr);
    grid-template-areas:
      'select index main'
      'select index ops';
    align-items: start;
    row-gap: 10px;
    column-gap: var(--sp-3);
    padding: 13px var(--sp-3);
  }
  .ep-select {
    grid-area: select;
    padding-top: 2px;
  }
  .ep-index {
    grid-area: index;
    padding-top: 1px;
  }
  .ep-main {
    grid-area: main;
  }
  .ep-ops {
    grid-area: ops;
    justify-content: flex-start;
  }
  .ep-action {
    min-width: 0;
  }
  .selection-dock {
    margin: var(--sp-2) var(--sp-3) var(--sp-3);
  }
}
@media (max-width: 480px) {
  .head-actions {
    width: 100%;
  }
  .head-actions :deep(.n-button) {
    width: 100%;
  }
  .selection-dock :deep(.n-button) {
    width: 100%;
  }
  .dock-info {
    width: 100%;
    justify-content: space-between;
  }
}
</style>
