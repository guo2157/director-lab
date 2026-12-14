<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useMutation, useQuery } from '@tanstack/vue-query'
import { NButton, NSpin, NTabPane, NTabs, useMessage } from 'naive-ui'
import {
  bindEpisodeAsset,
  confirmKnowledgeProposal,
  getAssetCandidates,
  getCurrentScript,
  getEpisodeAnalysis,
  getSeriesKnowledge,
  recheckContinuity,
  rejectKnowledgeProposal,
  retryAnalysisStage,
  startAnalysis,
  syncEpisodeAssets,
} from '@/api/seriesV3'
import type { KnowledgeProposal, WorldbuildingProposal } from '@/types/seriesV3'
import StatusTag from '@/components/ui/StatusTag.vue'

/**
 * 单集工作区：剧本 / 分析结果 / 剧情连续性 / 视频制作 四个局部区。
 * 默认进入「当前需要用户处理」的 Tab，不把四块内容堆成一长页。
 */
const route = useRoute()
const router = useRouter()
const message = useMessage()

const seriesId = computed(() => String(route.params.id ?? ''))
const episodeId = computed(() => String(route.params.episodeId ?? ''))
const initialTab = computed(() => String(route.query.tab ?? 'script'))

const scriptQuery = useQuery({
  queryKey: ['episode-script', episodeId],
  queryFn: () => getCurrentScript(episodeId.value),
  enabled: computed(() => Boolean(episodeId.value)),
})
const analysisQuery = useQuery({
  queryKey: ['episode-analysis', episodeId],
  queryFn: () => getEpisodeAnalysis(episodeId.value),
  enabled: computed(() => Boolean(episodeId.value)),
})
const knowledgeQuery = useQuery({
  queryKey: ['series-knowledge', seriesId],
  queryFn: () => getSeriesKnowledge(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const script = computed(() => scriptQuery.data.value)
const view = computed(() => analysisQuery.data.value)
const episode = computed(() => view.value?.episode ?? null)
const narrative = computed(() => view.value?.analysis?.narrative ?? null)
const continuity = computed(() => view.value?.analysis?.continuity ?? null)
const proposals = computed(() => view.value?.knowledge_proposals ?? [])
const pendingProposal = computed<KnowledgeProposal | null>(
  () => proposals.value.find((p) => p.status === 'proposed' || p.status === 'conflict') ?? null,
)

/** 默认 Tab：有分析待审 → 分析；否则看剧本 */
const defaultTab = computed(() => {
  const v = view.value
  if (!v) return initialTab.value
  if (v.readiness.narrative.ready || v.readiness.knowledge.ready) return 'analysis'
  if (v.episode.production_status !== 'not_started') return 'production'
  return initialTab.value
})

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
  knowledge_not_started: '尚未提取',
  knowledge_extracting: '提取中',
  knowledge_review: '待审核',
  knowledge_provisional: '临时（待前序确认）',
  knowledge_confirmed: '已确认',
  knowledge_failed: '提取失败',
  knowledge_stale: '需重算',
}
const CONTINUITY_LABEL: Record<string, string> = {
  not_checked: '未检查',
  checking: '检查中',
  consistent: '未发现阻断冲突',
  warning: '有需注意的问题',
  conflict: '存在阻断冲突',
  needs_review: '待人工确认',
  provisional: '临时分析（前序剧情未确认）',
  needs_recheck: '需重新检查',
}
const CERTAINTY_LABEL: Record<string, string> = {
  explicit: '剧本明确',
  inferred: 'AI 推断',
  unknown: '尚未知晓',
}

function statusKind(s: string): 'pending' | 'running' | 'succeeded' | 'failed' | 'generating' | 'locked' | 'stale' {
  if (s === 'failed' || s === 'conflict' || s === 'knowledge_failed') return 'failed'
  if (s === 'analyzing' || s === 'knowledge_extracting' || s === 'checking') return 'running'
  if (s === 'confirmed' || s === 'knowledge_confirmed') return 'succeeded'
  if (s === 'stale' || s === 'knowledge_stale' || s === 'needs_recheck') return 'stale'
  if (s === 'analysis_review' || s === 'knowledge_review' || s === 'knowledge_provisional') return 'pending'
  return 'locked'
}

const startMutation = useMutation({
  mutationFn: () => startAnalysis(episodeId.value),
  onSuccess: (data) => {
    message.success('已启动本集分析：制作解析 / 剧情分析 / 世界观人物提取')
    if (data.reused && Object.values(data.reused).some(Boolean)) {
      message.info('部分子任务输入未变化，已复用上次结果')
    }
    void refresh()
  },
  onError: (err: any) => message.error(err?.message ?? '启动分析失败'),
})

const retryMutation = useMutation({
  mutationFn: (stage: string) => retryAnalysisStage(episodeId.value, { stage }),
  onSuccess: () => {
    message.success('已重新提交该子任务，其余结果保留')
    void refresh()
  },
  onError: (err: any) => message.error(err?.message ?? '重试失败'),
})

/** 资产映射（Phase 6）：候选只提示，绑定必须人工确认 */
const assetQuery = useQuery({
  queryKey: ['episode-assets', episodeId],
  queryFn: () => getAssetCandidates(episodeId.value),
  enabled: computed(() => Boolean(episodeId.value)),
})

const assetCandidates = computed(() => assetQuery.data.value)

const assetSync = useMutation({
  mutationFn: () => syncEpisodeAssets(episodeId.value),
  onSuccess: (r) => {
    message.success(
      `已登记 ${r.registered_series_assets} 个系列资产、${r.registered_episode_refs} 条本集使用记录`,
    )
    void assetQuery.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '同步失败'),
})

const bindAsset = useMutation({
  mutationFn: (p: { assetId: string; usageType?: string }) =>
    bindEpisodeAsset(episodeId.value, p.assetId, p.usageType),
  onSuccess: (r) => {
    message.success(`已绑定「${r.asset_name}」`)
    void assetQuery.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '绑定失败'),
})

/** 连续性重检：前序集确认后手动触发，不重跑制作解析 */
const continuityRecheck = useMutation({
  mutationFn: () => recheckContinuity(episodeId.value),
  onSuccess: (r) => {
    message.success(
      r.provisional
        ? '前序剧集仍未确认剧情，结果保持临时'
        : `已重新检查：${r.issue_count} 条提示`,
    )
    void refresh()
  },
  onError: (err: any) => message.error(err?.message ?? '重检失败'),
})

/** 待确认提案的勾选状态：默认全选，用户可逐项取消 */
const selectedWorldbuilding = ref<Set<string>>(new Set())
const selectedCharacters = ref<Set<string>>(new Set())
const selectionInitialized = ref('')

/** 提案变化时重置选择：默认接受全部（普通识别项无需逐条点） */
watch(
  () => pendingProposal.value?.proposal_id ?? '',
  (id) => {
    const p = pendingProposal.value
    if (!p || !id || selectionInitialized.value === id) return
    selectedWorldbuilding.value = new Set(p.worldbuilding_proposals.map((i) => i.proposal_id))
    selectedCharacters.value = new Set(p.character_proposals.map((i) => i.proposal_id))
    selectionInitialized.value = id
  },
  { immediate: true },
)

function toggle(set: Set<string>, id: string) {
  const next = new Set(set)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  return next
}

const confirmMutation = useMutation({
  mutationFn: () =>
    confirmKnowledgeProposal(episodeId.value, pendingProposal.value!.proposal_id, {
      expected_bible_version_id: knowledgeQuery.data.value?.bible_version_id ?? null,
      accepted_worldbuilding: Array.from(selectedWorldbuilding.value),
      accepted_characters: Array.from(selectedCharacters.value),
    }),
  onSuccess: (data) => {
    if (data.note) message.info(data.note)
    else message.success(`已合并为系列资料 v${data.bible_version}，历史版本保留`)
    void refresh()
  },
  onError: (err: any) => message.error(err?.message ?? '确认失败'),
})

const rejectMutation = useMutation({
  mutationFn: () =>
    rejectKnowledgeProposal(episodeId.value, pendingProposal.value!.proposal_id, {
      reason: '用户在审核时拒绝',
    }),
  onSuccess: () => {
    message.success('已拒绝该提案，正式资料未改动')
    void refresh()
  },
  onError: (err: any) => message.error(err?.message ?? '拒绝失败'),
})

async function refresh() {
  await Promise.all([
    scriptQuery.refetch(),
    analysisQuery.refetch(),
    knowledgeQuery.refetch(),
  ])
  selectionInitialized.value = ''
}

function goProject() {
  const pid = episode.value?.project_id
  if (!pid) {
    message.warning('该集尚未建立生产项目：先提交剧本')
    return
  }
  void router.push({ name: 'script', params: { id: pid } })
}

function fieldLabel(path: string): string {
  const parts = path.split('.')
  return parts.slice(1).join(' · ')
}

function worldbuildingValue(item: WorldbuildingProposal): string {
  return item.proposed_value
}
</script>

<template>
  <div class="episode-page">
    <n-spin :show="analysisQuery.isFetching.value || scriptQuery.isFetching.value">
      <header class="page-head">
        <n-button text size="tiny" class="back-link" @click="router.push({ name: 'series-detail', params: { id: seriesId } })">
          ← 返回系列
        </n-button>
        <div class="head-row">
          <div class="head-text">
            <h1>
              第 {{ episode?.episode_number ?? '?' }} 集
              <span v-if="episode?.title" class="ep-title">{{ episode.title }}</span>
            </h1>
            <div class="status-line">
              <StatusTag
                :status="statusKind(episode?.narrative_status ?? 'not_submitted')"
                :label="`剧情：${NARRATIVE_LABEL[episode?.narrative_status ?? 'not_submitted']}`"
              />
              <StatusTag
                :status="statusKind(episode?.knowledge_status ?? 'knowledge_not_started')"
                :label="`资料：${KNOWLEDGE_LABEL[episode?.knowledge_status ?? 'knowledge_not_started']}`"
              />
              <StatusTag
                :status="statusKind(episode?.continuity_status ?? 'not_checked')"
                :label="`连续性：${CONTINUITY_LABEL[episode?.continuity_status ?? 'not_checked']}`"
              />
              <StatusTag
                :status="episode?.project_parse_status === 'confirmed' ? 'succeeded' : 'locked'"
                :label="`制作解析：${episode?.project_parse_status === 'confirmed' ? '已确认' : episode?.project_parse_status === 'review' ? '待确认' : episode?.project_parse_status === 'analyzing' ? '进行中' : '未开始'}`"
              />
            </div>
          </div>
          <div class="head-actions">
            <n-button
              v-if="script?.exists"
              secondary
              :loading="startMutation.isPending.value"
              @click="startMutation.mutate()"
            >
              分析本集
            </n-button>
            <n-button
              v-if="episode?.project_id"
              type="primary"
              @click="goProject"
            >
              进入视频制作
            </n-button>
          </div>
        </div>
      </header>

      <n-tabs type="line" animated :default-value="defaultTab">
        <!-- 剧本：只读展示用户原文 -->
        <n-tab-pane name="script" tab="剧本">
          <div v-if="!script?.exists" class="empty-block">
            <p>本集还没有提交剧本。</p>
            <n-button
              type="primary"
              @click="router.push({ name: 'series-episode-submit', params: { id: seriesId, episodeId } })"
            >
              提交本集剧本
            </n-button>
          </div>
          <template v-else>
            <div class="meta-row">
              <span>版本 v{{ script.version }}</span>
              <span>来源：{{ script.source_kind === 'user_provided' ? '用户提供' : script.source_kind === 'legacy_ai_generated' ? '历史 AI 续写' : '历史导入' }}</span>
              <span v-if="script.hash_consistent" class="ok">正文与制作项目一致</span>
              <span v-else class="warn">正文与制作项目不一致（需重新提交）</span>
            </div>
            <pre class="script-body">{{ script.content }}</pre>
            <p class="hint">原始剧本只读保存。要修改请提交新版本，旧版本仍保留可查。</p>
          </template>
        </n-tab-pane>

        <!-- 分析结果 + 系列资料提案 -->
        <n-tab-pane name="analysis" tab="分析结果">
          <div v-if="!view?.analysis" class="empty-block">
            <p>还没有分析结果。</p>
            <n-button
              v-if="script?.exists"
              type="primary"
              :loading="startMutation.isPending.value"
              @click="startMutation.mutate()"
            >
              分析本集
            </n-button>
          </div>
          <template v-else>
            <!-- 三路就绪度：分别展示，互不冒充 -->
            <section class="readiness">
              <div class="ready-item">
                <div class="ready-line">
                  <span class="ready-title">制作解析</span>
                  <StatusTag
                    :status="view.readiness.project_parse.ready ? 'succeeded' : 'pending'"
                    :label="view.readiness.project_parse.ready ? '可确认' : view.readiness.project_parse.status"
                  />
                  <button
                    v-if="view.readiness.project_parse.status !== 'review' && view.readiness.project_parse.status !== 'confirmed'"
                    type="button"
                    class="retry-link"
                    :disabled="retryMutation.isPending.value"
                    @click="retryMutation.mutate('project_parse')"
                  >
                    重试
                  </button>
                </div>
                <p v-for="b in view.readiness.project_parse.blockers" :key="b" class="blocker">{{ b }}</p>
              </div>
              <div class="ready-item">
                <div class="ready-line">
                  <span class="ready-title">剧情事实</span>
                  <StatusTag
                    :status="view.readiness.narrative.confirmed ? 'succeeded' : view.readiness.narrative.ready ? 'pending' : 'locked'"
                    :label="view.readiness.narrative.confirmed ? '已确认' : view.readiness.narrative.ready ? '待确认' : '未就绪'"
                  />
                  <button
                    v-if="!view.readiness.narrative.confirmed && view.episode.narrative_status !== 'analyzing'"
                    type="button"
                    class="retry-link"
                    :disabled="retryMutation.isPending.value"
                    @click="retryMutation.mutate('narrative')"
                  >
                    {{ view.episode.narrative_status === 'failed' ? '重试' : '重新分析' }}
                  </button>
                </div>
                <p v-for="b in view.readiness.narrative.blockers" :key="b" class="blocker">{{ b }}</p>
              </div>
              <div class="ready-item">
                <div class="ready-line">
                  <span class="ready-title">世界观 / 人物</span>
                  <StatusTag
                    :status="view.readiness.knowledge.confirmed ? 'succeeded' : view.readiness.knowledge.ready ? 'pending' : 'locked'"
                    :label="view.readiness.knowledge.confirmed ? '已确认' : view.readiness.knowledge.is_provisional ? '临时待审' : view.readiness.knowledge.ready ? '待审核' : '未就绪'"
                  />
                  <button
                    v-if="!view.readiness.knowledge.confirmed && view.episode.knowledge_status !== 'knowledge_extracting'"
                    type="button"
                    class="retry-link"
                    :disabled="retryMutation.isPending.value"
                    @click="retryMutation.mutate('knowledge')"
                  >
                    {{ view.episode.knowledge_status === 'knowledge_failed' ? '重试' : '重新提取' }}
                  </button>
                </div>
                <p v-for="b in view.readiness.knowledge.blockers" :key="b" class="blocker">{{ b }}</p>
              </div>
            </section>

            <!-- 剧情分析 -->
            <section v-if="narrative" class="block">
              <h2 class="block-title">剧情分析</h2>
              <p class="synopsis">{{ narrative.synopsis || '（无梗概）' }}</p>
              <div class="chip-row">
                <span v-for="c in narrative.characters" :key="String(c.name)" class="chip">
                  角色 · {{ c.name }}
                </span>
                <span v-for="p in narrative.props" :key="String(p.name)" class="chip">
                  道具 · {{ p.name }}
                </span>
              </div>
              <ul class="event-list">
                <li v-for="ev in narrative.events" :key="ev.event_key" class="event-item">
                  <div class="event-head">
                    <b>{{ ev.title }}</b>
                    <span class="event-type">{{ ev.event_type }}</span>
                    <span class="importance">重要度 {{ ev.importance }}</span>
                  </div>
                  <p class="event-desc">{{ ev.description }}</p>
                  <blockquote v-if="ev.source_text" class="evidence" :class="{ unlocated: !ev.evidence_located }">
                    “{{ ev.source_text }}”
                    <span v-if="!ev.evidence_located" class="unlocated-tag">原文中未定位到</span>
                  </blockquote>
                </li>
              </ul>
              <div v-if="narrative.ambiguities.length" class="ambiguity">
                <b>需要你确认的歧义</b>
                <ul>
                  <li v-for="(a, i) in narrative.ambiguities" :key="i">{{ a.detail }}</li>
                </ul>
              </div>
            </section>

            <!-- 世界观 / 人物提案 -->
            <section v-if="pendingProposal" class="block proposal">
              <div class="proposal-head">
                <h2 class="block-title">世界观与人物更新提案</h2>
                <span class="proposal-meta">
                  基于资料 v{{ knowledgeQuery.data.value?.bible_version ?? 0 }}
                  <span v-if="pendingProposal.is_provisional" class="provisional-tag">
                    临时：前序集资料未确认
                  </span>
                </span>
              </div>

              <div v-if="pendingProposal.worldbuilding_proposals.length" class="sub-block">
                <h3 class="sub-title">世界观（{{ pendingProposal.worldbuilding_proposals.length }}）</h3>
                <div
                  v-for="item in pendingProposal.worldbuilding_proposals"
                  :key="item.proposal_id"
                  class="proposal-row"
                  :class="{ unselected: !selectedWorldbuilding.has(item.proposal_id) }"
                >
                  <label class="row-check">
                    <input
                      type="checkbox"
                      :checked="selectedWorldbuilding.has(item.proposal_id)"
                      @change="selectedWorldbuilding = toggle(selectedWorldbuilding, item.proposal_id)"
                    />
                  </label>
                  <div class="row-body">
                    <div class="row-head">
                      <span class="field-name">{{ fieldLabel(item.field_path) }}</span>
                      <span class="certainty" :class="item.certainty">{{ CERTAINTY_LABEL[item.certainty] }}</span>
                      <span class="change-type">{{ item.change_type === 'add' ? '新增' : item.change_type === 'update' ? '补充' : '冲突' }}</span>
                    </div>
                    <p class="row-value">{{ worldbuildingValue(item) }}</p>
                    <div v-if="item.evidence_refs.length" class="evidence-list">
                      <blockquote
                        v-for="(ev, i) in item.evidence_refs"
                        :key="i"
                        class="evidence"
                        :class="{ unlocated: !ev.located }"
                      >
                        “{{ ev.quote }}”
                      </blockquote>
                    </div>
                  </div>
                </div>
              </div>

              <div v-if="pendingProposal.character_proposals.length" class="sub-block">
                <h3 class="sub-title">人物档案（{{ pendingProposal.character_proposals.length }}）</h3>
                <div
                  v-for="item in pendingProposal.character_proposals"
                  :key="item.proposal_id"
                  class="proposal-row"
                  :class="{ unselected: !selectedCharacters.has(item.proposal_id) }"
                >
                  <label class="row-check">
                    <input
                      type="checkbox"
                      :checked="selectedCharacters.has(item.proposal_id)"
                      @change="selectedCharacters = toggle(selectedCharacters, item.proposal_id)"
                    />
                  </label>
                  <div class="row-body">
                    <div class="row-head">
                      <b class="char-name">{{ item.canonical_name }}</b>
                      <span class="role">{{ item.role_candidate }}</span>
                      <span class="certainty" :class="item.certainty">{{ CERTAINTY_LABEL[item.certainty] }}</span>
                    </div>
                    <dl class="char-fields">
                      <template v-if="item.identity">
                        <dt>身份</dt><dd>{{ item.identity }}</dd>
                      </template>
                      <template v-if="item.appearance_baseline">
                        <dt>稳定外观</dt><dd>{{ item.appearance_baseline }}</dd>
                      </template>
                      <template v-if="item.personality.length">
                        <dt>性格</dt><dd>{{ item.personality.join('、') }}</dd>
                      </template>
                      <template v-if="item.goals_and_motivation.length">
                        <dt>目标 / 动机</dt><dd>{{ item.goals_and_motivation.join('、') }}</dd>
                      </template>
                      <template v-if="item.abilities_and_limits.length">
                        <dt>能力与限制</dt><dd>{{ item.abilities_and_limits.join('、') }}</dd>
                      </template>
                      <template v-if="item.costume_variants.length">
                        <dt>本集造型</dt><dd>{{ item.costume_variants.join('、') }}</dd>
                      </template>
                    </dl>
                    <div v-if="item.evidence_refs.length" class="evidence-list">
                      <blockquote
                        v-for="(ev, i) in item.evidence_refs"
                        :key="i"
                        class="evidence"
                        :class="{ unlocated: !ev.located }"
                      >
                        “{{ ev.quote }}”
                      </blockquote>
                    </div>
                  </div>
                </div>
              </div>

              <div class="proposal-actions">
                <n-button
                  quaternary
                  :loading="rejectMutation.isPending.value"
                  @click="rejectMutation.mutate()"
                >
                  全部不采纳
                </n-button>
                <n-button
                  type="primary"
                  :loading="confirmMutation.isPending.value"
                  :disabled="selectedWorldbuilding.size === 0 && selectedCharacters.size === 0"
                  @click="confirmMutation.mutate()"
                >
                  确认选中项并合并为系列资料
                </n-button>
              </div>
              <p class="hint">
                确认后生成新的系列资料版本，旧版本保留。人物同名不会自动合并，
                身份不确定的候选请保持不勾选。
              </p>
            </section>

            <section v-if="!pendingProposal && proposals.length" class="block">
              <p class="hint">本集的世界观/人物提案已处理完毕（{{ proposals[0].status }}）。</p>
            </section>
          </template>
        </n-tab-pane>

        <!-- 剧情连续性 -->
        <n-tab-pane name="continuity" tab="剧情连续性">
          <div v-if="!continuity" class="empty-block"><p>还没有连续性检查结果。</p></div>
          <template v-else>
            <div class="continuity-head">
              <StatusTag :status="statusKind(continuity.status)" :label="CONTINUITY_LABEL[continuity.status]" />
              <span v-if="continuity.provisional" class="provisional-note">
                前序剧集剧情尚未确认，本结果仅为临时分析，确认前序后需重新检查。
              </span>
            </div>
            <ul v-if="continuity.issues.length" class="issue-list">
              <li v-for="(issue, i) in continuity.issues" :key="i" class="issue" :class="issue.severity">
                <span class="issue-sev">{{ issue.severity }}</span>
                <div>
                  <p class="issue-msg">{{ issue.message }}</p>
                  <p v-if="issue.suggestion" class="issue-sug">{{ issue.suggestion }}</p>
                </div>
              </li>
            </ul>
            <p v-else class="hint">未发现连续性问题。</p>
            <div v-if="continuity.blocked_by_episodes?.length" class="blockers">
              <b>等待以下剧集确认剧情：</b>
              <span v-for="b in continuity.blocked_by_episodes" :key="b.episode_id" class="chip">
                第 {{ b.episode_number }} 集
              </span>
            </div>
            <div class="continuity-actions">
              <n-button
                size="small"
                secondary
                :loading="continuityRecheck.isPending.value"
                @click="continuityRecheck.mutate()"
              >
                重新检查连续性
              </n-button>
              <span class="hint">只重检连续性，不重跑制作解析、不重建资产与分镜。</span>
            </div>
          </template>
        </n-tab-pane>

        <!-- 资产映射（Phase 6）：候选只提示，绑定需人工确认 -->
        <n-tab-pane name="assets" tab="资产">
          <div class="asset-block">
            <div class="asset-head">
              <n-button
                size="small"
                secondary
                :loading="assetSync.isPending.value"
                @click="assetSync.mutate()"
              >
                同步本集项目资产
              </n-button>
              <span class="hint">把本集项目已产出的角色/场景/道具登记进系列，供后续集复用。</span>
            </div>

            <p v-if="assetCandidates?.note" class="hint">{{ assetCandidates.note }}</p>

            <div v-if="!assetCandidates || !Object.keys(assetCandidates.candidates).length" class="empty-block">
              <p>本集分析还没有识别出角色/场景/道具。</p>
            </div>
            <template v-else>
              <div v-if="assetCandidates.unresolved.length" class="unresolved">
                <b>待确认（{{ assetCandidates.unresolved.length }}）：</b>
                <span v-for="n in assetCandidates.unresolved" :key="n" class="chip">{{ n }}</span>
              </div>

              <div
                v-for="(list, name) in assetCandidates.candidates"
                :key="name"
                class="asset-row"
              >
                <span class="asset-name">{{ name }}</span>
                <span
                  v-if="assetCandidates.bound_names.includes(String(name))"
                  class="bound-tag"
                >
                  已绑定
                </span>
                <template v-else-if="list.length">
                  <n-button
                    v-for="c in list"
                    :key="c.asset_id"
                    size="tiny"
                    secondary
                    :loading="bindAsset.isPending.value"
                    @click="bindAsset.mutate({ assetId: c.asset_id, usageType: c.asset_type })"
                  >
                    绑定到「{{ c.name }}」v{{ c.version }}
                  </n-button>
                  <span class="hint">同名资产不自动合并，需人工确认</span>
                </template>
                <span v-else class="hint">系列内暂无同名资产</span>
              </div>
            </template>
          </div>
        </n-tab-pane>

        <!-- 视频制作 -->
        <n-tab-pane name="production" tab="视频制作">
          <div class="production-block">
            <p v-if="!episode?.project_id" class="hint">
              该集尚未建立生产项目。提交剧本后系统会自动建立，并复用现有解析、资产、分镜、视频、合成链路。
            </p>
            <template v-else>
              <div class="meta-row">
                <span>制作状态：{{ episode.production_status }}</span>
                <span>制作解析：{{ episode.project_parse_status }}</span>
              </div>
              <p class="hint">
                视频制作与剧情确认互相独立：第 N 集还在生成或失败，都不影响提交并分析第 N+1 集。
              </p>
              <n-button type="primary" @click="goProject">进入项目工作台</n-button>
            </template>
          </div>
        </n-tab-pane>
      </n-tabs>
    </n-spin>
  </div>
</template>

<style scoped>
.episode-page {
  max-width: var(--page-max);
  margin: 0 auto;
  padding: var(--sp-6) var(--sp-8) var(--sp-16);
}
.back-link {
  margin-bottom: var(--sp-2);
  color: var(--text-tertiary);
}
.back-link:hover {
  color: var(--brand-hover);
}
.head-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-5);
  flex-wrap: wrap;
}
.head-text {
  flex: 1 1 420px;
  min-width: 0;
}
.page-head h1 {
  margin: 0;
  font-family: var(--font-display);
  font-size: 26px;
  font-weight: 600;
  color: var(--text-primary);
}
.ep-title {
  margin-left: var(--sp-2);
  font-size: 16px;
  font-weight: 500;
  color: var(--text-secondary);
}
.status-line {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-3);
}
.head-actions {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.empty-block {
  padding: var(--sp-10);
  text-align: center;
  color: var(--text-secondary);
}
.meta-row {
  display: flex;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin-bottom: var(--sp-3);
  font-size: 12px;
  color: var(--text-tertiary);
}
.meta-row .ok {
  color: var(--state-success);
}
.meta-row .warn {
  color: var(--state-warning);
}
.script-body {
  margin: 0;
  padding: var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
  font-family: var(--font-ui);
  font-size: 13px;
  line-height: 1.8;
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 60vh;
  overflow: auto;
}
.hint {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.readiness {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-3);
  margin-bottom: var(--sp-5);
  padding: var(--sp-3) 0;
  border-top: 1px solid var(--border-subtle);
  border-bottom: 1px solid var(--border-subtle);
}
.ready-item {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  min-width: 0;
}
.ready-line {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.retry-link {
  padding: 0;
  border: none;
  background: none;
  font-size: 11px;
  color: var(--brand-hover);
  cursor: pointer;
}
.retry-link:hover:not(:disabled) {
  text-decoration: underline;
}
.retry-link:disabled {
  color: var(--text-disabled);
  cursor: default;
}
.ready-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.blocker {
  margin: 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-tertiary);
}
.block {
  margin-bottom: var(--sp-6);
}
.block-title {
  margin: 0 0 var(--sp-2);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.synopsis {
  margin: 0 0 var(--sp-3);
  font-size: 13px;
  line-height: 1.75;
  color: var(--text-secondary);
}
.chip-row {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: var(--sp-3);
}
.chip {
  padding: 2px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  font-size: 11px;
  color: var(--text-secondary);
}
.event-list {
  list-style: none;
  margin: 0;
  padding: 0;
  border-top: 1px solid var(--border-subtle);
}
.event-item {
  padding: var(--sp-3) 0;
  border-bottom: 1px solid var(--border-subtle);
}
.event-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-3);
  flex-wrap: wrap;
  font-size: 13px;
  color: var(--text-primary);
}
.event-type,
.importance {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.event-desc {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.evidence {
  margin: var(--sp-2) 0 0;
  padding-left: var(--sp-3);
  border-left: 2px solid var(--border-strong);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.evidence.unlocated {
  border-left-color: var(--state-warning);
}
.unlocated-tag {
  margin-left: 6px;
  font-size: 11px;
  color: var(--state-warning);
}
.ambiguity {
  margin-top: var(--sp-3);
  padding: var(--sp-3);
  border: 1px solid var(--warning-line);
  border-radius: var(--radius);
  background: var(--warning-soft);
  font-size: 12px;
  color: var(--text-secondary);
}
.ambiguity ul {
  margin: var(--sp-1) 0 0;
  padding-left: var(--sp-4);
}
.proposal-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.proposal-meta {
  font-size: 12px;
  color: var(--text-tertiary);
}
.provisional-tag {
  margin-left: var(--sp-2);
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--state-warning);
  background: var(--warning-soft);
}
.sub-block {
  margin-top: var(--sp-4);
}
.sub-title {
  margin: 0 0 var(--sp-2);
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}
.proposal-row {
  display: flex;
  gap: var(--sp-3);
  padding: var(--sp-3) 0;
  border-top: 1px solid var(--border-subtle);
}
.proposal-row.unselected {
  opacity: 0.45;
}
.row-check {
  padding-top: 2px;
}
.row-body {
  flex: 1 1 auto;
  min-width: 0;
}
.row-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.field-name,
.char-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.role,
.change-type {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.certainty {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--text-secondary);
  background: var(--neutral-soft);
}
.certainty.explicit {
  color: var(--state-success);
  background: var(--success-soft);
}
.certainty.inferred {
  color: var(--state-warning);
  background: var(--warning-soft);
}
.row-value {
  margin: 4px 0 0;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-primary);
}
.char-fields {
  display: grid;
  grid-template-columns: 92px 1fr;
  gap: 2px var(--sp-3);
  margin: var(--sp-2) 0 0;
  font-size: 12px;
}
.char-fields dt {
  color: var(--text-tertiary);
}
.char-fields dd {
  margin: 0;
  color: var(--text-secondary);
}
.evidence-list {
  margin-top: var(--sp-2);
}
.proposal-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-3);
  margin-top: var(--sp-4);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
.continuity-head {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-bottom: var(--sp-3);
}
.provisional-note {
  font-size: 12px;
  color: var(--state-warning);
}
.issue-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.issue {
  display: flex;
  gap: var(--sp-3);
  padding: var(--sp-3) 0;
  border-top: 1px solid var(--border-subtle);
  font-size: 12px;
}
.issue-sev {
  flex: 0 0 60px;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.issue.error .issue-sev {
  color: var(--danger-text);
}
.issue.warning .issue-sev {
  color: var(--state-warning);
}
.issue-msg {
  margin: 0;
  color: var(--text-primary);
}
.issue-sug {
  margin: 2px 0 0;
  color: var(--text-tertiary);
}
.blockers {
  margin-top: var(--sp-3);
  font-size: 12px;
  color: var(--text-secondary);
}
.production-block {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  align-items: flex-start;
}

@media (max-width: 1100px) {
  .readiness {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 768px) {
  .episode-page {
    padding: var(--sp-4) var(--sp-4) var(--sp-12);
  }
  .char-fields {
    grid-template-columns: 1fr;
  }
  .head-actions {
    width: 100%;
  }
  .head-actions :deep(.n-button) {
    flex: 1 1 auto;
  }
  .proposal-actions {
    flex-direction: column-reverse;
  }
  .proposal-actions :deep(.n-button) {
    width: 100%;
  }
}

.continuity-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-3);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}

/* 资产映射 */
.asset-block {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.asset-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.unresolved {
  display: flex;
  align-items: baseline;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--text-secondary);
}
.asset-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding: var(--sp-2) 0;
  border-bottom: 1px solid var(--border-subtle);
}
.asset-name {
  min-width: 80px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.bound-tag {
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--state-success);
  background: var(--state-success-soft, var(--bg-panel));
}
</style>
