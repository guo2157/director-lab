<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { NButton, NSpin } from 'naive-ui'
import { getWorkspaceSummary } from '@/api/seriesV3'
import type { EpisodeWorkspaceItem, WorkspaceSummary } from '@/types/seriesV3'
import SeriesShell from '@/components/series/SeriesShell.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'

/**
 * 剧集页：系列内所有集的状态矩阵与入口。
 * 连续集简化后只展示：剧本 → 解析 → 制作 三段真实状态。
 */
const props = defineProps<{ seriesId: string }>()
const router = useRouter()

const query = useQuery<WorkspaceSummary>({
  queryKey: ['series-workspace', computed(() => props.seriesId)],
  queryFn: () => getWorkspaceSummary(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})

const data = computed(() => query.data.value)
const episodes = computed(() => data.value?.episodes ?? [])
const nextNumber = computed(() => data.value?.next_episode_number ?? episodes.value.length + 1)
const submittedCount = computed(
  () => episodes.value.filter((e: EpisodeWorkspaceItem) => e.series_script_version_id).length,
)
const sharedAssetTotal = computed(() => {
  const c = data.value?.shared_asset_counts
  return c ? c.characters + c.scenes + c.props : 0
})

type FilterKey = 'all' | 'unsubmitted' | 'to_parse' | 'producing' | 'done'
const activeFilter = ref<FilterKey>('all')

const PARSE_LABEL: Record<string, string> = {
  not_started: '未解析',
  analyzing: '解析中',
  review: '待确认',
  confirmed: '已解析',
  failed: '解析失败',
}
const PRODUCTION_LABEL: Record<string, string> = {
  not_started: '未开始',
  queued: '排队中',
  running: '制作中',
  reviewing: '待审核',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

function parseKind(s: string): 'pending' | 'running' | 'succeeded' | 'failed' | 'locked' {
  if (s === 'failed') return 'failed'
  if (s === 'analyzing') return 'running'
  if (s === 'confirmed') return 'succeeded'
  if (s === 'review') return 'pending'
  return 'locked'
}
function productionKind(s: string): 'pending' | 'running' | 'succeeded' | 'failed' | 'locked' {
  if (s === 'failed') return 'failed'
  if (s === 'running' || s === 'queued') return 'running'
  if (s === 'completed') return 'succeeded'
  if (s === 'reviewing') return 'pending'
  return 'locked'
}

function matchFilter(ep: EpisodeWorkspaceItem, f: FilterKey): boolean {
  const hasScript = Boolean(ep.series_script_version_id)
  switch (f) {
    case 'unsubmitted':
      return !hasScript
    case 'to_parse':
      return hasScript && ep.project_parse_status !== 'confirmed'
    case 'producing':
      return ['queued', 'running', 'reviewing'].includes(ep.production_status)
    case 'done':
      return ep.production_status === 'completed'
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

function openEpisode(ep: EpisodeWorkspaceItem) {
  if (ep.project_id) {
    // 连续集不再有中间工作区：直接进入该集独立项目的解析页
    void router.push(`/project/${ep.project_id}/parse`)
    return
  }
  void router.push({
    name: 'series-episode-submit',
    params: { id: props.seriesId },
    query: { episodeId: ep.episode_id, number: String(ep.episode_number) },
  })
}

/** 每集最值得做的下一步：直接进入该集独立项目，不在系列层做中间页 */
function nextAction(ep: EpisodeWorkspaceItem): {
  label: string
  to: 'submit' | 'parse' | 'project'
} {
  if (!ep.series_script_version_id) return { label: '提交本集剧本', to: 'submit' }
  if (ep.project_parse_status !== 'confirmed') return { label: '去项目解析', to: 'parse' }
  if (['queued', 'running', 'reviewing'].includes(ep.production_status))
    return { label: '继续制作', to: 'project' }
  if (ep.production_status === 'completed') return { label: '查看制作', to: 'project' }
  return { label: '开始制作', to: 'project' }
}

function runNext(ep: EpisodeWorkspaceItem) {
  const action = nextAction(ep)
  if (action.to === 'submit') {
    void router.push({
      name: 'series-episode-submit',
      params: { id: props.seriesId },
      query: { episodeId: ep.episode_id, number: String(ep.episode_number) },
    })
    return
  }
  if ((action.to === 'project' || action.to === 'parse') && ep.project_id) {
    void router.push(
      action.to === 'parse'
        ? `/project/${ep.project_id}/parse`
        : { name: 'script', params: { id: ep.project_id } },
    )
    return
  }
  openEpisode(ep)
}

function goProject(ep: EpisodeWorkspaceItem) {
  if (!ep.project_id) {
    openEpisode(ep)
    return
  }
  void router.push({ name: 'script', params: { id: ep.project_id } })
}

function submitNext() {
  void router.push({ name: 'series-episode-submit', params: { id: props.seriesId } })
}

function goAssets() {
  void router.push({ name: 'series-assets', params: { id: props.seriesId } })
}

function episodeScore(ep: EpisodeWorkspaceItem): { done: number; total: number } {
  const checks = [
    Boolean(ep.series_script_version_id),
    ep.project_parse_status === 'confirmed',
    ep.production_status === 'completed',
  ]
  return { done: checks.filter(Boolean).length, total: checks.length }
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="episodes" :show-stats="false">
    <n-spin :show="query.isFetching.value && !data">
      <div class="episodes-toolbar">
        <h2 class="visually-hidden">剧集</h2>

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
            <button type="button" class="series-meta series-meta-link" @click="goAssets">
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
        title="还没有提交任何一集"
        description="从第 1 集开始：把你写好的剧本正文粘贴进来，系统按单集流程完成解析、资产、分镜与视频。"
        action-text="提交第 1 集剧本"
        @action="submitNext"
      />

      <div v-else-if="!visibleEpisodes.length" class="empty-filter">
        该筛选下没有剧集，换个条件看看。
      </div>

      <ul v-else class="episode-list">
        <li
          v-for="(ep, idx) in visibleEpisodes"
          :key="ep.episode_id"
          class="episode-row"
          :style="{ animationDelay: `${Math.min(idx, 12) * 35}ms` }"
        >
          <div class="ep-index" aria-hidden="true">
            <span class="ep-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
            <span class="ep-total">集</span>
          </div>

          <div class="ep-main">
            <div class="ep-title-row">
              <b class="ep-title">{{ ep.title || `第 ${ep.episode_number} 集` }}</b>
              <span v-if="!ep.series_script_version_id" class="ep-tag muted">待提交剧本</span>
            </div>
            <div class="ep-status-row">
              <StatusTag
                :status="ep.series_script_version_id ? 'succeeded' : 'locked'"
                :label="ep.series_script_version_id ? '剧本已提交' : '剧本未提交'"
              />
              <StatusTag
                :status="parseKind(ep.project_parse_status)"
                :label="`解析：${PARSE_LABEL[ep.project_parse_status] ?? ep.project_parse_status}`"
              />
              <StatusTag
                :status="productionKind(ep.production_status)"
                :label="`制作：${PRODUCTION_LABEL[ep.production_status] ?? ep.production_status}`"
              />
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
            <n-button size="small" secondary @click="runNext(ep)">
              {{ nextAction(ep).label }}
            </n-button>
            <n-button
              v-if="ep.project_id && nextAction(ep).to !== 'project'"
              size="small"
              quaternary
              @click="goProject(ep)"
            >
              项目工作台
            </n-button>
          </div>
        </li>
      </ul>
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
.episodes-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin-bottom: var(--sp-4);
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
  outline: 2px solid var(--brand-line);
  outline-offset: 2px;
}
.filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 12px;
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
.episode-list {
  list-style: none;
  margin: 0;
  padding: 0;
  border-top: 1px solid var(--border-subtle);
}
.episode-row {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  padding: var(--sp-4) 0;
  border-bottom: 1px solid var(--border-subtle);
  animation: row-in 0.34s var(--ease-out) both;
  transition: background var(--transition-fast), padding-left var(--transition-fast);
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
  padding-left: var(--sp-2);
}
@media (prefers-reduced-motion: reduce) {
  .episode-row {
    animation: none;
  }
  .episode-row:hover {
    padding-left: 0;
  }
}
.ep-index {
  flex: none;
  display: flex;
  align-items: baseline;
  gap: 2px;
  width: 54px;
  font-family: var(--font-mono);
  color: var(--text-disabled);
}
.ep-no {
  font-size: 22px;
  font-weight: 600;
  color: var(--text-tertiary);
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
  font-size: 14.5px;
  color: var(--text-primary);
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
.ep-progress {
  display: flex;
  gap: 4px;
  margin-top: var(--sp-2);
}
.step-dot {
  width: 22px;
  height: 3px;
  border-radius: 2px;
  background: var(--border-strong);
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
  padding: var(--sp-10);
  text-align: center;
  font-size: 13px;
  color: var(--text-tertiary);
}
@media (max-width: 768px) {
  .toolbar-aside {
    width: 100%;
    margin-left: 0;
    justify-content: space-between;
  }
  .episode-row {
    flex-wrap: wrap;
    gap: var(--sp-2);
  }
  .ep-index {
    width: auto;
  }
  .ep-main {
    flex-basis: calc(100% - 70px);
  }
  .ep-ops {
    width: 100%;
    padding-left: 54px;
  }
  .ep-ops :deep(.n-button) {
    flex: 1 1 auto;
  }
}
</style>
