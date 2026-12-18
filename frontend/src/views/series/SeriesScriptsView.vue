<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, NIcon, NSelect, useMessage } from 'naive-ui'
import { ArrowForwardOutline } from '@vicons/ionicons5'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import { buildSeriesFlowSteps } from '@/components/series/seriesFlow'
import StageCard from '@/components/ui/StageCard.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import EpisodeDetailDrawer from '@/components/series/EpisodeDetailDrawer.vue'
import {
  cancelSeriesJob,
  confirmSeriesScripts,
  generateSeriesScripts,
  getWorkspaceSummary,
  listNovelEpisodes,
} from '@/api/seriesV3'
import type { BatchJobPayload, NovelEpisode, WorkspaceSummary } from '@/types/seriesV3'

const props = defineProps<{ seriesId: string }>()
const message = useMessage()
const queryClient = useQueryClient()
const router = useRouter()

const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const workspaceQuery = useQuery<WorkspaceSummary>({
  queryKey: ['series-workspace', computed(() => props.seriesId)],
  queryFn: () => getWorkspaceSummary(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})

const episodes = computed(() => episodesQuery.data.value?.items ?? [])
const readiness = computed(() => workspaceQuery.data.value?.asset_readiness ?? null)
const confirmGateReason = computed(() => {
  if (!episodes.value.length) return '请先在「导入与章节」导入或手写章节'
  return ''
})

const assetsStepCount = computed(() => {
  const r = readiness.value
  if (!r) return undefined
  if (r.gate_passed && !r.baseline_total) return '已完成'
  return r.baseline_total ? `${r.baseline_approved}/${r.baseline_total}` : undefined
})
const railSteps = computed<FlowStep[]>(() =>
  buildSeriesFlowSteps({
    import: episodes.value.length,
    scripts: episodes.value.filter((e) => e.generation_status === 'confirmed').length,
    assets: assetsStepCount.value,
  }),
)
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.assets = '请先导入章节'
    locks.production = '请先导入章节'
    return locks
  }
  if (!episodes.value.some((e) => e.generation_status === 'confirmed')) {
    locks.production = '请先确认剧本'
  } else if (!readiness.value?.gate_passed && !readiness.value?.ready) {
    locks.production = '请先完成公共资产出图并存入公共资产库'
  }
  return locks
})

type FilterKey = 'all' | 'not_generated' | 'failed' | 'stale' | 'passed' | 'confirmed'
const activeFilter = ref<FilterKey>('all')
const filterOptions = [
  { label: '全部', value: 'all' },
  { label: '未生成', value: 'not_generated' },
  { label: '失败', value: 'failed' },
  { label: '过期', value: 'stale' },
  { label: '待确认', value: 'passed' },
  { label: '已确认', value: 'confirmed' },
]

function matchFilter(ep: NovelEpisode, f: FilterKey) {
  if (f === 'all') return true
  if (f === 'not_generated') return ep.generation_status === 'not_started' || ep.generation_status === 'generating' || ep.generation_status === 'checking'
  if (f === 'failed') return ep.generation_status === 'failed'
  if (f === 'stale') return ep.is_stale
  if (f === 'passed') return ep.generation_status === 'passed'
  return ep.generation_status === 'confirmed'
}

const visibleEpisodes = computed(() => episodes.value.filter((e) => matchFilter(e, activeFilter.value)))
const selectedIds = ref<string[]>([])
const selectedSet = computed(() => new Set(selectedIds.value))
const selectedEpisodes = computed(() => episodes.value.filter((e) => selectedSet.value.has(e.id)))

const passedCount = computed(() => episodes.value.filter((e) => e.generation_status === 'passed').length)
const confirmedCount = computed(() => episodes.value.filter((e) => e.generation_status === 'confirmed').length)
const nextTarget = computed<{
  label: string
  to: 'series-assets' | 'series-episodes'
} | null>(() => {
  if (!confirmedCount.value) return null
  if (!readiness.value?.gate_passed && !readiness.value?.ready) {
    return { label: '下一步：公共资产出图', to: 'series-assets' }
  }
  return { label: '下一步：分析与制作', to: 'series-episodes' }
})
const failedCount = computed(() => episodes.value.filter((e) => e.generation_status === 'failed').length)
const staleCount = computed(() => episodes.value.filter((e) => e.is_stale).length)
const generatingCount = computed(
  () => episodes.value.filter((e) => ['generating', 'checking'].includes(e.generation_status)).length,
)

const jobId = ref<string | null>(null)
const jobActive = ref(false)
const submitting = ref(false)

function scriptNeedsGeneration(ep: NovelEpisode) {
  if (ep.generation_status === 'confirmed') return false
  if (ep.generation_status === 'passed' && !ep.is_stale) return false
  return true
}
const selectedGeneratable = computed(() => selectedEpisodes.value.filter(scriptNeedsGeneration))
const selectedConfirmable = computed(() =>
  selectedEpisodes.value.filter((e) => e.generation_status === 'passed' && !e.is_stale),
)
const allSelectedConfirmable = computed(
  () => selectedEpisodes.value.length > 0 && selectedConfirmable.value.length === selectedEpisodes.value.length,
)
const allEpisodesPassed = computed(
  () =>
    episodes.value.length > 0 &&
    episodes.value.every((e) => e.generation_status === 'passed' && !e.is_stale),
)
const primaryLabel = computed(() => {
  const n = selectedEpisodes.value.length
  if (!n) return '生成剧本（0）'
  if (allEpisodesPassed.value && selectedIds.value.length === episodes.value.length) return `确认全部（${n}）`
  if (allSelectedConfirmable.value) return `确认所选（${n}）`
  if (!selectedGeneratable.value.length) return '无需重复生成'
  return `生成剧本（${selectedGeneratable.value.length}）`
})
const primaryDisabled = computed(() => {
  if (!selectedEpisodes.value.length) return true
  if (confirmGateReason.value || jobActive.value || submitting.value) return true
  return !selectedGeneratable.value.length && !selectedConfirmable.value.length
})

function toggleSelect(id: string, checked: boolean) {
  if (checked) {
    if (!selectedSet.value.has(id)) selectedIds.value = [...selectedIds.value, id]
  } else {
    selectedIds.value = selectedIds.value.filter((x) => x !== id)
  }
}
function toggleVisibleAll(checked: boolean) {
  const ids = visibleEpisodes.value.map((e) => e.id)
  if (checked) {
    const merged = new Set([...selectedIds.value, ...ids])
    selectedIds.value = [...merged]
  } else {
    const drop = new Set(ids)
    selectedIds.value = selectedIds.value.filter((x) => !drop.has(x))
  }
}
const visibleAllChecked = computed(
  () => visibleEpisodes.value.length > 0 && visibleEpisodes.value.every((e) => selectedSet.value.has(e.id)),
)

function previewLabel(ep: NovelEpisode): { status: 'pending' | 'running' | 'failed' | 'succeeded' | 'stale' | 'locked'; label: string } {
  if (ep.is_stale) return { status: 'stale', label: '已过期' }
  switch (ep.generation_status) {
    case 'generating':
      return { status: 'running', label: '改写中' }
    case 'checking':
      return { status: 'running', label: `优化第 ${ep.generation_round || 1} 轮` }
    case 'failed':
      return { status: 'failed', label: '校验失败' }
    case 'passed':
      return { status: 'pending', label: '待确认' }
    case 'confirmed':
      return { status: 'succeeded', label: '已确认' }
    default:
      return { status: 'locked', label: '待生成' }
  }
}

async function refreshEpisodes() {
  await queryClient.invalidateQueries({ queryKey: ['series-novel-episodes'] })
}

async function onPrimary() {
  if (confirmGateReason.value) {
    message.warning(confirmGateReason.value)
    return
  }
  submitting.value = true
  try {
    if (!selectedGeneratable.value.length) {
      const ids = selectedConfirmable.value.map((e) => e.id)
      if (!ids.length) {
        message.info('所选剧本均已确认，无需重新生成')
        return
      }
      const res = await confirmSeriesScripts(props.seriesId, ids)
      message.success(`已确认 ${res.updated.length} 集，跳过 ${res.skipped.length} 集`)
      await refreshEpisodes()
      return
    }
    const targets = selectedGeneratable.value
    const skipped = selectedEpisodes.value.length - targets.length
    const res = await generateSeriesScripts(
      props.seriesId,
      targets.map((e) => e.id),
    )
    if (!res.job_id) {
      message.info(`无需重复生成：${res.skipped ?? skipped} 集已生成或已确认`)
      return
    }
    jobId.value = res.job_id
    jobActive.value = true
    message.info(
      `已开始生成 ${res.episode_count ?? targets.length} 集剧本${skipped ? `，跳过 ${skipped} 集已生成/已确认` : ''}`,
    )
    await refreshEpisodes()
  } catch (e) {
    message.error(e instanceof Error ? e.message : '操作失败')
  } finally {
    submitting.value = false
  }
}

async function onConfirmAllPassed() {
  if (confirmGateReason.value) {
    message.warning(confirmGateReason.value)
    return
  }
  const ids = episodes.value
    .filter((e) => e.generation_status === 'passed' && !e.is_stale)
    .map((e) => e.id)
  if (!ids.length) return
  submitting.value = true
  try {
    const res = await confirmSeriesScripts(props.seriesId, ids)
    message.success(`已确认 ${res.updated.length} 集，跳过 ${res.skipped.length} 集`)
    await refreshEpisodes()
  } catch (e) {
    message.error(e instanceof Error ? e.message : '确认失败')
  } finally {
    submitting.value = false
  }
}

async function onCancelBatch() {
  if (!jobId.value) return
  try {
    await cancelSeriesJob(props.seriesId, jobId.value)
    message.info('已请求取消批量任务')
  } catch (e) {
    message.error(e instanceof Error ? e.message : '取消失败')
  }
}

async function onJobDone(job: BatchJobPayload) {
  jobActive.value = ['queued', 'running'].includes(job.status)
  await refreshEpisodes()
}

function onRetried(job: BatchJobPayload) {
  jobId.value = job.id
  jobActive.value = true
}

const drawerShow = ref(false)
const activeEpisodeId = ref<string | null>(null)
const activeEpisode = computed(
  () => episodes.value.find((e) => e.id === activeEpisodeId.value) ?? null,
)
function openEpisode(ep: NovelEpisode) {
  activeEpisodeId.value = ep.id
  drawerShow.value = true
}
function onDrawerUpdated() {
  void refreshEpisodes()
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="production" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="scripts" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <header class="page-head">
          <div class="head-copy">
            <h2 class="section-title">剧本</h2>
            <div class="progress-line" aria-label="剧本进度">
              <span>待确认 <strong>{{ passedCount }}</strong></span>
              <span>已确认 <strong>{{ confirmedCount }}</strong></span>
              <span>生成中 <strong>{{ generatingCount }}</strong></span>
              <span :class="{ 'danger-text': failedCount > 0 }">校验失败 <strong>{{ failedCount }}</strong></span>
              <span>已过期 <strong>{{ staleCount }}</strong></span>
            </div>
          </div>
          <div class="head-actions">
            <n-button
              v-if="jobActive"
              size="small"
              secondary
              type="error"
              @click="onCancelBatch"
            >
              取消批量
            </n-button>
            <n-button
              v-if="nextTarget"
              size="small"
              secondary
              type="primary"
              @click="router.push({ name: nextTarget.to, params: { id: seriesId } })"
            >
              {{ nextTarget.label }}
              <n-icon :component="ArrowForwardOutline" :size="14" />
            </n-button>
            <n-button
              v-if="passedCount"
              size="small"
              type="primary"
              :loading="submitting"
              :disabled="Boolean(confirmGateReason) || jobActive"
              :title="confirmGateReason || undefined"
              @click="onConfirmAllPassed"
            >
              确认待确认剧本（{{ passedCount }}）
            </n-button>
          </div>
        </header>

        <StageCard label="批量操作">
          <div class="batch-line">
            <n-checkbox
              :checked="visibleAllChecked"
              :indeterminate="selectedIds.length > 0 && !visibleAllChecked"
              @update:checked="toggleVisibleAll"
            >
              全选当前（{{ visibleEpisodes.length }}）
            </n-checkbox>
            <n-select
              v-model:value="activeFilter"
              :options="filterOptions"
              size="small"
              style="width: 130px"
              aria-label="筛选集状态"
            />
          </div>
          <template v-if="confirmGateReason" #meta>
            <span class="gate-hint">{{ confirmGateReason }}</span>
          </template>
          <template #actions>
            <n-button
              type="primary"
              size="small"
              :loading="submitting"
              :disabled="primaryDisabled"
              :title="confirmGateReason || undefined"
              @click="onPrimary"
            >
              {{ primaryLabel }}
            </n-button>
          </template>
        </StageCard>

        <BatchJobPanel
          v-if="jobId"
          :series-id="seriesId"
          :job-id="jobId"
          @done="onJobDone"
          @retried="onRetried"
          @close="jobId = null"
        />

        <EmptyState
          v-if="!episodes.length"
          title="还没有章节"
          description="请先在「导入与章节」导入或手写一集。"
        />
        <section v-else class="episode-table panel-card" aria-label="集列表">
          <header class="table-head">
            <span class="col-check" />
            <span class="col-no">集</span>
            <span class="col-title">章节</span>
            <span class="col-type">类型</span>
            <span class="col-state">状态</span>
            <span class="col-round">轮次</span>
          </header>
          <ul class="table-body">
            <li v-if="!visibleEpisodes.length" class="table-empty">
              当前筛选下没有剧集
            </li>
            <li
              v-for="ep in visibleEpisodes"
              :key="ep.id"
              class="table-row"
              :class="{ 'is-selected': selectedSet.has(ep.id) }"
              role="button"
              tabindex="0"
              @click="openEpisode(ep)"
              @keydown.enter="openEpisode(ep)"
            >
              <span class="col-check" @click.stop>
                <n-checkbox
                  :checked="selectedSet.has(ep.id)"
                  :aria-label="`选择第 ${ep.episode_number} 集`"
                  @update:checked="(v: boolean) => toggleSelect(ep.id, v)"
                />
              </span>
              <span class="col-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
              <span class="col-title">
                <span class="ep-title">{{ ep.chapter_title || ep.title || `第 ${ep.episode_number} 集` }}</span>
                <span v-if="ep.is_stale && ep.stale_reason" class="ep-stale">{{ ep.stale_reason }}</span>
              </span>
              <span class="col-type">{{ ep.content_kind === 'outline' ? '大纲' : ep.content_kind === 'script' ? '剧本' : '小说' }}</span>
              <span class="col-state">
                <StatusTag
                  :status="previewLabel(ep).status"
                  :label="previewLabel(ep).label"
                  :pulse="['generating', 'checking'].includes(ep.generation_status)"
                />
              </span>
              <span class="col-round">{{ ep.generation_round || '—' }}</span>
            </li>
          </ul>
        </section>
      </main>
    </div>

    <EpisodeDetailDrawer
      v-model:show="drawerShow"
      :series-id="seriesId"
      :episode="activeEpisode"
      @updated="onDrawerUpdated"
    />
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
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.progress-line,
.batch-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2) var(--sp-4);
  font-size: 12px;
  color: var(--text-secondary);
}
.progress-line strong {
  font-family: var(--font-mono);
  color: var(--text-primary);
}
.danger-text {
  color: var(--danger-text);
}
.gate-hint {
  font-size: 12px;
  color: var(--state-warning);
}
.episode-table {
  margin-top: var(--sp-4);
  padding: var(--sp-2);
}
.table-head,
.table-row {
  display: grid;
  grid-template-columns: 32px 40px minmax(0, 1fr) 64px 130px 56px;
  gap: var(--sp-2);
  align-items: center;
}
.table-head {
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  font-size: 11px;
  color: var(--text-tertiary);
}
.table-body {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.table-row {
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid transparent;
  border-radius: var(--radius);
  cursor: pointer;
  transition:
    background var(--transition-fast),
    border-color var(--transition-fast);
}
.table-row:hover {
  background: var(--overlay-hover);
  border-color: var(--border-subtle);
}
.table-row.is-selected {
  background: var(--overlay-selected);
  border-color: var(--brand-line);
}
.table-row.is-selected .ep-title {
  color: var(--brand-hover);
}
.table-row:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.table-empty {
  padding: var(--sp-10) var(--sp-4);
  text-align: center;
  font-size: 12px;
  color: var(--text-tertiary);
}
.col-no,
.col-round {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-tertiary);
}
.col-title {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.ep-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition: color var(--transition-fast);
}
.ep-stale {
  font-size: 11px;
  color: var(--text-tertiary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.col-type {
  font-size: 12px;
  color: var(--text-secondary);
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 768px) {
  .table-head {
    display: none;
  }
  .table-row {
    grid-template-columns: 28px 32px minmax(0, 1fr) auto;
    row-gap: 4px;
  }
  .col-type,
  .col-round {
    display: none;
  }
  .col-state {
    grid-column: 4;
  }
}
@media (max-width: 480px) {
  .table-row {
    min-height: 28px;
    padding: 6px;
  }
  .batch-line {
    gap: var(--sp-2);
  }
}
</style>
