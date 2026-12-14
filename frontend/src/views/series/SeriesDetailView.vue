<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { NButton, NSpin } from 'naive-ui'
import { getWorkspaceSummary } from '@/api/seriesV3'
import type { EpisodeWorkspaceItem, WorkspaceSummary } from '@/types/seriesV3'
import SeriesShell from '@/components/series/SeriesShell.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'

/**
 * 系列总览：先给「下一步」，再给剧集轨道与侧栏摘要。
 *
 * 纪律不变：
 * - 下一步由后端 recommended_action 决定，前端只渲染；
 * - 剧集卡片同时展示「剧本 / 剧情 / 资料 / 制作」四条独立状态，不合并成一个总进度；
 * - 生产状态只出现在制作芯片与侧栏，不参与「能否提交下一集」的判断。
 */
const route = useRoute()
const router = useRouter()
const seriesId = computed(() => String(route.params.id ?? ''))

/** 分析 / 制作进行中时 5s 轮询，避免空转 */
const pollInterval = ref<number | false>(false)

const query = useQuery<WorkspaceSummary>({
  queryKey: ['series-workspace', seriesId],
  queryFn: () => getWorkspaceSummary(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
  refetchInterval: computed(() => pollInterval.value),
})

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
const nextNumber = computed(() => data.value?.next_episode_number ?? episodes.value.length + 1)
const knowledge = computed(() => data.value?.knowledge)
const sharedAssets = computed(() => data.value?.shared_asset_counts)

/** 首屏最多展示的剧集数：超出后引导去剧集页，避免总览变成长列表 */
const TRACK_LIMIT = 6
const trackEpisodes = computed(() => episodes.value.slice(0, TRACK_LIMIT))
const hiddenCount = computed(() => Math.max(0, episodes.value.length - TRACK_LIMIT))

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

/** 下一步标题：用一句人话说明处境，按钮仍用后端给的明确动作名 */
const nextTitle = computed(() => {
  const a = action.value
  if (!a || a.type === 'none') return '当前没有待处理操作'
  const no = a.episode_number
  switch (a.type) {
    case 'submit_script':
      return `第 ${nextNumber.value} 集还差一个剧本`
    case 'analyze_episode':
      return `第 ${no} 集剧本已保存，等待分析`
    case 'review_episode_analysis':
      return `第 ${no} 集分析结果等你审核`
    case 'confirm_episode_narrative':
      return `第 ${no} 集剧情事实待确认`
    case 'retry_analysis':
      return `第 ${no} 集有分析子任务失败`
    case 'start_production':
      return `第 ${no} 集可以开始制作了`
    default:
      return a.label
  }
})

const nextKind = computed(() => {
  const t = action.value?.type
  if (t === 'retry_analysis') return 'is-retry'
  if (t === 'review_episode_analysis' || t === 'confirm_episode_narrative') return 'is-review'
  if (t === 'start_production') return 'is-production'
  return ''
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

function submitNext() {
  void router.push({ name: 'series-episode-submit', params: { id: seriesId.value } })
}

function goEpisodes() {
  void router.push({ name: 'series-episodes', params: { id: seriesId.value } })
}

function goKnowledge() {
  void router.push({ name: 'series-knowledge', params: { id: seriesId.value } })
}

function goAssets() {
  void router.push({ name: 'series-assets', params: { id: seriesId.value } })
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
  <SeriesShell :series-id="seriesId" active="overview">
    <n-spin :show="query.isFetching.value && !data">
      <div v-if="query.isError.value" class="state-box error">
        连续集加载失败：{{ (query.error.value as any)?.message }}
        <n-button size="small" @click="query.refetch()">重试</n-button>
      </div>

      <template v-else-if="data">
        <!-- 下一步：整页唯一主操作 -->
        <section class="next-panel" :class="nextKind">
          <div class="next-main">
            <span class="next-eyebrow">下一步</span>
            <h2 class="next-title">{{ nextTitle }}</h2>
            <p class="next-desc">{{ hintForAction }}</p>
          </div>
          <div class="next-side">
            <n-button
              v-if="action && action.type !== 'none'"
              type="primary"
              size="large"
              @click="runAction"
            >
              {{ action.label }}
            </n-button>
          </div>
        </section>

        <div class="overview-grid">
          <div class="overview-main">
            <!-- 剧集轨道 -->
            <section class="block">
              <header class="section-head">
                <div>
                  <h2 class="block-title">剧集</h2>
                  <p class="block-sub">
                    剧本、剧情确认与视频制作是三条独立进度；任一集制作未完成都不影响下一集提交。
                  </p>
                </div>
                <button type="button" class="text-link" @click="goEpisodes">
                  全部 {{ episodes.length }} 集 →
                </button>
              </header>

              <EmptyState
                v-if="!episodes.length"
                compact
                title="还没有剧集"
                description="从第 1 集开始：粘贴你写好的剧本，系统会分析出角色、场景、道具与剧情事实，你确认后进入制作。"
                action-text="提交第 1 集剧本"
                @action="submitNext"
              />

              <ul v-else class="ep-track">
                <li
                  v-for="(ep, idx) in trackEpisodes"
                  :key="ep.episode_id"
                  class="ep-card"
                  :style="{ animationDelay: `${idx * 40}ms` }"
                >
                  <button type="button" class="ep-hit" @click="openEpisode(ep)">
                    <span class="ep-head">
                      <span class="ep-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
                      <span class="ep-title">{{ ep.title || `第 ${ep.episode_number} 集` }}</span>
                    </span>
                    <span class="ep-tags">
                      <span v-if="!ep.series_script_version_id" class="ep-tag muted">待提交剧本</span>
                      <span v-if="(ep.pending_asset_proposals ?? 0) > 0" class="ep-tag warning">
                        资产待审 {{ ep.pending_asset_proposals }}
                      </span>
                      <span v-if="ep.pending_knowledge_proposals > 0" class="ep-tag warning">
                        资料待审 {{ ep.pending_knowledge_proposals }}
                      </span>
                    </span>
                    <span class="ep-statuses">
                      <span class="ep-status">
                        <span class="ep-status-label">剧本</span>
                        <StatusTag
                          :status="ep.series_script_version_id ? 'succeeded' : 'locked'"
                          :label="ep.series_script_version_id ? '已提交' : '未提交'"
                        />
                      </span>
                      <span class="ep-status">
                        <span class="ep-status-label">剧情</span>
                        <StatusTag
                          :status="narrativeKind(ep.narrative_status)"
                          :label="NARRATIVE_LABEL[ep.narrative_status] ?? ep.narrative_status"
                        />
                      </span>
                      <span class="ep-status">
                        <span class="ep-status-label">资料</span>
                        <StatusTag
                          :status="knowledgeKind(ep.knowledge_status)"
                          :label="KNOWLEDGE_LABEL[ep.knowledge_status] ?? ep.knowledge_status"
                        />
                      </span>
                      <span class="ep-status">
                        <span class="ep-status-label">制作</span>
                        <StatusTag
                          :status="productionKind(ep.production_status)"
                          :label="PRODUCTION_LABEL[ep.production_status] ?? ep.production_status"
                        />
                      </span>
                    </span>
                    <span class="ep-meter" aria-hidden="true">
                      <i
                        v-for="i in episodeScore(ep).total"
                        :key="i"
                        :class="{ 'is-done': i <= episodeScore(ep).done }"
                      />
                    </span>
                  </button>
                  <div class="ep-actions">
                    <n-button
                      v-if="ep.narrative_confirmed && ep.project_id"
                      size="tiny"
                      quaternary
                      @click.stop="goProject(ep)"
                    >
                      项目工作台
                    </n-button>
                  </div>
                </li>

                <li class="ep-card is-new">
                  <button type="button" class="ep-hit new-hit" @click="submitNext">
                    <span class="new-plus" aria-hidden="true">＋</span>
                    <span class="new-label">提交第 {{ nextNumber }} 集剧本</span>
                  </button>
                </li>
              </ul>

              <p v-if="hiddenCount" class="track-more">
                还有 {{ hiddenCount }} 集未在此展示，<button type="button" class="text-link" @click="goEpisodes">
                  查看全部剧集
                </button>
              </p>
            </section>
          </div>

          <aside class="overview-side">
            <!-- 待办 -->
            <section class="side-block">
              <h2 class="side-title">待处理</h2>
              <ul v-if="data.attention_items.length" class="attention-list">
                <li v-for="(item, i) in data.attention_items" :key="i">
                  <button
                    type="button"
                    class="attention-item"
                    :class="item.severity"
                    @click="openAttention(item)"
                  >
                    <span class="attention-dot" aria-hidden="true" />
                    {{ item.label }}
                  </button>
                </li>
              </ul>
              <p v-else class="side-empty">当前没有需要注意的事项。</p>
            </section>

            <!-- 世界观与人物 -->
            <section class="side-block">
              <header class="side-head">
                <h2 class="side-title">世界观与人物</h2>
                <button type="button" class="text-link" @click="goKnowledge">查看</button>
              </header>
              <p class="side-summary">
                资料 v{{ knowledge?.bible_version ?? 0 }} ·
                {{ knowledge?.status ?? '未建立' }}
              </p>
              <p class="side-meta">
                {{ knowledge?.character_count ?? 0 }} 位主要人物 ·
                {{ knowledge?.worldbuilding_dimensions ?? 0 }} 个世界观维度
              </p>
              <div v-if="knowledge?.character_names?.length" class="name-chips">
                <span v-for="n in knowledge.character_names" :key="n" class="name-chip">{{ n }}</span>
              </div>
              <p v-if="knowledge?.pending_proposals" class="side-pending">
                {{ knowledge.pending_proposals }} 条更新待审核
              </p>
            </section>

            <!-- 公共资产 -->
            <section class="side-block">
              <header class="side-head">
                <h2 class="side-title">公共资产</h2>
                <button type="button" class="text-link" @click="goAssets">查看</button>
              </header>
              <p class="side-summary">
                已确认 {{ (sharedAssets?.characters ?? 0) + (sharedAssets?.scenes ?? 0) + (sharedAssets?.props ?? 0) }} 项
              </p>
              <p class="side-meta">
                角色 {{ sharedAssets?.characters ?? 0 }} · 场景 {{ sharedAssets?.scenes ?? 0 }} · 道具 {{ sharedAssets?.props ?? 0 }}
              </p>
              <p v-if="sharedAssets?.pending_proposals" class="side-pending">
                {{ sharedAssets.pending_proposals }} 条匹配待审核
              </p>
              <p v-else class="side-meta">跨集复用的角色、场景与道具在这里统一维护。</p>
            </section>

            <!-- 制作任务 -->
            <section v-if="data.active_production_jobs.length" class="side-block">
              <h2 class="side-title">正在制作</h2>
              <ul class="job-list">
                <li v-for="job in data.active_production_jobs" :key="job.episode_id" class="job-item">
                  <button type="button" class="text-link" @click="goEpisodes">
                    第 {{ job.episode_number }} 集
                  </button>
                  <span class="job-status">
                    {{ PRODUCTION_LABEL[job.production_status] ?? job.production_status }}
                  </span>
                </li>
              </ul>
            </section>
          </aside>
        </div>
      </template>
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
.state-box {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
}
.state-box.error {
  border-color: var(--danger-line);
  color: var(--danger-text);
}

/* ===== 下一步 ===== */
.next-panel {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-5);
  padding: var(--sp-5) var(--sp-6);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--brand-primary);
  border-radius: var(--radius-lg);
  background:
    linear-gradient(120deg, var(--brand-soft) 0%, transparent 42%) padding-box,
    var(--bg-panel) padding-box;
  box-shadow: var(--card-sheen);
}
.next-panel.is-retry {
  border-left-color: var(--danger);
  background:
    linear-gradient(120deg, var(--danger-soft) 0%, transparent 42%) padding-box,
    var(--bg-panel) padding-box;
}
.next-panel.is-review {
  border-left-color: var(--state-warning);
  background:
    linear-gradient(120deg, var(--warning-soft) 0%, transparent 42%) padding-box,
    var(--bg-panel) padding-box;
}
.next-panel.is-production {
  border-left-color: var(--state-success);
}
.next-main {
  flex: 1 1 auto;
  min-width: 0;
}
.next-eyebrow {
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--brand-hover);
}
.next-title {
  margin: 6px 0 0;
  font-size: 19px;
  font-weight: 600;
  color: var(--text-primary);
}
.next-desc {
  margin: 6px 0 0;
  max-width: 68ch;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--text-tertiary);
}
.next-side {
  flex: none;
}

/* ===== 布局 ===== */
.overview-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 300px;
  gap: var(--sp-6);
  margin-top: var(--sp-6);
}
.block-title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-primary);
}
.block-sub {
  margin: var(--sp-2) 0 0;
  max-width: 64ch;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.section-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.text-link {
  padding: 0;
  border: none;
  background: none;
  font-size: 12px;
  color: var(--brand-hover);
  cursor: pointer;
}
.text-link:hover {
  text-decoration: underline;
}

/* ===== 剧集轨道 ===== */
.ep-track {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: var(--sp-3);
  margin: var(--sp-4) 0 0;
  padding: 0;
  list-style: none;
}
.ep-card {
  position: relative;
  display: flex;
  flex-direction: column;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
  box-shadow: var(--card-sheen);
  overflow: hidden;
  animation: ep-card-in 0.38s var(--ease-out) both;
  transition:
    border-color var(--transition-fast),
    transform var(--transition-fast),
    background var(--transition-fast),
    box-shadow var(--transition-fast);
}
@keyframes ep-card-in {
  from {
    opacity: 0;
    transform: translateY(8px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}
.ep-card:hover {
  border-color: var(--brand-line);
  transform: translateY(-2px);
  box-shadow: var(--card-sheen-strong), var(--shadow-glow);
}
.ep-card:hover .ep-meter i {
  background: var(--brand-line);
}
.ep-card:hover .ep-meter i.is-done {
  background: var(--state-success);
}
.ep-hit {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  width: 100%;
  padding: var(--sp-4);
  border: none;
  background: none;
  text-align: left;
  cursor: pointer;
  color: inherit;
}
.ep-hit:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
  border-radius: var(--radius-lg);
}
.ep-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  min-width: 0;
}
.ep-no {
  font-family: var(--font-mono);
  font-size: 20px;
  font-weight: 600;
  color: var(--text-disabled);
  font-variant-numeric: tabular-nums;
}
.ep-title {
  flex: 1;
  min-width: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ep-tags {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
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
.ep-statuses {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px 10px;
}
.ep-status {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.ep-status-label {
  flex: none;
  font-size: 11px;
  color: var(--text-tertiary);
}
.ep-status :deep(.status-tag) {
  white-space: nowrap;
}
.ep-meter {
  display: flex;
  gap: 4px;
}
.ep-meter i {
  width: 26px;
  height: 3px;
  border-radius: 2px;
  background: var(--border-strong);
}
.ep-meter i.is-done {
  background: var(--state-success);
}
.ep-actions {
  display: flex;
  justify-content: flex-end;
  padding: 0 var(--sp-3) var(--sp-2);
}
.ep-card.is-new {
  border-style: dashed;
  background: transparent;
  box-shadow: none;
}
.ep-card.is-new:hover {
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.new-hit {
  align-items: center;
  justify-content: center;
  min-height: 132px;
  gap: 6px;
}
.new-plus {
  font-size: 22px;
  line-height: 1;
  color: var(--brand-hover);
}
.new-label {
  font-size: 13px;
  color: var(--text-secondary);
}
.track-more {
  margin: var(--sp-3) 0 0;
  font-size: 12px;
  color: var(--text-tertiary);
}

/* ===== 侧栏 ===== */
.overview-side {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}
.side-block {
  padding: var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.side-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
}
.side-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.side-summary {
  margin: var(--sp-2) 0 0;
  font-size: 13px;
  color: var(--text-secondary);
}
.side-meta {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.side-pending {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  color: var(--state-warning);
}
.side-empty {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.attention-list {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.attention-item {
  display: flex;
  align-items: baseline;
  gap: 8px;
  width: 100%;
  padding: 6px 8px;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: none;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
  text-align: left;
  cursor: pointer;
}
.attention-item:hover {
  background: var(--overlay-hover);
  border-color: var(--border-subtle);
}
.attention-dot {
  flex: none;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--text-tertiary);
}
.attention-item.error .attention-dot {
  background: var(--danger);
}
.attention-item.warning .attention-dot {
  background: var(--state-warning);
}
.attention-item.info .attention-dot {
  background: var(--brand-primary);
}
.name-chips {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: var(--sp-2);
}
.name-chip {
  padding: 1px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  font-size: 11px;
  color: var(--text-secondary);
}
.job-list {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.job-item {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  font-size: 12px;
}
.job-status {
  color: var(--text-tertiary);
}

@media (prefers-reduced-motion: reduce) {
  .ep-card {
    animation: none;
  }
  .ep-card:hover {
    transform: none;
  }
}
@media (max-width: 1100px) {
  .overview-grid {
    grid-template-columns: 1fr;
  }
  .overview-side {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 768px) {
  .next-panel {
    flex-direction: column;
    align-items: stretch;
    padding: var(--sp-4);
  }
  .next-side :deep(.n-button) {
    width: 100%;
  }
  .overview-side {
    grid-template-columns: 1fr;
  }
  .ep-track {
    grid-template-columns: 1fr;
  }
}
</style>
