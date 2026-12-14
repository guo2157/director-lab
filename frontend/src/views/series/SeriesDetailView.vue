<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { NButton, NSpin } from 'naive-ui'
import { getWorkspaceSummary } from '@/api/seriesV3'
import type { EpisodeWorkspaceItem, WorkspaceSummary } from '@/types/seriesV3'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { relativeTime } from '@/utils/time'

/**
 * 系列总览：只呈现四类信息
 * 1) 系列信息条  2) 下一步主操作  3) 剧集列表（两条独立状态）  4) 制作任务摘要
 *
 * 「下一步」由后端 workspace-summary 的 recommended_action 决定，前端只渲染，
 * 不复制一份自己的优先级规则（计划 §4.2）。
 */
const route = useRoute()
const router = useRouter()
const seriesId = computed(() => String(route.params.id ?? ''))

/** 轮询开关：分析 / 制作进行中才 5s 一次，避免空转 */
const pollInterval = ref<number | false>(false)

const query = useQuery<WorkspaceSummary>({
  queryKey: ['series-workspace', seriesId],
  queryFn: () => getWorkspaceSummary(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
  refetchInterval: computed(() => pollInterval.value),
})

/** 状态推进后重算轮询节奏（不能放进 refetchInterval 里读 query 自身，会 TDZ） */
watch(
  () => query.data.value,
  (d) => {
    if (!d) {
      pollInterval.value = false
      return
    }
    const running =
      (d.episode_counts.analysis_running ?? 0) + (d.episode_counts.production_running ?? 0)
    pollInterval.value = running > 0 ? 5000 : false
  },
  { immediate: true },
)

const data = computed(() => query.data.value)
const episodes = computed(() => data.value?.episodes ?? [])
const action = computed(() => data.value?.recommended_action)
const knowledge = computed(() => data.value?.knowledge)

const NARRATIVE_LABEL: Record<string, string> = {
  not_submitted: '未提交',
  received: '已收到剧本',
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

function statusKind(
  s: string,
): 'pending' | 'running' | 'succeeded' | 'failed' | 'generating' | 'locked' | 'stale' {
  if (s === 'failed' || s === 'knowledge_failed') return 'failed'
  if (s === 'analyzing' || s === 'knowledge_extracting') return 'running'
  if (s === 'confirmed' || s === 'knowledge_confirmed') return 'succeeded'
  if (s === 'stale' || s === 'knowledge_stale') return 'stale'
  if (s === 'analysis_review' || s === 'knowledge_review' || s === 'knowledge_provisional')
    return 'pending'
  return 'locked'
}

function productionKind(
  s: string,
): 'pending' | 'running' | 'succeeded' | 'failed' | 'locked' {
  if (s === 'failed') return 'failed'
  if (s === 'running' || s === 'queued') return 'running'
  if (s === 'completed') return 'succeeded'
  if (s === 'reviewing') return 'pending'
  return 'locked'
}

/** 主 CTA 的辅助说明：解释为什么推荐这一步 */
const hintForAction = computed(() => {
  const a = action.value
  if (!a) return ''
  switch (a.type) {
    case 'submit_script':
      return '粘贴你写好的本集剧本即可。世界观与人物会由系统从剧本中自动归纳，你确认后生效。'
    case 'review_episode_analysis':
      return '本集分析结果已就绪：制作解析、剧情事实、世界观/人物提案分别确认，互不影响。'
    case 'analyze_episode':
      return '剧本已保存，下一步分析本集：解析制作数据、检查剧情连续性、提取世界观与人物候选。'
    case 'confirm_episode_narrative':
      return '确认后本集剧情事实才会写入正式主线，后续集数才能据此检查连续性。'
    case 'retry_analysis':
      return '某个子任务失败不影响其他子任务的结果，可以只重试失败的那一项。'
    case 'start_production':
      return '剧情已确认，可以进入该集的解析、资产、分镜、视频、配音与合成。'
    default:
      return '当前没有待处理操作。'
  }
})

function runAction() {
  const a = action.value
  if (!a) return
  if (a.type === 'submit_script') {
    void router.push({ name: 'series-episode-submit', params: { id: seriesId.value } })
    return
  }
  if (a.episode_id) {
    void router.push({
      name: 'series-episode',
      params: { id: seriesId.value, episodeId: a.episode_id },
      query: { tab: a.type === 'start_production' ? 'production' : 'analysis' },
    })
  }
}

function openEpisode(ep: EpisodeWorkspaceItem) {
  void router.push({
    name: 'series-episode',
    params: { id: seriesId.value, episodeId: ep.episode_id },
  })
}

function goProject(ep: EpisodeWorkspaceItem) {
  if (!ep.project_id) {
    openEpisode(ep)
    return
  }
  void router.push({ name: 'script', params: { id: ep.project_id } })
}

function openAttention(item: { episode_id: string }) {
  void router.push({
    name: 'series-episode',
    params: { id: seriesId.value, episodeId: item.episode_id },
  })
}

/** 单集提示：只描述该集状态，不做全局判断 */
function episodeHint(ep: EpisodeWorkspaceItem): string {
  if (!ep.series_script_version_id) return '待提交剧本'
  if (ep.narrative_status === 'failed') return '分析失败，可重试'
  if (ep.narrative_status === 'analyzing') return '分析中'
  if (ep.pending_knowledge_proposals > 0)
    return `${ep.pending_knowledge_proposals} 条资料更新待审`
  if (ep.narrative_status === 'analysis_review') return '分析结果待审核'
  if (ep.narrative_status === 'received') return '已收到剧本，待分析'
  if (!ep.narrative_confirmed) return '待确认剧情'
  if (ep.production_status === 'not_started') return '可进入制作'
  if (ep.production_status === 'completed') return '制作已完成'
  return `制作${PRODUCTION_LABEL[ep.production_status] ?? ep.production_status}`
}

function goSubmit() {
  void router.push({ name: 'series-episode-submit', params: { id: seriesId.value } })
}
</script>

<template>
  <div class="series-detail-page">
    <n-spin :show="query.isFetching.value && !data">
      <div v-if="query.isError.value" class="state-box error">
        系列加载失败：{{ (query.error.value as any)?.message }}
        <n-button size="small" @click="query.refetch()">重试</n-button>
      </div>

      <template v-else-if="data">
        <!-- 1. 系列信息条 -->
        <header class="info-bar">
          <n-button
            text
            size="tiny"
            class="back-link"
            @click="router.push({ name: 'series-list' })"
          >
            ← 全部系列
          </n-button>
          <div class="info-row">
            <div class="info-main">
              <h1>{{ data.series_name }}</h1>
              <p class="desc">{{ data.description || '尚未整理简介' }}</p>
              <div class="meta">
                <span :class="data.series_status === 'active' ? 'is-active' : ''">
                  {{ data.series_status === 'active' ? '进行中' : '已归档' }}
                </span>
                <span v-if="data.genre">题材：{{ data.genre }}</span>
                <span v-if="data.style">风格：{{ data.style }}</span>
                <span>{{ episodes.length }} 集</span>
              </div>
            </div>
            <div class="info-side">
              <n-button
                secondary
                size="small"
                @click="router.push({ name: 'series-knowledge', params: { id: seriesId } })"
              >
                世界观与人物
                <span v-if="knowledge?.pending_proposals" class="badge">
                  {{ knowledge.pending_proposals }}
                </span>
              </n-button>
            </div>
          </div>
        </header>

        <!-- 2. 下一步主操作（全页唯一主 CTA） -->
        <section class="next-bar">
          <div class="next-text">
            <b class="next-label">下一步：{{ action?.label }}</b>
            <p class="next-hint">{{ hintForAction }}</p>
          </div>
          <n-button v-if="action && action.type !== 'none'" type="primary" @click="runAction">
            {{ action.label }}
          </n-button>
        </section>

        <!-- 待处理事项（可同时包含多集） -->
        <section v-if="data.attention_items.length" class="attention">
          <span class="attention-title">需要注意</span>
          <div class="attention-list">
            <button
              v-for="(item, i) in data.attention_items"
              :key="i"
              type="button"
              class="attention-item"
              :class="item.severity"
              @click="openAttention(item)"
            >
              {{ item.label }}
            </button>
          </div>
        </section>

        <!-- 3. 剧集列表：剧本状态与制作状态两条独立列 -->
        <section class="episodes">
          <div class="section-head">
            <h2>剧集</h2>
            <n-button size="small" secondary @click="goSubmit">
              提交第 {{ data.next_episode_number }} 集剧本
            </n-button>
          </div>

          <EmptyState
            v-if="episodes.length === 0"
            title="还没有剧集"
            description="提交第 1 集剧本后，系统会为这一集建立独立的生产项目并开始分析。"
            action-text="提交第 1 集剧本"
            @action="goSubmit"
          />

          <div v-else class="episode-list">
            <div class="episode-head-row" aria-hidden="true">
              <span class="col-no">集</span>
              <span class="col-main">标题 / 剧情</span>
              <span class="col-script">剧本与剧情</span>
              <span class="col-production">视频制作</span>
              <span class="col-action" />
            </div>
            <div v-for="ep in episodes" :key="ep.episode_id" class="episode-row">
              <span class="col-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
              <div class="col-main">
                <button type="button" class="ep-name" @click="openEpisode(ep)">
                  {{ ep.title || `第 ${ep.episode_number} 集` }}
                </button>
                <span class="ep-hint">{{ episodeHint(ep) }}</span>
              </div>
              <div class="col-script">
                <StatusTag
                  :status="statusKind(ep.narrative_status)"
                  :label="NARRATIVE_LABEL[ep.narrative_status] ?? ep.narrative_status"
                />
                <StatusTag
                  :status="statusKind(ep.knowledge_status)"
                  :label="`资料：${KNOWLEDGE_LABEL[ep.knowledge_status] ?? ep.knowledge_status}`"
                />
              </div>
              <div class="col-production">
                <StatusTag
                  :status="productionKind(ep.production_status)"
                  :label="PRODUCTION_LABEL[ep.production_status] ?? ep.production_status"
                />
              </div>
              <div class="col-action">
                <n-button size="small" secondary @click="openEpisode(ep)">打开</n-button>
                <n-button
                  v-if="ep.project_id && ep.narrative_confirmed"
                  size="small"
                  quaternary
                  @click="goProject(ep)"
                >
                  制作
                </n-button>
              </div>
            </div>
          </div>
        </section>

        <!-- 4. 制作任务摘要（不混入剧情进度） -->
        <section v-if="data.active_production_jobs.length" class="production-summary">
          <div class="section-head">
            <h2>制作任务</h2>
            <span class="section-note">制作状态与剧情确认互相独立</span>
          </div>
          <div class="job-list">
            <button
              v-for="job in data.active_production_jobs"
              :key="job.episode_id"
              type="button"
              class="job-row"
              @click="
                router.push({
                  name: 'series-episode',
                  params: { id: seriesId, episodeId: job.episode_id },
                  query: { tab: 'production' },
                })
              "
            >
              <span>第 {{ job.episode_number }} 集</span>
              <StatusTag
                :status="productionKind(job.production_status)"
                :label="PRODUCTION_LABEL[job.production_status] ?? job.production_status"
              />
            </button>
          </div>
        </section>

        <footer class="foot">最近更新 {{ relativeTime(data.updated_at) }}</footer>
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

/* 1. 信息条 */
.back-link {
  margin-bottom: var(--sp-2);
  color: var(--text-tertiary);
}
.back-link:hover {
  color: var(--brand-hover);
}
.info-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-5);
  flex-wrap: wrap;
}
.info-main {
  flex: 1 1 420px;
  min-width: 0;
}
.info-main h1 {
  margin: 0;
  font-family: var(--font-display);
  font-size: 30px;
  font-weight: 600;
  line-height: 1.2;
  letter-spacing: -0.01em;
  color: var(--text-primary);
}
.desc {
  margin: var(--sp-2) 0 0;
  max-width: 62ch;
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-secondary);
}
.meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-top: var(--sp-3);
  font-size: 12px;
  color: var(--text-tertiary);
}
.meta > span + span {
  padding-left: var(--sp-3);
  border-left: 1px solid var(--border-subtle);
}
.meta .is-active {
  color: var(--state-success);
}
.badge {
  display: inline-block;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--text-on-brand);
  background: var(--state-warning);
}

/* 2. 下一步：全页唯一强调块 */
.next-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-5);
  margin-top: var(--sp-5);
  padding: var(--sp-4) var(--sp-5);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--brand-primary);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.next-text {
  min-width: 0;
}
.next-label {
  display: block;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.next-hint {
  margin: 4px 0 0;
  max-width: 62ch;
  font-size: 12px;
  line-height: 1.65;
  color: var(--text-tertiary);
}

/* 待处理事项 */
.attention {
  display: flex;
  align-items: baseline;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-top: var(--sp-3);
}
.attention-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.attention-list {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.attention-item {
  padding: 3px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: none;
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
}
.attention-item:hover {
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.attention-item.error {
  border-color: var(--danger-line);
  color: var(--danger-text);
}
.attention-item.warning {
  border-color: var(--warning-line);
  color: var(--state-warning);
}

/* 3. 剧集列表 */
.episodes {
  margin-top: var(--sp-6);
}
.section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-bottom: var(--sp-2);
}
.section-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.section-note {
  font-size: 12px;
  color: var(--text-tertiary);
}
.episode-list {
  border-top: 1px solid var(--border-strong);
}
.episode-head-row,
.episode-row {
  display: grid;
  grid-template-columns: 44px minmax(0, 2fr) minmax(0, 1.4fr) minmax(0, 0.9fr) auto;
  align-items: center;
  gap: var(--sp-4);
}
.episode-head-row {
  padding: var(--sp-2) 0;
  border-bottom: 1px solid var(--border-subtle);
  font-size: 11px;
  color: var(--text-tertiary);
}
.episode-row {
  padding: var(--sp-3) 0;
  border-bottom: 1px solid var(--border-subtle);
  transition: background var(--transition-fast);
}
.episode-row:hover {
  background: var(--overlay-hover);
}
.col-no {
  font-family: var(--font-mono);
  font-size: 13px;
  color: var(--text-tertiary);
}
.col-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.ep-name {
  padding: 0;
  border: none;
  background: none;
  text-align: left;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
  cursor: pointer;
}
.ep-name:hover {
  color: var(--brand-hover);
}
.ep-hint {
  font-size: 12px;
  color: var(--text-tertiary);
}
.col-script,
.col-production {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.col-action {
  display: flex;
  gap: 6px;
  justify-self: end;
}

/* 4. 制作任务摘要 */
.production-summary {
  margin-top: var(--sp-6);
}
.job-list {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.job-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-panel);
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
}
.job-row:hover {
  border-color: var(--border-strong);
}

.foot {
  margin-top: var(--sp-8);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
  font-size: 11px;
  color: var(--text-tertiary);
}
.state-box {
  padding: var(--sp-10);
  text-align: center;
  color: var(--text-secondary);
}
.state-box.error {
  color: var(--danger-text);
}

@media (max-width: 1100px) {
  .episode-head-row,
  .episode-row {
    grid-template-columns: 40px minmax(0, 2fr) minmax(0, 1.6fr) auto;
  }
  .col-production {
    display: none;
  }
}
@media (max-width: 768px) {
  .series-detail-page {
    padding: var(--sp-4) var(--sp-4) var(--sp-12);
  }
  .info-main h1 {
    font-size: 24px;
  }
  .next-bar {
    flex-direction: column;
    align-items: stretch;
  }
  .next-bar :deep(.n-button) {
    width: 100%;
  }
  .episode-head-row {
    display: none;
  }
  .episode-row {
    grid-template-columns: 32px minmax(0, 1fr);
    grid-template-areas:
      'no main'
      'no status'
      'no action';
    row-gap: var(--sp-2);
  }
  .col-no {
    grid-area: no;
    align-self: start;
  }
  .col-main {
    grid-area: main;
  }
  .col-script {
    grid-area: status;
  }
  .col-action {
    grid-area: action;
    justify-self: start;
  }
}
@media (max-width: 480px) {
  .meta > span + span {
    padding-left: 0;
    border-left: none;
  }
}
</style>
