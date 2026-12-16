<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, useMessage } from 'naive-ui'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import { batchAnalyzeSeries, getWorkspaceSummary, listNovelEpisodes } from '@/api/seriesV3'
import type { BatchJobPayload, EpisodeWorkspaceItem, NovelEpisode, WorkspaceSummary } from '@/types/seriesV3'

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
const workspaceEpisodes = computed<Record<string, EpisodeWorkspaceItem>>(() => {
  const map: Record<string, EpisodeWorkspaceItem> = {}
  for (const ep of workspaceQuery.data.value?.episodes ?? []) map[ep.episode_id] = ep
  return map
})
function parseStatusOf(ep: NovelEpisode): string {
  return workspaceEpisodes.value[ep.id]?.project_parse_status ?? 'not_started'
}
const isAnalyzing = computed(() => episodes.value.some((e) => parseStatusOf(e) === 'analyzing'))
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
  const base = Number(workspaceEpisodes.value[ep.id]?.analysis_elapsed_seconds ?? 0)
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
  () => episodes.value.find((e) => parseStatusOf(e) === 'analyzing') ?? null,
)
const analyzedCount = computed(
  () =>
    episodes.value.filter((e) => ['review', 'confirmed'].includes(parseStatusOf(e))).length,
)

const railSteps = computed<FlowStep[]>(() => [
  { key: 'import', no: '01', label: '导入', routeName: 'series-import', count: episodes.value.filter((e) => e.source_kind === 'import').length },
  { key: 'chapters', no: '02', label: '切章', routeName: 'series-chapters', count: episodes.value.length },
  { key: 'entities', no: '03', label: '实体表', routeName: 'series-entities' },
  { key: 'scripts', no: '04', label: '剧本', routeName: 'series-scripts', count: episodes.value.filter((e) => e.generation_status === 'passed').length },
  { key: 'assets', no: '05', label: '资产出图', routeName: 'series-assets' },
  { key: 'analysis', no: '06', label: '分析', routeName: 'series-analysis', count: analyzedCount.value },
  { key: 'production', no: '07', label: '单集制作', routeName: 'series-episodes' },
])
const confirmedCount = computed(() => episodes.value.filter(isSelectable).length)
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.entities = '请先导入章节'
    locks.scripts = '请先导入章节'
    locks.analysis = '请先导入章节'
    locks.assets = '请先导入章节'
    return locks
  }
  if (!confirmedCount.value) {
    locks.assets = '请先确认剧本'
    locks.analysis = '请先确认剧本'
  }
  return locks
})

function isSelectable(ep: NovelEpisode) {
  return ep.generation_status === 'confirmed' && parseStatusOf(ep) !== 'analyzing'
}
function disabledReason(ep: NovelEpisode): string {
  if (parseStatusOf(ep) === 'analyzing') return '本集正在分析中，请等待完成'
  if (ep.generation_status === 'confirmed') return ''
  if (ep.generation_status === 'passed') return '剧本待确认，需先在「04 剧本」确认保存后再分析'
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
    const count = selectedIds.value.length
    const res = await batchAnalyzeSeries(props.seriesId, selectedIds.value)
    jobId.value = res.job_id
    selectedIds.value = []
    message.info(`已提交 ${count} 集分析任务，正在解析制作数据`)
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

function goWorkspace() {
  void router.push({ name: 'series-episodes', params: { id: props.seriesId } })
}

function stateLabel(ep: NovelEpisode): {
  status: 'succeeded' | 'running' | 'pending' | 'failed' | 'locked'
  label: string
} {
  const parse = parseStatusOf(ep)
  if (parse === 'analyzing') {
    return { status: 'running', label: `分析中 ${formatElapsed(elapsedSecondsOf(ep))}` }
  }
  if (parse === 'failed') return { status: 'failed', label: '分析失败' }
  if (parse === 'review') return { status: 'pending', label: '待确认解析' }
  if (parse === 'confirmed') return { status: 'succeeded', label: '已分析' }
  if (ep.generation_status === 'confirmed') return { status: 'pending', label: '待分析' }
  return { status: 'locked', label: '未就绪' }
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="production" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="analysis" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <header class="page-head">
          <div>
            <h2 class="section-title">06 分析</h2>
            <p class="lead">只接受已确认剧本的集；其余集置灰并说明原因。分析可批量并发，复用单集解析；解析成功后按标准名 + 别名绑定实体表，并按同名自动引入已审核的公共资产。</p>
          </div>
          <div class="head-actions">
            <n-button
              type="primary"
              :loading="submitting"
              :disabled="!selectedIds.length"
              @click="onAnalyze"
            >
              分析（{{ selectedIds.length }}）
            </n-button>
          </div>
        </header>

        <BatchJobPanel
          v-if="jobId"
          :series-id="seriesId"
          :job-id="jobId"
          @done="onJobDone"
          @retried="onRetried"
          @close="jobId = null"
        />

        <div v-if="analyzedCount" class="next-step-bar">
          <span class="muted">已有 {{ analyzedCount }} 集完成解析，可进入单集制作查看并继续</span>
          <n-button
            secondary
            type="primary"
            @click="goWorkspace()"
          >
            下一步：单集制作 →
          </n-button>
        </div>

        <p v-if="isAnalyzing && analyzingEpisode" class="analyzing-note" role="status">
          正在分析第 {{ analyzingEpisode.episode_number }} 集制作数据，已用时
          <strong class="elapsed">{{ formatElapsed(elapsedSecondsOf(analyzingEpisode)) }}</strong>
          ，状态每 3 秒自动同步…
        </p>

        <EmptyState
          v-if="!episodes.length"
          title="还没有章节"
          description="请先完成「01 导入」到「04 剧本」确认保存。"
          compact
        />
        <section v-else class="analysis-card panel-card" aria-label="可分析集列表">
          <header class="list-head">
            <n-checkbox
              :checked="allSelected"
              :indeterminate="selectedIds.length > 0 && !allSelected"
              :disabled="!selectableEpisodes.length"
              @update:checked="toggleAll"
            >
              全选已确认剧本的集（{{ selectableEpisodes.length }}）
            </n-checkbox>
            <span class="muted">共 {{ episodes.length }} 集</span>
          </header>
          <ul class="analysis-list">
            <li
              v-for="ep in episodes"
              :key="ep.id"
              class="analysis-row"
              :class="{ 'is-disabled': !isSelectable(ep), 'is-selected': selectedSet.has(ep.id) }"
            >
              <n-checkbox
                :checked="selectedSet.has(ep.id)"
                :disabled="!isSelectable(ep)"
                :aria-label="isSelectable(ep) ? `选择第 ${ep.episode_number} 集` : `第 ${ep.episode_number} 集不可分析：${disabledReason(ep)}`"
                :title="isSelectable(ep) ? undefined : disabledReason(ep)"
                @update:checked="(v: boolean) => toggle(ep.id, v)"
              />
              <span class="row-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
              <span class="row-main">
                <span class="row-title">{{ ep.chapter_title || ep.title || `第 ${ep.episode_number} 集` }}</span>
                <span v-if="!isSelectable(ep)" class="row-reason">{{ disabledReason(ep) }}</span>
              </span>
              <StatusTag
                :status="stateLabel(ep).status"
                :label="stateLabel(ep).label"
                :pulse="parseStatusOf(ep) === 'analyzing'"
              />
              <n-button
                v-if="ep.generation_status === 'confirmed'"
                size="small"
                quaternary
                @click="goWorkspace()"
              >
                进入单集制作
              </n-button>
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
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: var(--sp-3);
}
.lead {
  margin: 0;
  max-width: 80ch;
  color: var(--text-secondary);
  font-size: 13px;
}
.head-actions {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.analysis-card {
  margin-top: var(--sp-4);
  padding: var(--sp-3);
}
.list-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  padding-bottom: var(--sp-2);
  border-bottom: 1px solid var(--border-subtle);
}
.muted {
  font-size: 12px;
  color: var(--text-tertiary);
}
.analysis-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.analysis-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 8px;
  border: 1px solid transparent;
  border-radius: var(--radius);
}
.analysis-row.is-selected {
  background: var(--overlay-selected);
  border-color: var(--brand-line);
}
.analysis-row.is-disabled {
  opacity: 0.72;
  background: var(--muted-soft);
}
.row-no {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-tertiary);
}
.row-main {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.row-title {
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.row-reason {
  font-size: 11px;
  color: var(--text-tertiary);
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 480px) {
  .analysis-row {
    flex-wrap: wrap;
    min-height: 28px;
  }
}


.analyzing-note {
  margin: var(--sp-4) 0 0;
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--brand-hover);
  background: var(--brand-soft);
  border: 1px solid var(--brand-line);
}
.elapsed {
  font-family: var(--font-mono);
  color: var(--text-primary);
}
.next-step-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin: var(--sp-4) 0;
  padding: var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--muted-soft);
  border: 1px solid var(--muted-line);
}
</style>
