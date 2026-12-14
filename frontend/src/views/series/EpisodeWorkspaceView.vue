<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useMutation, useQuery } from '@tanstack/vue-query'
import { NButton, NSpin, NTabPane, NTabs, useMessage } from 'naive-ui'
import {
  confirmAssetProposal,
  confirmAssetProposalsBatch,
  confirmKnowledgeProposal,
  generateAssetProposals,
  getCurrentScript,
  getEpisodeAnalysis,
  getSeriesKnowledge,
  getWorkspaceSummary,
  listAssetProposals,
  recheckAssetProposals,
  recheckContinuity,
  rejectAssetProposal,
  rejectKnowledgeProposal,
  retryAnalysisStage,
  startAnalysis,
  syncEpisodeAssets,
} from '@/api/seriesV3'
import type { EpisodeWorkspaceItem, KnowledgeProposal, WorldbuildingProposal } from '@/types/seriesV3'
import StatusTag from '@/components/ui/StatusTag.vue'
import SeriesShell from '@/components/series/SeriesShell.vue'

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
  /** 分析进行中每 3 秒自动拉取，页面不需要用户手动刷新 */
  refetchInterval: (query) => {
    const d = query.state.data as
      | {
          episode?: {
            narrative_status?: string
            knowledge_status?: string
            project_parse_status?: string
            continuity_status?: string
          }
        }
      | undefined
    const ep = d?.episode
    if (!ep) return false
    const running =
      ep.narrative_status === 'analyzing' ||
      ep.knowledge_status === 'knowledge_extracting' ||
      ep.project_parse_status === 'analyzing' ||
      ep.continuity_status === 'checking'
    return running ? 3000 : false
  },
})
const knowledgeQuery = useQuery({
  queryKey: ['series-knowledge', seriesId],
  queryFn: () => getSeriesKnowledge(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

/** 集切换：复用壳层同一个 workspace-summary 缓存，不额外请求 */
const workspaceQuery = useQuery({
  queryKey: ['series-workspace', seriesId],
  queryFn: () => getWorkspaceSummary(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})
const siblingEpisodes = computed(() => workspaceQuery.data.value?.episodes ?? [])
const currentIndex = computed(() =>
  siblingEpisodes.value.findIndex((e) => e.episode_id === episodeId.value),
)
const prevEpisode = computed<EpisodeWorkspaceItem | null>(() =>
  currentIndex.value > 0 ? siblingEpisodes.value[currentIndex.value - 1] : null,
)
const nextEpisode = computed<EpisodeWorkspaceItem | null>(() =>
  currentIndex.value >= 0 ? siblingEpisodes.value[currentIndex.value + 1] ?? null : null,
)

function goEpisodes() {
  void router.push({ name: 'series-episodes', params: { id: seriesId.value } })
}

function goEpisode(target: EpisodeWorkspaceItem | null) {
  if (!target) return
  void router.push({
    name: 'series-episode',
    params: { id: seriesId.value, episodeId: target.episode_id },
  })
}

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
const PROJECT_PARSE_LABEL: Record<string, string> = {
  not_started: '未开始',
  analyzing: '解析中',
  review: '待确认',
  confirmed: '已确认',
  failed: '失败',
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

/** 右侧状态栏的阻断原因：三路分析的真实阻塞项，不在这里推导新状态 */
const railBlockers = computed(() => {
  const v = view.value
  if (!v) return [] as string[]
  return [
    ...v.readiness.project_parse.blockers,
    ...v.readiness.narrative.blockers,
    ...v.readiness.knowledge.blockers,
  ]
})

/** 本集四步完成度：剧本 / 剧情确认 / 资料确认 / 制作完成 */
const episodeProgress = computed(() => {
  const v = view.value
  const checks = [
    Boolean(script.value?.exists),
    Boolean(v?.readiness.narrative.confirmed),
    Boolean(v?.readiness.knowledge.confirmed),
    episode.value?.production_status === 'completed',
  ]
  return { done: checks.filter(Boolean).length, total: checks.length }
})

function statusKind(s: string): 'pending' | 'running' | 'succeeded' | 'failed' | 'generating' | 'locked' | 'stale' {
  if (s === 'failed' || s === 'conflict' || s === 'knowledge_failed') return 'failed'
  if (s === 'analyzing' || s === 'knowledge_extracting' || s === 'checking') return 'running'
  if (s === 'confirmed' || s === 'knowledge_confirmed') return 'succeeded'
  if (s === 'stale' || s === 'knowledge_stale' || s === 'needs_recheck') return 'stale'
  if (s === 'analysis_review' || s === 'knowledge_review' || s === 'knowledge_provisional') return 'pending'
  return 'locked'
}

/* ---------------- 进度看板：阶段状态 + 下一步 ---------------- */
type StageState = 'done' | 'running' | 'review' | 'failed' | 'pending'

interface StageItem {
  /** 与后端重试阶段名一致，便于直接重试 */
  key: 'project_parse' | 'narrative' | 'knowledge' | 'continuity'
  name: string
  state: StageState
  note: string
}

const isAnalyzing = computed(() => {
  const ep = episode.value
  if (!ep) return false
  return (
    ep.narrative_status === 'analyzing' ||
    ep.knowledge_status === 'knowledge_extracting' ||
    ep.project_parse_status === 'analyzing' ||
    ep.continuity_status === 'checking'
  )
})

const stages = computed<StageItem[]>(() => {
  const ep = episode.value
  if (!ep) return []

  const parseState: StageState =
    ep.project_parse_status === 'analyzing'
      ? 'running'
      : ep.project_parse_status === 'failed'
        ? 'failed'
        : ep.project_parse_status === 'review'
          ? 'review'
          : ep.project_parse_status === 'confirmed'
            ? 'done'
            : 'pending'
  const narrativeState: StageState =
    ep.narrative_status === 'analyzing'
      ? 'running'
      : ep.narrative_status === 'failed'
        ? 'failed'
        : ep.narrative_status === 'analysis_review'
          ? 'review'
          : ep.narrative_status === 'confirmed'
            ? 'done'
            : 'pending'
  const knowledgeState: StageState =
    ep.knowledge_status === 'knowledge_extracting'
      ? 'running'
      : ep.knowledge_status === 'knowledge_failed'
        ? 'failed'
        : ep.knowledge_status === 'knowledge_review' || ep.knowledge_status === 'knowledge_provisional'
          ? 'review'
          : ep.knowledge_status === 'knowledge_confirmed'
            ? 'done'
            : 'pending'
  const continuityState: StageState =
    ep.continuity_status === 'checking'
      ? 'running'
      : ep.continuity_status === 'consistent'
        ? 'done'
        : ep.continuity_status === 'conflict' || ep.continuity_status === 'warning' || ep.continuity_status === 'needs_review'
          ? 'review'
          : 'pending'

  return [
    {
      key: 'project_parse',
      name: '制作解析',
      state: parseState,
      note: PROJECT_PARSE_LABEL[view.value?.readiness.project_parse.status ?? 'not_started'] ?? '未开始',
    },
    {
      key: 'narrative',
      name: '剧情分析',
      state: narrativeState,
      note: NARRATIVE_LABEL[ep.narrative_status] ?? ep.narrative_status,
    },
    {
      key: 'knowledge',
      name: '世界观 / 人物',
      state: knowledgeState,
      note: KNOWLEDGE_LABEL[ep.knowledge_status] ?? ep.knowledge_status,
    },
    {
      key: 'continuity',
      name: '连续性检查',
      state: continuityState,
      note: CONTINUITY_LABEL[ep.continuity_status] ?? ep.continuity_status,
    },
  ]
})

const failedStages = computed(() => stages.value.filter((s) => s.state === 'failed'))
/** 阶段展示顺序：正在跑的放最前，未开始的沉到最后，避免「未开始」占据首屏 */
const STAGE_PRIORITY: Record<StageState, number> = {
  running: 0,
  failed: 1,
  review: 2,
  done: 3,
  pending: 4,
}
const sortedStages = computed(() =>
  [...stages.value].sort((a, b) => STAGE_PRIORITY[a.state] - STAGE_PRIORITY[b.state]),
)
const finishedCount = computed(
  () => stages.value.filter((s) => s.state === 'done' || s.state === 'review' || s.state === 'failed').length,
)
const progressPct = computed(() =>
  stages.value.length ? Math.round((finishedCount.value / stages.value.length) * 100) : 0,
)

/** 剧情分析是否真的产出结果：仅「已收到剧本」不算，避免把待分析误判为已就绪 */
const narrativeAnalyzed = computed(() => {
  const v = view.value
  if (!v) return false
  const st = v.episode.narrative_status
  return (
    Boolean(v.analysis?.narrative) ||
    st === 'analysis_review' ||
    st === 'confirmed' ||
    proposals.value.length > 0
  )
})

/** 分析是否已有可用结果（任一路就绪即视为可查看） */
const analysisReady = computed(() => {
  const v = view.value
  if (!v) return false
  return (
    narrativeAnalyzed.value ||
    v.readiness.project_parse.ready ||
    v.readiness.knowledge.status === 'knowledge_review' ||
    v.readiness.knowledge.status === 'knowledge_provisional' ||
    v.readiness.knowledge.status === 'knowledge_confirmed'
  )
})
const episodeConfirmed = computed(() => {
  const v = view.value
  return Boolean(v?.readiness.narrative.confirmed && v?.readiness.knowledge.confirmed)
})

/** 顶部四步流程：一眼看出当前在哪一步 */
const steps = computed(() => {
  const hasScript = Boolean(script.value?.exists)
  const ready = analysisReady.value
  const confirmed = episodeConfirmed.value
  const completed = episode.value?.production_status === 'completed'
  return [
    { key: 'script', label: '提交剧本', state: hasScript ? 'done' : 'current' },
    {
      key: 'analyze',
      label: '分析本集',
      state: ready ? 'done' : isAnalyzing.value ? 'current' : hasScript ? 'current' : 'upcoming',
    },
    { key: 'review', label: '确认结果', state: confirmed ? 'done' : ready ? 'current' : 'upcoming' },
    { key: 'production', label: '视频制作', state: completed ? 'done' : confirmed ? 'current' : 'upcoming' },
  ]
})

/** 分析计时：从页面首次观察到运行态开始，给用户一个「在动」的参照 */
const analysisStartedAt = ref<number | null>(null)
const nowMs = ref(Date.now())
const elapsedText = computed(() => {
  if (!analysisStartedAt.value) return '0:00'
  const sec = Math.max(0, Math.floor((nowMs.value - analysisStartedAt.value) / 1000))
  return `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, '0')}`
})
let ticker: number | null = null
function stopTicker() {
  if (ticker !== null) {
    window.clearInterval(ticker)
    ticker = null
  }
}

/** Tab 受控：数据就绪后落到「当前该处理」的位置，分析结束自动切到结果 */
const activeTab = ref(initialTab.value)
let tabInitialized = false
watch(
  view,
  (v) => {
    if (!v || tabInitialized) return
    activeTab.value = defaultTab.value
    tabInitialized = true
  },
  { immediate: true },
)
watch(
  isAnalyzing,
  (running, prev) => {
    if (running) {
      if (!analysisStartedAt.value) analysisStartedAt.value = Date.now()
      if (ticker === null) ticker = window.setInterval(() => (nowMs.value = Date.now()), 1000)
      return
    }
    stopTicker()
    analysisStartedAt.value = null
    if (prev === true && view.value) {
      activeTab.value = 'analysis'
      message.success('本集分析已结束，请检查结果并确认')
    }
  },
  { immediate: true },
)
onBeforeUnmount(stopTicker)

/** 下一步：整页唯一主操作，随状态推进 */
interface NextStep {
  kind: 'submit' | 'analyze' | 'running' | 'retry' | 'review' | 'production'
  title: string
  desc: string
  cta: string
}
const nextStep = computed<NextStep>(() => {
  const epNo = episode.value?.episode_number
  if (!script.value?.exists) {
    return {
      kind: 'submit',
      title: `先提交${epNo ? `第 ${epNo} 集` : '本集'}剧本`,
      desc: '粘贴你写好的剧本正文即可。原文会作为本集依据只读保存，AI 只分析、不改写。',
      cta: '粘贴本集剧本',
    }
  }
  if (isAnalyzing.value) {
    return {
      kind: 'running',
      title: '正在分析本集…',
      desc: '制作解析、剧情分析、世界观/人物提取、连续性检查在后台执行。页面每 3 秒自动刷新，完成前无需操作。',
      cta: '刷新状态',
    }
  }
  if (failedStages.value.length) {
    return {
      kind: 'retry',
      title: '有分析子任务失败',
      desc: `${failedStages.value.map((s) => s.name).join('、')} 未完成。其他阶段结果已保留，可只重试失败项。`,
      cta: '重试失败项',
    }
  }
  if (!view.value) {
    return {
      kind: 'analyze',
      title: '剧本已保存，下一步分析本集',
      desc: '分析会解析制作数据、提取剧情事实、归纳世界观与人物，并检查与前序集的连续性。',
      cta: '开始分析',
    }
  }
  if (!narrativeAnalyzed.value) {
    return {
      kind: 'analyze',
      title: '剧本已保存，下一步分析本集',
      desc: '分析会解析制作数据、提取剧情事实、归纳世界观与人物，并检查与前序集的连续性。',
      cta: '开始分析',
    }
  }
  const proposalTotal = pendingProposal.value?.counts.total ?? 0
  if (pendingProposal.value && proposalTotal > 0) {
    return {
      kind: 'review',
      title: `有 ${proposalTotal} 条世界观 / 人物更新待确认`,
      desc: '逐条勾选后确认，会合并为连续集资料新版本，并把本集剧情事实写入主线；旧版本仍可回溯。',
      cta: '去审核确认',
    }
  }
  if (!episodeConfirmed.value) {
    return {
      kind: 'review',
      title: '分析结果已就绪，等待确认',
      desc: '确认本集剧情事实与资料后，后续集数才能据此检查连续性，并进入视频制作。',
      cta: '查看分析结果',
    }
  }
  return {
    kind: 'production',
    title: '本集已确认，可以进入视频制作',
    desc: '复用现有解析、资产、分镜、视频、配音与合成链路；本集制作不影响后续集剧本提交。',
    cta: '进入视频制作',
  }
})

function goSubmit() {
  void router.push({ name: 'series-episode-submit', params: { id: seriesId.value, episodeId: episodeId.value } })
}

function runNext() {
  switch (nextStep.value.kind) {
    case 'submit':
      goSubmit()
      break
    case 'analyze':
      startMutation.mutate()
      break
    case 'retry':
      if (failedStages.value[0]) retryMutation.mutate(failedStages.value[0].key)
      break
    case 'review':
      activeTab.value = 'analysis'
      break
    case 'production':
      goProject()
      break
    default:
      void refresh()
  }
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

/** 资产匹配（V5）：提案只做建议，正式身份与使用关系必须人工确认 */
const assetQuery = useQuery({
  queryKey: ['episode-asset-proposals', episodeId],
  queryFn: () => listAssetProposals(episodeId.value),
  enabled: computed(() => Boolean(episodeId.value)),
})

const assetMatching = computed(() => assetQuery.data.value?.matching ?? null)
const assetProposals = computed(() => assetQuery.data.value?.proposals ?? [])

const ACTION_LABEL: Record<string, string> = {
  reuse_existing: '建议复用已有资产',
  add_variant: '建议新增变体',
  create_shared: '建议新增公共资产',
  keep_episode_local: '建议保留本集临时',
  unresolved: '待确认',
  ignore: '忽略',
}
const ACTION_ORDER = ['reuse_existing', 'add_variant', 'create_shared', 'keep_episode_local', 'unresolved']
const CONFIDENCE_LABEL: Record<string, string> = {
  high: '高置信',
  medium: '中等置信',
  low: '低置信',
}
const MATCHING_LABEL: Record<string, string> = {
  not_started: '尚未匹配',
  review: '待审核',
  confirmed: '已处理',
  stale: '需重算',
  failed: '匹配失败',
}
const TYPE_LABEL: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}
const assetMatchingStatusKind = computed(() => {
  const s = assetMatching.value?.status ?? 'not_started'
  if (s === 'failed') return 'failed' as const
  if (s === 'review') return 'pending' as const
  if (s === 'confirmed') return 'succeeded' as const
  if (s === 'stale') return 'stale' as const
  return 'locked' as const
})

const groupedProposals = computed(() => {
  const groups: Array<{ action: string; label: string; items: typeof assetProposals.value }> = []
  for (const action of ACTION_ORDER) {
    const items = assetProposals.value.filter(
      (p) => p.proposed_action === action && (p.status === 'proposed' || p.status === 'stale'),
    )
    if (items.length) groups.push({ action, label: ACTION_LABEL[action] ?? action, items })
  }
  return groups
})
const handledProposals = computed(() =>
  assetProposals.value.filter((p) => p.status === 'confirmed' || p.status === 'rejected'),
)
const isStaleMatching = computed(() => assetMatching.value?.status === 'stale')

const assetSync = useMutation({
  mutationFn: () => syncEpisodeAssets(episodeId.value),
  onSuccess: (r) => {
    message.success(
      `已登记 ${r.registered_series_assets} 个连续集资产、${r.registered_episode_refs} 条本集使用记录`,
    )
    void assetQuery.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '同步失败'),
})

const generateAssets = useMutation({
  mutationFn: () => generateAssetProposals(episodeId.value),
  onSuccess: (r) => {
    if (!r.generated && !r.updated) message.info(r.note)
    else message.success(`已生成 ${r.generated} 条、刷新 ${r.updated} 条资产匹配提案`)
    void assetQuery.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '生成匹配失败'),
})

const recheckAssets = useMutation({
  mutationFn: () => recheckAssetProposals(episodeId.value),
  onSuccess: (r) => {
    message.success(`已按最新资产库重算：生成 ${r.generated} 条、刷新 ${r.updated} 条`)
    void assetQuery.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '重算失败'),
})

const confirmAsset = useMutation({
  mutationFn: (p: { proposalId: string; decision: Parameters<typeof confirmAssetProposal>[2] }) =>
    confirmAssetProposal(episodeId.value, p.proposalId, {
      expected_asset_library_version: assetMatching.value?.asset_library_version ?? null,
      content_hash: assetMatching.value?.content_hash ?? null,
      ...p.decision,
    }),
  onSuccess: (r) => {
    const action = ACTION_LABEL[r.action] ?? r.action
    message.success(`已确认：${action}`)
    void assetQuery.refetch()
  },
  onError: (err: any) => {
    if (err?.code === 'series_asset_library_version_conflict') {
      message.warning('系列资产库已更新，已为你刷新匹配结果，请重试')
      void recheckAssets.mutate()
      return
    }
    message.error(err?.message ?? '确认失败')
  },
})

const rejectAsset = useMutation({
  mutationFn: (proposalId: string) =>
    rejectAssetProposal(episodeId.value, proposalId, { reason: '用户在审核时拒绝' }),
  onSuccess: () => {
    message.success('已拒绝该候选，未建立任何关联')
    void assetQuery.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '拒绝失败'),
})

const batchConfirmAssets = useMutation({
  mutationFn: () =>
    confirmAssetProposalsBatch(episodeId.value, {
      expected_asset_library_version: assetMatching.value?.asset_library_version ?? null,
      content_hash: assetMatching.value?.content_hash ?? null,
    }),
  onSuccess: (r) => {
    if (r.failed) message.warning(`已确认 ${r.confirmed} 条，${r.failed} 条需逐条处理`)
    else message.success(`已确认 ${r.confirmed} 条安全项`)
    void assetQuery.refetch()
  },
  onError: (err: any) => {
    if (err?.code === 'series_asset_library_version_conflict') {
      message.warning('系列资产库已更新，已为你刷新匹配结果，请重试')
      void recheckAssets.mutate()
      return
    }
    message.error(err?.message ?? '批量确认失败')
  },
})

function confirmReuse(proposalId: string, seriesAssetId: string) {
  confirmAsset.mutate({
    proposalId,
    decision: { action: 'reuse_existing', series_asset_id: seriesAssetId },
  })
}

function confirmVariant(proposalId: string) {
  confirmAsset.mutate({ proposalId, decision: { action: 'add_variant' } })
}

function confirmCreateShared(proposalId: string, forceNew = false) {
  confirmAsset.mutate({
    proposalId,
    decision: { action: 'create_shared', force_new_identity: forceNew },
  })
}

function confirmKeepLocal(proposalId: string) {
  confirmAsset.mutate({ proposalId, decision: { action: 'keep_episode_local' } })
}

function candidatePayloadText(proposalId: string, key: string): string {
  const p = assetProposals.value.find((row) => row.proposal_id === proposalId)
  const value = p?.candidate_payload?.[key]
  return typeof value === 'string' ? value : ''
}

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
    else message.success(`已合并为连续集资料 v${data.bible_version}，历史版本保留`)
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
  <SeriesShell :series-id="seriesId" active="episodes">
    <n-spin :show="analysisQuery.isFetching.value || scriptQuery.isFetching.value">
      <header class="page-head">
        <div class="ep-nav">
          <n-button text size="tiny" class="back-link" @click="goEpisodes">← 剧集列表</n-button>
          <span class="ep-switch">
            <n-button
              size="tiny"
              secondary
              :disabled="!prevEpisode"
              @click="goEpisode(prevEpisode)"
            >
              上一集
            </n-button>
            <n-button
              size="tiny"
              secondary
              :disabled="!nextEpisode"
              @click="goEpisode(nextEpisode)"
            >
              下一集
            </n-button>
          </span>
        </div>
        <div class="head-row">
          <div class="head-text">
            <h2 class="ep-title-main">
              第 {{ episode?.episode_number ?? '?' }} 集
              <span v-if="episode?.title" class="ep-title">{{ episode.title }}</span>
            </h2>
          </div>
          <div class="head-actions">
            <n-button
              v-if="script?.exists"
              secondary
              :loading="startMutation.isPending.value"
              :disabled="isAnalyzing"
              @click="startMutation.mutate()"
            >
              {{ analysisReady || isAnalyzing ? '重新分析' : '分析本集' }}
            </n-button>
            <n-button
              v-if="episode?.project_id && episodeConfirmed"
              type="primary"
              @click="goProject"
            >
              进入视频制作
            </n-button>
          </div>
        </div>
      </header>

      <!-- 本集流程：四步进度 -->
      <ol class="steps" aria-label="本集流程">
        <li v-for="(s, i) in steps" :key="s.key" class="step" :class="`is-${s.state}`">
          <span class="step-index" aria-hidden="true">{{ s.state === 'done' ? '✓' : i + 1 }}</span>
          <span class="step-label">{{ s.label }}</span>
        </li>
      </ol>

      <!-- 下一步：整页唯一主操作，随状态推进 -->
      <section class="next-bar" :class="`is-${nextStep.kind}`">
        <div class="next-main">
          <span class="next-eyebrow">{{ nextStep.kind === 'running' ? '分析进行中' : '下一步' }}</span>
          <b class="next-title">{{ nextStep.title }}</b>
          <p class="next-desc">{{ nextStep.desc }}</p>

          <!-- 分析中：阶段进度 + 计时 + 自动刷新 -->
          <div v-if="isAnalyzing" class="run-box">
            <div
              class="run-bar"
              role="progressbar"
              :aria-valuenow="progressPct"
              aria-valuemin="0"
              aria-valuemax="100"
            >
              <i :style="{ width: `${progressPct}%` }" />
            </div>
            <div class="run-meta">
              <span>{{ finishedCount }} / {{ stages.length }} 阶段完成</span>
              <span>已用时 {{ elapsedText }}</span>
              <span class="auto-refresh">每 3 秒自动刷新</span>
            </div>
            <ul class="stage-grid">
              <li v-for="st in sortedStages" :key="st.key" class="stage" :class="`is-${st.state}`">
                <span class="stage-dot" aria-hidden="true" />
                <span class="stage-name">{{ st.name }}</span>
                <span class="stage-note">{{ st.note }}</span>
              </li>
            </ul>
          </div>

          <div v-else-if="failedStages.length" class="fail-row">
            <StatusTag status="failed" :label="`${failedStages.map((s) => s.name).join('、')} 失败`" />
            <span class="hint">其余阶段结果已保留，重试只补失败项。</span>
          </div>
        </div>
        <div class="next-side">
          <n-button
            type="primary"
            :loading="nextStep.kind === 'analyze' && startMutation.isPending.value"
            @click="runNext"
          >
            {{ nextStep.cta }}
          </n-button>
        </div>
      </section>

      <div class="workspace-grid">
        <div class="workspace-main">
      <n-tabs type="line" animated v-model:value="activeTab">
        <!-- 剧本：只读展示用户原文 -->
        <n-tab-pane name="script" tab="剧本">
          <div v-if="!script?.exists" class="empty-block">
            <p>本集还没有提交剧本。</p>
            <n-button
              type="primary"
              @click="router.push({ name: 'series-episode-submit', params: { id: seriesId }, query: { episodeId, number: String(episode?.episode_number ?? '') } })"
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
            <template v-if="isAnalyzing">
              <p class="empty-title">正在分析本集…</p>
              <p class="hint">
                已用时 {{ elapsedText }} · 页面每 3 秒自动刷新，完成后会自动切到结果，无需手动操作。
              </p>
              <div class="run-bar slim" role="progressbar" :aria-valuenow="progressPct">
                <i :style="{ width: `${progressPct}%` }" />
              </div>
              <ul class="stage-grid">
                <li v-for="st in sortedStages" :key="st.key" class="stage" :class="`is-${st.state}`">
                  <span class="stage-dot" aria-hidden="true" />
                  <span class="stage-name">{{ st.name }}</span>
                  <span class="stage-note">{{ st.note }}</span>
                </li>
              </ul>
            </template>
            <template v-else>
              <p>还没有分析结果。</p>
              <n-button
                v-if="script?.exists"
                type="primary"
                :loading="startMutation.isPending.value"
                @click="startMutation.mutate()"
              >
                分析本集
              </n-button>
            </template>
          </div>
          <template v-else>
            <!-- 三路就绪度已移到右侧「本集状态」栏，这里只呈现内容 -->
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
                  确认选中项并合并为连续集资料
                </n-button>
              </div>
              <p class="hint">
                确认后生成新的连续集资料版本，旧版本保留。人物同名不会自动合并，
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

        <!-- 资产匹配（V5）：提案只做建议，正式身份与使用关系必须人工确认 -->
        <n-tab-pane name="assets" tab="资产">
          <div class="asset-block">
            <div class="asset-head">
              <StatusTag
                :status="assetMatchingStatusKind"
                :label="`匹配：${MATCHING_LABEL[assetMatching?.status ?? 'not_started'] ?? '未匹配'}`"
              />
              <span v-if="assetMatching" class="hint">
                资产库 v{{ assetMatching.asset_library_version }} ·
                待审 {{ assetMatching.pending }} / 共 {{ assetMatching.total }}
              </span>
              <n-button
                size="small"
                secondary
                :loading="generateAssets.isPending.value"
                :disabled="!script?.exists"
                @click="generateAssets.mutate()"
              >
                生成 / 刷新匹配
              </n-button>
              <n-button
                v-if="isStaleMatching"
                size="small"
                type="primary"
                secondary
                :loading="recheckAssets.isPending.value"
                @click="recheckAssets.mutate()"
              >
                按最新资产库重算
              </n-button>
              <n-button
                size="small"
                quaternary
                :loading="assetSync.isPending.value"
                :disabled="!episode?.project_id"
                @click="assetSync.mutate()"
              >
                同步本集项目资产
              </n-button>
            </div>
            <p class="hint">
              匹配只做建议：同名不代表同一身份，正式复用必须由你确认。确认复用后会在本集项目生成
              一条引用行（冻结当时的资产版本），不会改动其他集已完成的引用。
            </p>

            <div v-if="!assetProposals.length" class="empty-block">
              <p>本集还没有资产候选。</p>
              <p class="hint">先完成本集分析，再点「生成 / 刷新匹配」。</p>
            </div>
            <template v-else>
              <section
                v-for="group in groupedProposals"
                :key="group.action"
                class="proposal-group"
              >
                <h3 class="group-title">{{ group.label }}（{{ group.items.length }}）</h3>
                <div
                  v-for="p in group.items"
                  :key="p.proposal_id"
                  class="asset-proposal"
                >
                  <div class="proposal-line">
                    <b class="candidate-name">{{ p.candidate_name }}</b>
                    <span class="type-tag">{{ TYPE_LABEL[p.candidate_type] }}</span>
                    <span class="confidence" :class="p.confidence">
                      {{ CONFIDENCE_LABEL[p.confidence] }}
                    </span>
                    <span v-if="p.target" class="target-tag">
                      → {{ p.target.canonical_name }}
                    </span>
                    <span v-if="p.status === 'stale'" class="stale-tag">匹配已过期</span>
                  </div>
                  <p v-if="p.reason" class="reason">{{ p.reason }}</p>
                  <p
                    v-if="candidatePayloadText(p.proposal_id, 'costume')"
                    class="meta-line"
                  >
                    本集造型：{{ candidatePayloadText(p.proposal_id, 'costume') }}
                  </p>
                  <div v-if="p.evidence_refs.length" class="evidence-list">
                    <blockquote
                      v-for="(ev, i) in p.evidence_refs"
                      :key="i"
                      class="evidence"
                      :class="{ unlocated: !ev.located }"
                    >
                      “{{ ev.quote }}”
                    </blockquote>
                  </div>
                  <div class="proposal-ops">
                    <template v-if="p.proposed_action === 'reuse_existing' && p.target">
                      <n-button
                        size="tiny"
                        type="primary"
                        secondary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmReuse(p.proposal_id, p.target.series_asset_id)"
                      >
                        确认复用「{{ p.target.canonical_name }}」
                      </n-button>
                    </template>
                    <template v-else-if="p.proposed_action === 'add_variant'">
                      <n-button
                        size="tiny"
                        type="primary"
                        secondary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmVariant(p.proposal_id)"
                      >
                        新增变体并复用
                      </n-button>
                      <n-button
                        v-if="p.target"
                        size="tiny"
                        quaternary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmReuse(p.proposal_id, p.target.series_asset_id)"
                      >
                        直接复用现有视觉
                      </n-button>
                    </template>
                    <template v-else-if="p.proposed_action === 'create_shared'">
                      <n-button
                        size="tiny"
                        type="primary"
                        secondary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmCreateShared(p.proposal_id)"
                      >
                        确认为系列公共资产
                      </n-button>
                      <n-button
                        size="tiny"
                        quaternary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmKeepLocal(p.proposal_id)"
                      >
                        改为本集临时
                      </n-button>
                    </template>
                    <template v-else-if="p.proposed_action === 'keep_episode_local'">
                      <n-button
                        size="tiny"
                        secondary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmKeepLocal(p.proposal_id)"
                      >
                        确认保留为本集临时
                      </n-button>
                      <n-button
                        size="tiny"
                        quaternary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmCreateShared(p.proposal_id)"
                      >
                        仍登记为公共资产
                      </n-button>
                    </template>
                    <template v-else>
                      <n-button
                        v-for="c in p.candidate_targets"
                        :key="c.series_asset_id"
                        size="tiny"
                        secondary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmReuse(p.proposal_id, c.series_asset_id)"
                      >
                        合并到「{{ c.canonical_name }}」
                      </n-button>
                      <n-button
                        size="tiny"
                        quaternary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmCreateShared(p.proposal_id, true)"
                      >
                        标记为不同实体
                      </n-button>
                      <n-button
                        size="tiny"
                        quaternary
                        :loading="confirmAsset.isPending.value"
                        @click="confirmKeepLocal(p.proposal_id)"
                      >
                        保留为本集临时
                      </n-button>
                    </template>
                    <button
                      type="button"
                      class="retry-link"
                      :disabled="rejectAsset.isPending.value"
                      @click="rejectAsset.mutate(p.proposal_id)"
                    >
                      拒绝
                    </button>
                  </div>
                </div>
              </section>

              <div v-if="handledProposals.length" class="handled-row">
                已处理 {{ handledProposals.length }} 条候选（确认 / 拒绝），正式系列资产见资产库。
              </div>

              <div v-if="groupedProposals.length" class="batch-row">
                <n-button
                  type="primary"
                  :loading="batchConfirmAssets.isPending.value"
                  @click="batchConfirmAssets.mutate()"
                >
                  批量确认安全项
                </n-button>
                <span class="hint">
                  只覆盖高置信复用与单集临时；新增/变体/歧义项必须逐条处理。
                </span>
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
            <template v-else-if="!episodeConfirmed">
              <div class="meta-row">
                <span>制作状态：{{ episode.production_status }}</span>
                <span>制作解析：{{ PROJECT_PARSE_LABEL[episode.project_parse_status] ?? episode.project_parse_status }}</span>
              </div>
              <p class="hint">
                本集分析尚未确认。先回到「分析结果」确认剧情事实与世界观 / 人物，确认后才能进入项目工作台制作。
              </p>
            </template>
            <template v-else>
              <div class="meta-row">
                <span>制作状态：{{ episode.production_status }}</span>
                <span>制作解析：{{ PROJECT_PARSE_LABEL[episode.project_parse_status] ?? episode.project_parse_status }}</span>
              </div>
              <p class="hint">
                视频制作与剧情确认互相独立：第 N 集还在生成或失败，都不影响提交并分析第 N+1 集。
              </p>
              <n-button type="primary" @click="goProject">进入项目工作台</n-button>
            </template>
          </div>
        </n-tab-pane>
      </n-tabs>
      </div>

      <aside class="workspace-rail" aria-label="本集状态">
        <div class="rail-score">
          <span class="rail-score-label">本集完成度</span>
          <span class="rail-score-dots" aria-hidden="true">
            <i
              v-for="i in episodeProgress.total"
              :key="i"
              :class="{ 'is-done': i <= episodeProgress.done }"
            />
          </span>
          <span class="rail-score-value">{{ episodeProgress.done }}/{{ episodeProgress.total }}</span>
        </div>
        <section class="rail-block">
          <h3 class="rail-title">本集分析</h3>
          <ul class="rail-list">
            <li class="rail-item">
              <span class="rail-label">制作解析</span>
              <StatusTag
                :status="view?.readiness.project_parse.ready ? 'succeeded' : view?.readiness.project_parse.status === 'failed' ? 'failed' : view?.readiness.project_parse.status === 'analyzing' ? 'running' : 'locked'"
                :label="PROJECT_PARSE_LABEL[view?.readiness.project_parse.status ?? 'not_started'] ?? '未开始'"
              />
              <button
                v-if="view?.readiness.project_parse.status === 'failed'"
                type="button"
                class="retry-link"
                :disabled="retryMutation.isPending.value"
                @click="retryMutation.mutate('project_parse')"
              >
                重试
              </button>
              <button
                v-else-if="view?.readiness.project_parse.status === 'review' && episode?.project_id"
                type="button"
                class="retry-link"
                @click="router.push({ name: 'parse', params: { id: episode.project_id } })"
              >
                去确认
              </button>
            </li>
            <li class="rail-item">
              <span class="rail-label">剧情事实</span>
              <StatusTag
                :status="view?.readiness.narrative.confirmed ? 'succeeded' : view?.readiness.narrative.ready ? 'pending' : 'locked'"
                :label="view?.readiness.narrative.confirmed ? '已确认' : view?.readiness.narrative.ready ? '待确认' : '未就绪'"
              />
              <button
                v-if="['failed', 'stale', 'analysis_review'].includes(episode?.narrative_status ?? '')"
                type="button"
                class="retry-link"
                :disabled="retryMutation.isPending.value"
                @click="retryMutation.mutate('narrative')"
              >
                {{ episode?.narrative_status === 'failed' ? '重试' : '重新分析' }}
              </button>
            </li>
            <li class="rail-item">
              <span class="rail-label">世界观 / 人物</span>
              <StatusTag
                :status="view?.readiness.knowledge.confirmed ? 'succeeded' : view?.readiness.knowledge.ready ? 'pending' : 'locked'"
                :label="view?.readiness.knowledge.confirmed ? '已确认' : view?.readiness.knowledge.is_provisional ? '临时待审' : view?.readiness.knowledge.ready ? '待审核' : '未就绪'"
              />
              <button
                v-if="['knowledge_failed', 'knowledge_stale', 'knowledge_review', 'knowledge_provisional'].includes(episode?.knowledge_status ?? '')"
                type="button"
                class="retry-link"
                :disabled="retryMutation.isPending.value"
                @click="retryMutation.mutate('knowledge')"
              >
                {{ episode?.knowledge_status === 'knowledge_failed' ? '重试' : '重新提取' }}
              </button>
            </li>
            <li class="rail-item">
              <span class="rail-label">资产匹配</span>
              <StatusTag
                :status="assetMatchingStatusKind"
                :label="MATCHING_LABEL[assetMatching?.status ?? 'not_started'] ?? '未匹配'"
              />
              <span v-if="assetMatching?.pending" class="rail-count">
                {{ assetMatching.pending }} 条待审
              </span>
            </li>
            <li class="rail-item">
              <span class="rail-label">剧情连续性</span>
              <StatusTag
                :status="statusKind(episode?.continuity_status ?? 'not_checked')"
                :label="CONTINUITY_LABEL[episode?.continuity_status ?? 'not_checked'] ?? '未检查'"
              />
            </li>
          </ul>
          <ul v-if="railBlockers.length" class="rail-blockers">
            <li v-for="b in railBlockers" :key="b" class="rail-blocker">{{ b }}</li>
          </ul>
        </section>

        <section class="rail-block">
          <h3 class="rail-title">本集制作</h3>
          <p class="rail-meta">
            {{ PRODUCTION_LABEL[episode?.production_status ?? 'not_started'] ?? episode?.production_status }}
          </p>
          <n-button
            v-if="episode?.project_id"
            size="small"
            secondary
            block
            @click="goProject"
          >
            进入项目工作台
          </n-button>
        </section>

        <section class="rail-block">
          <h3 class="rail-title">快捷操作</h3>
          <div class="rail-actions">
            <n-button size="small" quaternary block @click="activeTab = 'assets'">
              审核资产匹配
            </n-button>
            <n-button size="small" quaternary block @click="activeTab = 'analysis'">
              查看分析结果
            </n-button>
            <n-button size="small" quaternary block @click="activeTab = 'script'">
              查看剧本原文
            </n-button>
          </div>
        </section>
      </aside>
      </div>
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
.ep-nav {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-bottom: var(--sp-2);
}
.ep-switch {
  display: inline-flex;
  gap: var(--sp-2);
}
.back-link {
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
.ep-title-main {
  margin: 0;
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 600;
  color: var(--text-primary);
}
.ep-title {
  margin-left: var(--sp-2);
  font-size: 16px;
  font-weight: 500;
  color: var(--text-secondary);
}
.head-actions {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

/* ===== 工作区双栏：左侧内容 + 右侧本集状态 ===== */
.workspace-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 280px;
  gap: var(--sp-6);
  align-items: start;
}
.workspace-main {
  min-width: 0;
}
.workspace-rail {
  position: sticky;
  top: var(--sp-4);
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.rail-block {
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
  box-shadow: var(--card-sheen);
}
.rail-score {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 0 var(--sp-1);
}
.rail-score-label {
  font-size: 12px;
  color: var(--text-tertiary);
}
.rail-score-dots {
  display: inline-flex;
  gap: 4px;
  margin-left: auto;
}
.rail-score-dots i {
  width: 18px;
  height: 3px;
  border-radius: 2px;
  background: var(--border-strong);
}
.rail-score-dots i.is-done {
  background: var(--state-success);
}
.rail-score-value {
  font-family: var(--font-mono);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}
.rail-title {
  margin: 0 0 var(--sp-2);
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.rail-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.rail-item {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  font-size: 12px;
}
.rail-label {
  min-width: 76px;
  color: var(--text-tertiary);
}
.rail-count {
  font-size: 11px;
  color: var(--state-warning);
}
.rail-blockers {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: var(--sp-2) 0 0;
  border-top: 1px dashed var(--border-subtle);
}
.rail-blocker {
  font-size: 11px;
  line-height: 1.55;
  color: var(--text-tertiary);
}
.rail-meta {
  margin: 0 0 var(--sp-2);
  font-size: 12px;
  color: var(--text-secondary);
}
.rail-actions {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
/* ===== 四步流程 ===== */
.steps {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--sp-2);
  margin: var(--sp-4) 0 0;
  padding: 0;
  list-style: none;
}
.step {
  position: relative;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding: 8px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-panel);
  font-size: 12px;
  color: var(--text-tertiary);
}
.step::after {
  content: '';
  position: absolute;
  top: 50%;
  right: -9px;
  width: 9px;
  height: 1px;
  background: var(--border-strong);
}
.step:last-child::after {
  display: none;
}
.step-index {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border: 1px solid var(--border-strong);
  border-radius: 50%;
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 1;
}
.step.is-done {
  color: var(--state-success);
  border-color: var(--success-line);
  background: var(--success-soft);
}
.step.is-done .step-index {
  border-color: var(--success-line);
}
.step.is-current {
  color: var(--text-primary);
  border-color: var(--brand-primary);
  background: var(--brand-soft);
  box-shadow: var(--card-sheen-strong);
}
.step.is-current .step-index {
  border-color: var(--brand-primary);
  color: var(--brand-hover);
  animation: step-pulse 1.8s ease-in-out infinite;
}
@keyframes step-pulse {
  0%,
  100% {
    box-shadow: 0 0 0 0 var(--brand-glow);
  }
  50% {
    box-shadow: 0 0 0 3px transparent;
  }
}
/* ===== 下一步主操作 ===== */
.next-bar {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-5);
  margin-top: var(--sp-3);
  padding: var(--sp-4) var(--sp-5);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--brand-primary);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
  box-shadow: var(--card-sheen);
}
.next-bar.is-retry {
  border-left-color: var(--danger);
}
.next-bar.is-review {
  border-left-color: var(--state-warning);
}
.next-bar.is-production {
  border-left-color: var(--state-success);
}
.next-main {
  flex: 1 1 auto;
  min-width: 0;
}
.next-side {
  flex: none;
  padding-top: 2px;
}
.next-eyebrow {
  display: block;
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--brand-hover);
}
.next-title {
  display: block;
  margin-top: 4px;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.next-desc {
  margin: 4px 0 0;
  max-width: 68ch;
  font-size: 12px;
  line-height: 1.65;
  color: var(--text-tertiary);
}
/* ===== 分析进度 ===== */
.run-box {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  margin-top: var(--sp-3);
}
.run-bar {
  position: relative;
  height: 4px;
  border-radius: var(--radius-pill);
  background: var(--neutral-soft);
  overflow: hidden;
}
.run-bar i {
  position: absolute;
  inset: 0 auto 0 0;
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--brand-gradient-line);
  transition: width 0.5s ease;
}
.run-bar.slim {
  width: min(420px, 100%);
  margin: var(--sp-3) auto 0;
}
.run-meta {
  display: flex;
  gap: var(--sp-3);
  flex-wrap: wrap;
  font-family: var(--font-mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}
.auto-refresh {
  color: var(--brand-hover);
}
.stage-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--sp-2);
  margin: 0;
  padding: 0;
  list-style: none;
  text-align: left;
}
.stage {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  padding: 6px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  font-size: 12px;
  color: var(--text-secondary);
}
.stage-dot {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--text-disabled);
}
.stage.is-done .stage-dot {
  background: var(--state-success);
}
.stage.is-review .stage-dot {
  background: var(--state-warning);
}
.stage.is-failed .stage-dot {
  background: var(--danger);
}
.stage.is-running {
  border-color: var(--brand-line);
  color: var(--text-primary);
}
.stage.is-running .stage-dot {
  background: var(--brand-primary);
  animation: stage-pulse 1.1s ease-in-out infinite;
}
@keyframes stage-pulse {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.35;
    transform: scale(0.7);
  }
}
.stage-note {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-tertiary);
}
.fail-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-3);
}
.empty-title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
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
  .workspace-grid {
    grid-template-columns: 1fr;
  }
  .workspace-rail {
    order: -1;
    flex-direction: row;
    flex-wrap: wrap;
  }
  .rail-block {
    flex: 1 1 220px;
  }
  .readiness {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 768px) {
  .char-fields {
    grid-template-columns: 1fr;
  }
  .head-actions {
    width: 100%;
  }
  .head-actions :deep(.n-button) {
    flex: 1 1 auto;
  }
  .steps {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .step:nth-child(2n)::after {
    display: none;
  }
  .next-bar {
    flex-direction: column;
    align-items: stretch;
  }
  .next-side :deep(.n-button) {
    width: 100%;
  }
  .stage-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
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

/* 资产匹配（V5） */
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
.proposal-group {
  border-top: 1px solid var(--border-subtle);
  padding-top: var(--sp-3);
}
.group-title {
  margin: 0 0 var(--sp-2);
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}
.asset-proposal {
  padding: var(--sp-3) 0;
  border-top: 1px solid var(--border-subtle);
}
.asset-proposal:first-of-type {
  border-top: none;
}
.proposal-line {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.candidate-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.type-tag,
.target-tag {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.target-tag {
  color: var(--brand-hover);
}
.confidence {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--text-secondary);
  background: var(--neutral-soft);
}
.confidence.high {
  color: var(--state-success);
  background: var(--success-soft);
}
.confidence.medium {
  color: var(--state-warning);
  background: var(--warning-soft);
}
.confidence.low {
  color: var(--text-tertiary);
  background: var(--muted-soft);
}
.stale-tag {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--state-warning);
  background: var(--warning-soft);
}
.reason,
.meta-line {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.meta-line {
  color: var(--text-tertiary);
}
.proposal-ops {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-2);
}
.handled-row,
.batch-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--text-tertiary);
}
.batch-row {
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
</style>
