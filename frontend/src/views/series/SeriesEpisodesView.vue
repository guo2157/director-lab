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
 * 只读 workspace-summary 的真实状态，不在前端推导业务阶段。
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

type FilterKey = 'all' | 'unsubmitted' | 'to_analyze' | 'to_review' | 'producing' | 'done'
const activeFilter = ref<FilterKey>('all')

const NARRATIVE_LABEL: Record<string, string> = {
  not_submitted: '未提交',
  received: '待分析',
  analyzing: '分析中',
  analysis_review: '待审核',
  confirmed: '已确认',
  failed: '分析失败',
  stale: '已过期',
}
const KNOWLEDGE_LABEL: Record<string, string> = {
  knowledge_not_started: '未提取',
  knowledge_extracting: '提取中',
  knowledge_review: '待审核',
  knowledge_provisional: '临时待审',
  knowledge_confirmed: '已确认',
  knowledge_failed: '提取失败',
  knowledge_stale: '需重算',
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

function narrativeKind(s: string): 'pending' | 'running' | 'succeeded' | 'failed' | 'locked' | 'stale' {
  if (s === 'failed') return 'failed'
  if (s === 'analyzing') return 'running'
  if (s === 'confirmed') return 'succeeded'
  if (s === 'stale') return 'stale'
  if (s === 'analysis_review') return 'pending'
  return 'locked'
}
function knowledgeKind(s: string): 'pending' | 'running' | 'succeeded' | 'failed' | 'locked' | 'stale' {
  if (s === 'knowledge_failed') return 'failed'
  if (s === 'knowledge_extracting') return 'running'
  if (s === 'knowledge_confirmed') return 'succeeded'
  if (s === 'knowledge_stale') return 'stale'
  if (s === 'knowledge_review' || s === 'knowledge_provisional') return 'pending'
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
    case 'to_analyze':
      return hasScript && (ep.narrative_status === 'received' || ep.narrative_status === 'stale')
    case 'to_review':
      return (
        ep.narrative_status === 'analysis_review' ||
        ep.pending_knowledge_proposals > 0 ||
        (ep.pending_asset_proposals ?? 0) > 0
      )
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
      key: 'to_analyze' as FilterKey,
      label: '待分析',
      count: all.filter((e) => matchFilter(e, 'to_analyze')).length,
    },
    {
      key: 'to_review' as FilterKey,
      label: '待确认',
      count: all.filter((e) => matchFilter(e, 'to_review')).length,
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
  void router.push({
    name: 'series-episode',
    params: { id: props.seriesId, episodeId: ep.episode_id },
  })
}

/** 每集最值得做的下一步：按钮文案直接告诉用户要做什么 */
function nextAction(ep: EpisodeWorkspaceItem): { label: string; to: 'submit' | 'workspace' | 'project' } {
  if (!ep.series_script_version_id) return { label: '提交本集剧本', to: 'submit' }
  if (ep.narrative_status === 'failed') return { label: '重试分析', to: 'workspace' }
  if (ep.narrative_status === 'received' || ep.narrative_status === 'stale')
    return { label: '去分析', to: 'workspace' }
  if (
    ep.narrative_status === 'analysis_review' ||
    ep.pending_knowledge_proposals > 0 ||
    (ep.pending_asset_proposals ?? 0) > 0
  )
    return { label: '去审核', to: 'workspace' }
  if (['queued', 'running', 'reviewing'].includes(ep.production_status))
    return { label: '继续制作', to: 'project' }
  if (ep.production_status === 'completed') return { label: '查看制作', to: 'project' }
  if (ep.narrative_confirmed && ep.project_id) return { label: '开始制作', to: 'project' }
  return { label: '打开工作区', to: 'workspace' }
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
  if (action.to === 'project' && ep.project_id) {
    void router.push({ name: 'script', params: { id: ep.project_id } })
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

function episodeScore(ep: EpisodeWorkspaceItem): { done: number; total: number } {
  const checks = [
    Boolean(ep.series_script_version_id),
    ep.narrative_confirmed,
    ep.knowledge_confirmed,
    ep.production_status === 'completed',
  ]
  return { done: checks.filter(Boolean).length, total: checks.length }
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="episodes">
    <n-spin :show="query.isFetching.value && !data">
      <div class="episodes-head">
        <div>
          <h2 class="block-title">剧集</h2>
          <p class="block-sub">
            每集独立推进：剧本提交 → 分析 → 确认 → 制作。前一集还在制作，不影响下一集提交与分析。
          </p>
        </div>
        <n-button type="primary" @click="submitNext">提交第 {{ nextNumber }} 集剧本</n-button>
      </div>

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

      <EmptyState
        v-if="!episodes.length"
        title="还没有提交任何一集"
        description="从第 1 集开始：把你写好的剧本正文粘贴进来，系统只做分析与制作整理，不改写你的内容。"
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
              <span v-if="(ep.pending_asset_proposals ?? 0) > 0" class="ep-tag warning">
                资产匹配待审 {{ ep.pending_asset_proposals }}
              </span>
              <span v-if="ep.pending_knowledge_proposals > 0" class="ep-tag warning">
                资料更新待审 {{ ep.pending_knowledge_proposals }}
              </span>
            </div>
            <div class="ep-status-row">
              <StatusTag
                :status="ep.series_script_version_id ? 'succeeded' : 'locked'"
                :label="ep.series_script_version_id ? '剧本已提交' : '剧本未提交'"
              />
              <StatusTag
                :status="narrativeKind(ep.narrative_status)"
                :label="`剧情：${NARRATIVE_LABEL[ep.narrative_status] ?? ep.narrative_status}`"
              />
              <StatusTag
                :status="knowledgeKind(ep.knowledge_status)"
                :label="`资料：${KNOWLEDGE_LABEL[ep.knowledge_status] ?? ep.knowledge_status}`"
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
              v-if="ep.narrative_confirmed && ep.project_id && nextAction(ep).to !== 'project'"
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
.episodes-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.block-title {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  color: var(--text-primary);
}
.block-sub {
  margin: var(--sp-2) 0 0;
  max-width: 66ch;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.filter-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin: var(--sp-4) 0;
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
.ep-tag.warning {
  color: var(--state-warning);
  background: var(--warning-soft);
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
