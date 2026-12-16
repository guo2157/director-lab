<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, NSelect, useMessage } from 'naive-ui'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import StageCard from '@/components/ui/StageCard.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import EpisodeDetailDrawer from '@/components/series/EpisodeDetailDrawer.vue'
import {
  cancelSeriesJob,
  checkSeriesScripts,
  confirmSeriesScripts,
  generateSeriesScripts,
  listNovelEpisodes,
  listSeriesEntities,
} from '@/api/seriesV3'
import type { BatchJobPayload, NovelEpisode } from '@/types/seriesV3'

const props = defineProps<{ seriesId: string }>()
const message = useMessage()
const queryClient = useQueryClient()
const router = useRouter()

const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const entitiesQuery = useQuery({
  queryKey: ['series-entities', computed(() => props.seriesId)],
  queryFn: () => listSeriesEntities(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})

const episodes = computed(() => episodesQuery.data.value?.items ?? [])
const entityItems = computed(() => entitiesQuery.data.value?.items ?? [])
const entitiesConfirmed = computed(
  () => entityItems.value.length > 0 && entityItems.value.every((e) => e.entity_status === 'confirmed'),
)
const confirmGateReason = computed(() => {
  if (!episodes.value.length) return '请先在「01 导入」导入或手写章节'
  if (!entityItems.value.length) return '请先在「03 实体表」提取并确认实体表'
  if (!entitiesConfirmed.value) return '请先在「03 实体表」点击「确认实体表」'
  return ''
})

const railSteps = computed<FlowStep[]>(() => [
  { key: 'import', no: '01', label: '导入', routeName: 'series-import', count: episodes.value.filter((e) => e.source_kind === 'import').length },
  { key: 'chapters', no: '02', label: '切章', routeName: 'series-chapters', count: episodes.value.length },
  { key: 'entities', no: '03', label: '实体表', routeName: 'series-entities', count: entityItems.value.length },
  { key: 'scripts', no: '04', label: '剧本', routeName: 'series-scripts', count: episodes.value.filter((e) => e.generation_status === 'passed').length },
  { key: 'assets', no: '05', label: '资产出图', routeName: 'series-assets' },
  { key: 'analysis', no: '06', label: '分析', routeName: 'series-analysis' },
  { key: 'production', no: '07', label: '单集制作', routeName: 'series-episodes' },
])
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.entities = '请先导入章节'
    locks.scripts = '请先导入章节'
    locks.analysis = '请先导入章节'
    locks.assets = '请先导入章节'
    return locks
  }
  if (!entitiesConfirmed.value) {
    locks.scripts = '请先确认实体表'
    locks.assets = '请先确认实体表'
    locks.analysis = '请先确认实体表并生成确认剧本'
    return locks
  }
  if (!episodes.value.some((e) => e.generation_status === 'confirmed')) {
    locks.assets = '请先确认剧本'
    locks.analysis = '请先确认剧本'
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
const failedCount = computed(() => episodes.value.filter((e) => e.generation_status === 'failed').length)
const staleCount = computed(() => episodes.value.filter((e) => e.is_stale).length)
const generatingCount = computed(
  () => episodes.value.filter((e) => ['generating', 'checking'].includes(e.generation_status)).length,
)

const jobId = ref<string | null>(null)
const jobActive = ref(false)
const submitting = ref(false)

const allSelectedPassed = computed(
  () => selectedEpisodes.value.length > 0 && selectedEpisodes.value.every((e) => e.generation_status === 'passed'),
)
const allEpisodesPassed = computed(
  () => episodes.value.length > 0 && episodes.value.every((e) => e.generation_status === 'passed'),
)
const primaryLabel = computed(() => {
  const n = selectedEpisodes.value.length
  if (!n) return '生成剧本（0）'
  if (allEpisodesPassed.value && selectedIds.value.length === episodes.value.length) return `确认全部（${n}）`
  if (allSelectedPassed.value) return `确认所选（${n}）`
  return `生成剧本（${n}）`
})
const primaryDisabled = computed(
  () => !selectedEpisodes.value.length || Boolean(confirmGateReason.value) || jobActive.value || submitting.value,
)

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
function selectByStatus(key: FilterKey) {
  activeFilter.value = key
  selectedIds.value = episodes.value.filter((e) => matchFilter(e, key)).map((e) => e.id)
}
function clearSelection() {
  selectedIds.value = []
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
    if (allSelectedPassed.value) {
      const res = await confirmSeriesScripts(
        props.seriesId,
        selectedEpisodes.value.map((e) => e.id),
      )
      message.success(`已确认 ${res.updated.length} 集，跳过 ${res.skipped.length} 集`)
      await refreshEpisodes()
    } else {
      const ids = selectedEpisodes.value.filter((e) => e.generation_status !== 'confirmed').map((e) => e.id)
      if (!ids.length) {
        message.info('所选集均已确认，无需重新生成')
        return
      }
      const res = await generateSeriesScripts(props.seriesId, ids)
      jobId.value = res.job_id
      jobActive.value = true
      message.info(`已开始生成 ${ids.length} 集剧本`)
      await refreshEpisodes()
    }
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

async function onCheckSelected() {
  const ids = selectedEpisodes.value.map((e) => e.id)
  if (!ids.length) return
  try {
    const res = await checkSeriesScripts(props.seriesId, ids)
    jobId.value = res.job_id
    jobActive.value = true
    message.info(`已开始检查 ${ids.length} 集`)
  } catch (e) {
    message.error(e instanceof Error ? e.message : '启动检查失败')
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
        <h2 class="section-title">04 剧本</h2>
        <p class="lead">一个按钮批量生成：章节改写 → 单集 normalize → 代码检查 → 不通过回灌，最多 2 轮（共 3 次检查）。手改稿只重新检查，不调用 LLM。</p>

        <StageCard label="执行进度">
          <div class="progress-line">
            <span>待确认 <strong>{{ passedCount }}</strong></span>
            <span>已确认 <strong>{{ confirmedCount }}</strong></span>
            <span>生成中 <strong>{{ generatingCount }}</strong></span>
            <span :class="{ 'danger-text': failedCount > 0 }">校验失败 <strong>{{ failedCount }}</strong></span>
            <span>已过期 <strong>{{ staleCount }}</strong></span>
          </div>
          <template #actions>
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
            <n-button
              v-if="jobActive"
              size="small"
              secondary
              type="error"
              @click="onCancelBatch"
            >
              取消批量
            </n-button>
          </template>
        </StageCard>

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
            <n-button size="small" secondary @click="selectByStatus('not_generated')">选未生成</n-button>
            <n-button size="small" secondary @click="selectByStatus('failed')">选失败</n-button>
            <n-button size="small" secondary @click="selectByStatus('stale')">选过期</n-button>
            <n-button size="small" secondary @click="selectByStatus('passed')">选待确认</n-button>
            <n-button size="small" secondary @click="clearSelection">清空选择</n-button>
          </div>
          <template #meta>
            <span v-if="confirmGateReason" class="gate-hint">{{ confirmGateReason }}</span>
            <span v-else-if="!selectedIds.length && passedCount" class="gate-hint">
              有 {{ passedCount }} 集待确认：点上方「确认待确认剧本」或先「选待确认」
            </span>
            <span v-else class="muted">已选 {{ selectedIds.length }} 集 · 全部通过后可一键确认</span>
          </template>
          <template #actions>
            <n-button
              size="small"
              secondary
              :disabled="!selectedEpisodes.length || jobActive"
              @click="onCheckSelected"
            >
              检查所选
            </n-button>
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

        <div v-if="confirmedCount" class="next-step-bar">
          <span class="muted">已有 {{ confirmedCount }} 集剧本确认，下一步按实体表出图并审核入公共资产库</span>
          <n-button
            secondary
            type="primary"
            @click="router.push({ name: 'series-assets', params: { id: seriesId } })"
          >
            下一步：资产出图 →
          </n-button>
        </div>

        <EmptyState
          v-if="!episodes.length"
          title="还没有章节"
          description="请先到「01 导入」上传小说或手写一集。"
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
.lead {
  margin: 0 0 var(--sp-4);
  color: var(--text-secondary);
  font-size: 13px;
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
.muted {
  font-size: 12px;
  color: var(--text-tertiary);
}
.gate-hint {
  font-size: 12px;
  color: var(--state-warning);
}
.next-step-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin: var(--sp-4) 0 0;
  padding: var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--muted-soft);
  border: 1px solid var(--muted-line);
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
  padding: var(--sp-2) var(--sp-2);
  font-size: 11px;
  color: var(--text-tertiary);
  border-bottom: 1px solid var(--border-subtle);
}
.table-body {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.table-row {
  padding: 8px;
  border: 1px solid transparent;
  border-radius: var(--radius);
  cursor: pointer;
  transition: background var(--transition-fast);
}
.table-row:hover {
  background: var(--overlay-hover);
}
.table-row.is-selected {
  background: var(--overlay-selected);
  border-color: var(--brand-line);
}
.table-row:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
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
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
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
