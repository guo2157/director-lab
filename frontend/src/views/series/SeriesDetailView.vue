<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import {
  NButton,
  NCard,
  NEmpty,
  NSpin,
  NTabPane,
  NTabs,
  NTag,
  NTimeline,
  NTimelineItem,
} from 'naive-ui'
import {
  getContinuityOverview,
  getSeries,
  getSeriesBible,
  listEpisodes,
  listPlotThreads,
  listSeriesAssets,
  listStoryEvents,
} from '@/api/series'
import { useSeriesNextAction } from '@/composables/useSeriesNextAction'
import BibleCard from '@/components/series/BibleCard.vue'
import type { BibleV2, SeriesEpisode } from '@/types/series'

const route = useRoute()
const router = useRouter()
const seriesId = computed(() => String(route.params.id ?? ''))

const seriesQuery = useQuery({
  queryKey: ['series-detail', seriesId],
  queryFn: () => getSeries(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})
const episodesQuery = useQuery({
  queryKey: ['series-episodes', seriesId],
  queryFn: () => listEpisodes(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})
const bibleQuery = useQuery({
  queryKey: ['series-bible', seriesId],
  queryFn: () => getSeriesBible(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})
const continuityQuery = useQuery({
  queryKey: ['series-continuity', seriesId],
  queryFn: () => getContinuityOverview(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})
const threadsQuery = useQuery({
  queryKey: ['series-threads', seriesId],
  queryFn: () => listPlotThreads(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})
const eventsQuery = useQuery({
  queryKey: ['series-events', seriesId],
  queryFn: () => listStoryEvents(seriesId.value, { limit: 100 }),
  enabled: computed(() => Boolean(seriesId.value)),
})
const assetsQuery = useQuery({
  queryKey: ['series-assets', seriesId],
  queryFn: () => listSeriesAssets(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const { action, isLoading: actionLoading, go } = useSeriesNextAction(seriesId)

const series = computed(() => seriesQuery.data.value)
const episodes = computed(() => episodesQuery.data.value?.items ?? [])
const bible = computed(() => bibleQuery.data.value)
const continuity = computed(() => continuityQuery.data.value)
const threads = computed(() => threadsQuery.data.value ?? [])
const events = computed(() => eventsQuery.data.value ?? [])
const assets = computed(() => assetsQuery.data.value ?? [])

const bibleContent = computed<BibleV2 | null>(() => {
  const raw = bible.value?.content
  if (!raw) return null
  return raw as unknown as BibleV2
})

const SCRIPT_STATUS_LABEL: Record<string, string> = {
  draft: '草稿',
  analyzing: '生成中',
  awaiting_review: '待审核',
  confirmed: '已确认',
  superseded: '已被替代',
  rejected: '已退回',
  needs_review: '需复核',
}
const PRODUCTION_STATUS_LABEL: Record<string, string> = {
  not_started: '未开始制作',
  queued: '排队中',
  running: '制作中',
  reviewing: '待审核',
  completed: '已完成',
  failed: '制作失败',
  cancelled: '已取消',
}

type InlineAction = { label: string; kind: 'progress' | 'review' | 'recheck' | 'produce' | 'view' }

function inlineAction(ep: SeriesEpisode): InlineAction {
  if (ep.script_status === 'needs_review') return { label: '复核', kind: 'recheck' }
  if (ep.script_status === 'analyzing' || ep.script_status === 'draft' && !ep.script_current_version_id) {
    return { label: '查看进度', kind: 'progress' }
  }
  if (ep.script_status === 'awaiting_review' || ep.script_status === 'draft' || ep.script_status === 'rejected') {
    return { label: '审核', kind: 'review' }
  }
  if (ep.script_status === 'confirmed') {
    return ep.production_status === 'not_started'
      ? { label: '进入制作', kind: 'produce' }
      : { label: '查看制作', kind: 'view' }
  }
  return { label: '查看', kind: 'review' }
}

const progressLine = computed(() => {
  const confirmed = episodes.value.filter((ep) => ep.script_status === 'confirmed').length
  const pending = episodes.value.find(
    (ep) => ep.script_current_version_id && ['draft', 'awaiting_review', 'rejected'].includes(ep.script_status),
  )
  const needsReview = episodes.value.filter((ep) => ep.script_status === 'needs_review').length
  const parts = [`已确认 ${confirmed} 集`]
  if (pending) parts.push(`第 ${pending.episode_number} 集待审核`)
  if (needsReview) parts.push(`${needsReview} 集需复核`)
  const risks = action.value?.risks?.length ?? 0
  if (risks) parts.push(`${risks} 处已知风险`)
  return parts.join(' · ')
})

function goEpisode(ep: SeriesEpisode) {
  void router.push({
    name: 'series-episode',
    params: { id: seriesId.value, number: String(ep.episode_number) },
  })
}

function onInline(ep: SeriesEpisode, event: MouseEvent) {
  event.stopPropagation()
  const target = inlineAction(ep)
  if (target.kind === 'produce' && ep.project_id) {
    void router.push({ name: 'script', params: { id: ep.project_id } })
    return
  }
  goEpisode(ep)
}

function reviseEpisode(ep: SeriesEpisode, event: MouseEvent) {
  event.stopPropagation()
  void router.push({
    name: 'series-episode',
    params: { id: seriesId.value, number: String(ep.episode_number) },
    query: { revise: '1' },
  })
}

function goSetup() {
  void router.push({ name: 'series-setup', params: { id: seriesId.value } })
}

function goList() {
  void router.push({ name: 'series-list' })
}
</script>

<template>
  <div class="series-detail-page">
    <n-spin :show="seriesQuery.isFetching.value">
      <div v-if="seriesQuery.isError.value" class="state-box error">
        系列加载失败：{{ (seriesQuery.error.value as any)?.message }}
        <n-button size="small" @click="seriesQuery.refetch()">重试</n-button>
      </div>

      <template v-else-if="series">
        <header class="detail-head">
          <div class="head-main">
            <n-button text size="tiny" class="back-link" @click="goList">← 全部系列</n-button>
            <h1>{{ series.name }}</h1>
            <p class="progress">{{ progressLine }}</p>
            <div class="meta">
              <n-tag size="small" :type="series.status === 'active' ? 'success' : 'default'">
                {{ series.status === 'active' ? '进行中' : '已归档' }}
              </n-tag>
              <n-tag v-if="series.genre" size="small">{{ series.genre }}</n-tag>
              <n-tag v-if="series.style" size="small">{{ series.style }}</n-tag>
              <span class="ratio">{{ series.aspect_ratio }}</span>
            </div>
          </div>
          <n-button
            type="primary"
            size="large"
            :loading="actionLoading"
            :disabled="!action || action.action === 'archived'"
            @click="go"
          >
            {{ action?.label || '下一步' }}
          </n-button>
        </header>

        <section class="episode-section">
          <div class="section-head">
            <h2>剧集</h2>
            <span class="hint">点行进入单集页；行内只保留一个主操作。</span>
          </div>
          <n-empty
            v-if="!episodes.length"
            description="还没有剧集：先确认故事设定，再创作第 1 集"
          />
          <div v-else class="episode-list">
            <div
              v-for="ep in episodes"
              :key="ep.id"
              class="episode-row"
              @click="goEpisode(ep)"
            >
              <span class="ep-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
              <div class="ep-main">
                <div class="ep-title">
                  <span class="ep-name">{{ ep.title || `第 ${ep.episode_number} 集` }}</span>
                  <n-tag
                    size="tiny"
                    :type="ep.script_status === 'confirmed' ? 'success' : ep.script_status === 'needs_review' ? 'error' : 'warning'"
                  >
                    {{ SCRIPT_STATUS_LABEL[ep.script_status] ?? ep.script_status }}
                  </n-tag>
                  <n-tag size="tiny">{{ PRODUCTION_STATUS_LABEL[ep.production_status] ?? ep.production_status }}</n-tag>
                </div>
                <p class="ep-synopsis">{{ ep.synopsis || '（暂无梗概）' }}</p>
              </div>
              <div class="ep-actions" @click.stop>
                <n-button size="small" type="primary" ghost @click="onInline(ep, $event)">
                  {{ inlineAction(ep).label }}
                </n-button>
                <n-button
                  v-if="ep.script_status === 'confirmed'"
                  size="small"
                  quaternary
                  @click="reviseEpisode(ep, $event)"
                >修订本集</n-button>
              </div>
            </div>
          </div>
        </section>

        <n-tabs type="line" animated>
          <n-tab-pane name="bible" tab="设定">
            <div class="bible-head">
              <span class="hint">当前设定 v{{ bible?.version ?? 0 }}，已确认的设定是创作依据</span>
              <n-button size="small" @click="goSetup">修改设定</n-button>
            </div>
            <BibleCard
              v-if="bibleContent"
              :bible="bibleContent"
              :style-config="null"
              :style-options="null"
              :episode-spec="series.episode_spec"
              :aspect-ratio="series.aspect_ratio"
            />
            <p class="hint">修改设定会生成新草稿，确认后才影响后续创作；已确认剧本不会被自动改写。</p>
          </n-tab-pane>

          <n-tab-pane name="threads" tab="剧情线">
            <n-empty v-if="threads.length === 0" description="暂无剧情线" />
            <div v-else class="thread-list">
              <n-card v-for="t in threads" :key="t.id" size="small" class="thread-card">
                <div class="thread-head">
                  <b>{{ t.title }}</b>
                  <n-tag size="small" :type="t.status === 'resolved' ? 'success' : 'warning'">{{ t.status }}</n-tag>
                </div>
                <p class="hint">{{ t.description || '暂无描述' }}</p>
                <p v-if="t.resolution_condition" class="hint">解决条件：{{ t.resolution_condition }}</p>
              </n-card>
            </div>
          </n-tab-pane>

          <n-tab-pane name="assets" tab="共享资产">
            <n-empty v-if="assets.length === 0" description="还没有登记系列共享资产" />
            <div v-else class="asset-list">
              <n-card v-for="a in assets" :key="a.id" size="small" class="asset-card">
                <div class="asset-head">
                  <b>{{ a.asset_name }}</b>
                  <n-tag size="small">{{ a.asset_type }}</n-tag>
                </div>
                <p class="hint">当前版本 v{{ a.current_version }}</p>
              </n-card>
            </div>
          </n-tab-pane>

          <n-tab-pane name="continuity" tab="连续性">
            <n-card size="small" title="剧情状态概览">
              <div class="cont-row">
                <span>状态版本 v{{ continuity?.state_version ?? series.state_version }}</span>
                <span>已确认事件 {{ continuity?.confirmed_event_count ?? 0 }}</span>
                <span>未解决剧情线 {{ continuity?.open_plot_thread_count ?? 0 }}</span>
                <span>存在冲突的剧集 {{ continuity?.episodes_with_conflict ?? 0 }}</span>
              </div>
              <p class="hint">
                最新快照：
                {{ continuity?.latest_snapshot ? 'v' + continuity.latest_snapshot.version : '暂无（尚未确认任何剧本）' }}
              </p>
            </n-card>
            <n-card size="small" title="已确认剧情事件" class="mt12">
              <n-empty v-if="events.length === 0" description="暂无已确认事件，确认第一集剧本后会写入" />
              <n-timeline v-else>
                <n-timeline-item
                  v-for="ev in events"
                  :key="ev.id"
                  :title="ev.title"
                  :content="ev.description || ''"
                  :type="ev.fact_status === 'confirmed' ? 'success' : 'warning'"
                >
                  <template #footer>
                    <span class="ev-meta">{{ ev.event_type }} · {{ ev.fact_status }}</span>
                  </template>
                </n-timeline-item>
              </n-timeline>
            </n-card>
          </n-tab-pane>
        </n-tabs>
      </template>
    </n-spin>
  </div>
</template>

<style scoped>
.series-detail-page {
  max-width: var(--page-max);
  margin: 0 auto;
  padding: var(--sp-6) var(--sp-8) var(--sp-16);
}
.detail-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--sp-6);
  flex-wrap: wrap;
}
.head-main {
  flex: 1 1 420px;
  min-width: 0;
}
.back-link {
  margin-bottom: var(--sp-2);
  color: var(--text-tertiary);
}
.back-link:hover {
  color: var(--brand-hover);
}
.detail-head h1 {
  margin: 0;
  font-family: var(--font-display);
  font-size: 32px;
  font-weight: 600;
  line-height: 1.2;
  letter-spacing: -0.01em;
  color: var(--text-primary);
}
.progress {
  margin: var(--sp-2) 0 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.ratio {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.episode-section {
  margin: var(--sp-6) 0;
}
.section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-3);
  padding-bottom: var(--sp-2);
  border-bottom: 1px solid var(--border-subtle);
}
.section-head h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-primary);
}
.hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.episode-list {
  border-top: 1px solid var(--border-subtle);
  margin-top: var(--sp-2);
}
.episode-row {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  padding: var(--sp-3) var(--sp-2) var(--sp-3) 0;
  border-bottom: 1px solid var(--border-subtle);
  cursor: pointer;
  transition: background var(--transition-fast);
}
.episode-row:hover {
  background: var(--overlay-hover);
}
.ep-no {
  flex: 0 0 44px;
  padding-left: var(--sp-3);
  border-left: 2px solid transparent;
  font-family: var(--font-mono);
  font-size: 13px;
  color: var(--text-tertiary);
}
.episode-row:hover .ep-no {
  border-left-color: var(--brand-primary);
  color: var(--brand-hover);
}
.ep-main {
  flex: 1 1 260px;
  min-width: 0;
}
.ep-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.ep-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.ep-synopsis {
  display: -webkit-box;
  margin: 4px 0 0;
  overflow: hidden;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-tertiary);
}
.ep-actions {
  display: flex;
  gap: 6px;
  margin-left: auto;
}
.bible-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-3);
}
.thread-list,
.asset-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: var(--sp-3);
}
.thread-head,
.asset-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--sp-2);
}
.cont-row {
  display: flex;
  gap: var(--sp-5);
  flex-wrap: wrap;
  font-size: 13px;
  color: var(--text-secondary);
}
.mt12 {
  margin-top: var(--sp-3);
}
.ev-meta {
  font-size: 12px;
  color: var(--text-tertiary);
}
.state-box {
  padding: var(--sp-10);
  text-align: center;
  color: var(--text-secondary);
}
.state-box.error {
  color: var(--danger);
}
@media (max-width: 768px) {
  .series-detail-page {
    padding: var(--sp-4) var(--sp-4) var(--sp-12);
  }
  .detail-head h1 {
    font-size: 26px;
  }
  .ep-actions {
    margin-left: 0;
  }
}
</style>
