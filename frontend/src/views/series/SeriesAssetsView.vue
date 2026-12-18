<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, NIcon, useMessage } from 'naive-ui'
import { ArrowForwardOutline } from '@vicons/ionicons5'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import { buildSeriesFlowSteps } from '@/components/series/seriesFlow'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import { apiUrl } from '@/api/client'
import {
  approveSeriesAsset,
  confirmSeriesEntities,
  decideEntityMerges,
  extractSeriesEntities,
  getWorkspaceSummary,
  listNovelEpisodes,
  listSeriesEntities,
  renderSeriesAssets,
} from '@/api/seriesV3'
import type {
  BatchJobPayload,
  NovelEpisode,
  SeriesEntityItem,
  WorkspaceSummary,
} from '@/types/seriesV3'

/**
 * 03 公共资产出图：实体表由系统自动提取并确认（对用户隐藏），
 * 页面直接展示全部角色 / 场景 / 道具的出图与入库；
 * 全部入库后该步骤才算完成，才能进入「分析与制作」。
 */
const props = defineProps<{ seriesId: string }>()
const message = useMessage()
const queryClient = useQueryClient()
const router = useRouter()

const renderPollBoost = ref(false)
const hasActiveRender = ref(false)
const extractActive = ref(false)
const entitiesQuery = useQuery({
  queryKey: ['series-entities', computed(() => props.seriesId)],
  queryFn: () => listSeriesEntities(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
  // 有实体排队/出图、自动提取或刚提交出图时轮询，保证卡片状态与图片自动刷新
  refetchInterval: computed(() =>
    hasActiveRender.value || renderPollBoost.value || extractActive.value ? 3000 : false,
  ),
})
const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const workspaceQuery = useQuery<WorkspaceSummary>({
  queryKey: ['series-workspace', computed(() => props.seriesId)],
  queryFn: () => getWorkspaceSummary(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
  // 出图/入库或自动提取进行中同步刷新就绪度，保证进度条与下一步入口自动解锁
  refetchInterval: computed(() =>
    hasActiveRender.value || renderPollBoost.value || extractActive.value ? 3000 : false,
  ),
})

const entities = computed(() => entitiesQuery.data.value?.items ?? [])
const pendingMerges = computed(() => entitiesQuery.data.value?.pending_merges ?? [])
const episodes = computed<NovelEpisode[]>(() => episodesQuery.data.value?.items ?? [])
const workspaceEpisodes = computed(() => workspaceQuery.data.value?.episodes ?? [])
const readiness = computed(() => workspaceQuery.data.value?.asset_readiness ?? null)
const hasConfirmedScript = computed(() =>
  episodes.value.some((e) => e.generation_status === 'confirmed'),
)
const withChapters = computed(() => episodes.value.filter((e) => (e.chapter_text || '').trim()))

const groups = computed(() => {
  const types: Array<'character' | 'scene' | 'prop'> = ['character', 'scene', 'prop']
  return types.map((type) => ({
    type,
    label: type === 'character' ? '角色' : type === 'scene' ? '场景' : '道具',
    items: entities.value.filter((e) => e.asset_type === type),
  }))
})
const draftCount = computed(() => entities.value.filter((e) => e.entity_status === 'draft').length)
const confirmedCount = computed(() => entities.value.filter((e) => e.entity_status === 'confirmed').length)
const allConfirmed = computed(() => entities.value.length > 0 && draftCount.value === 0)
const approvedCount = computed(
  () => entities.value.filter((e) => Boolean(e.approved_asset_version)).length,
)
const allApproved = computed(
  () => entities.value.length > 0 && approvedCount.value === entities.value.length,
)

// 实体表自动提取并确认（对用户隐藏）：章节存在未提取内容时自动入队
watch(
  entities,
  (list) => {
    hasActiveRender.value = list.some((e) => Boolean(e.render_status))
  },
  { immediate: true },
)

/* ---------------- 阶段门禁与流程 ---------------- */
const entityGateReason = computed(() => {
  if (!episodes.value.length) return '请先在「导入与章节」导入或手写章节'
  if (!withChapters.value.length) return '章节正文为空，请先在「导入与章节」补全章节内容'
  // 基线门通过后永久解锁：后续自动提取、合并与增量实体均不阻塞本页
  if (readiness.value?.gate_passed) return ''
  if (extracting.value || extractActive.value || confirming.value) {
    return '正在自动提取并确认实体表，请稍候…'
  }
  if (!entities.value.length) return '尚未提取到实体，请检查章节内容后重试'
  if (pendingMerges.value.length || !allConfirmed.value) return '正在自动确认实体表，请稍候…'
  return ''
})
const entityGate = computed(() => Boolean(entityGateReason.value))

const assetsReady = computed(() => {
  if (readiness.value?.gate_passed) return true
  if (readiness.value) return readiness.value.ready
  return allConfirmed.value && allApproved.value && pendingMerges.value.length === 0
})
const progress = computed(() => {
  const r = readiness.value
  if (r) {
    return {
      total: r.baseline_total ?? r.total,
      confirmed: r.baseline_confirmed ?? r.confirmed,
      approved: r.baseline_approved ?? r.approved,
      pendingApproval: r.baseline_pending_approval ?? r.pending_approval,
      unrendered: r.baseline_unrendered ?? r.unrendered,
      incrementalPending: r.incremental_pending ?? 0,
    }
  }
  return {
    total: entities.value.length,
    confirmed: confirmedCount.value,
    approved: approvedCount.value,
    pendingApproval: entities.value.filter(hasCandidate).length,
    unrendered: entities.value.filter(
      (e) => !e.canonical_asset_id && !e.asset_id,
    ).length,
    incrementalPending: 0,
  }
})
const assetsStepCount = computed(() => {
  const p = progress.value
  if (readiness.value?.gate_passed && !p.total) return '已完成'
  return p.total ? `${p.approved}/${p.total}` : undefined
})
const approvedPercent = computed(() => {
  const p = progress.value
  if (assetsReady.value) return 100
  if (!p.total) return 0
  // 已有新候选待入库时不能显示 100%，只有真正就绪才算完成
  const raw = Math.round((p.approved / p.total) * 100)
  return Math.min(99, raw)
})

const railSteps = computed<FlowStep[]>(() =>
  buildSeriesFlowSteps({
    import: episodes.value.length,
    scripts: episodes.value.filter((e) => e.generation_status === 'confirmed').length,
    assets: assetsStepCount.value,
    production: workspaceEpisodes.value.filter((e) => e.project_parse_status === 'confirmed').length,
  }),
)
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.scripts = '请先导入章节'
    locks.production = '请先导入章节'
    return locks
  }
  if (entityGate.value) {
    locks.production = '请先完成实体表并确认剧本'
    return locks
  }
  if (!hasConfirmedScript.value) {
    locks.production = '请先确认剧本'
  } else if (!assetsReady.value) {
    locks.production = '请先完成公共资产出图并存入公共资产库'
  }
  return locks
})

const nextTarget = computed<{ label: string; to: 'series-episodes' | 'series-scripts' } | null>(() => {
  if (!assetsReady.value) return null
  if (hasConfirmedScript.value) return { label: '下一步：分析与制作', to: 'series-episodes' }
  return { label: '下一步：确认剧本', to: 'series-scripts' }
})

/* ---------------- 实体自动提取与确认（对用户隐藏实体表） ---------------- */
function hasCurrentExtraction(ep: NovelEpisode) {
  const data = ep.entity_extraction
  if (!data || typeof data !== 'object' || !Object.keys(data).length) return false
  const stored = typeof data.chapter_hash === 'string' ? data.chapter_hash : ''
  if (stored) return stored === (ep.chapter_hash ?? '')
  return !data.chapter_changed
}
const extractableEpisodes = computed(() =>
  withChapters.value.filter((e) => !hasCurrentExtraction(e)),
)

const extractJobId = ref<string | null>(null)
const extracting = ref(false)
const confirming = ref(false)
const extractPaused = ref(false)
const autoSignature = ref('')

async function refreshAll() {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: ['series-entities'] }),
    queryClient.invalidateQueries({ queryKey: ['series-novel-episodes'] }),
    queryClient.invalidateQueries({ queryKey: ['series-workspace'] }),
  ])
}

async function autoExtractIfNeeded() {
  if (extracting.value || extractActive.value || extractJobId.value || extractPaused.value) return
  if (!withChapters.value.length) return
  const targets = extractableEpisodes.value
  if (!targets.length) return
  extracting.value = true
  try {
    const res = await extractSeriesEntities(
      props.seriesId,
      targets.map((e) => e.id),
    )
    if (res.job_id) {
      extractJobId.value = res.job_id
      extractActive.value = true
    }
  } catch {
    /* 自动提取失败不打断页面，稍后可手动重试 */
  } finally {
    extracting.value = false
  }
}

async function onExtract() {
  if (!withChapters.value.length) {
    message.warning('没有可提取的章节（请先导入或手写章节）')
    return
  }
  if (extractableEpisodes.value.length) {
    extractPaused.value = false
    extractJobId.value = null
    await autoExtractIfNeeded()
    if (!extractJobId.value && !extracting.value) {
      message.info('全部章节已提取实体，无需重复提取')
    }
    return
  }
  // 章节均已提取但实体表未确认：直接触发自动确认
  extractPaused.value = false
  await autoConfirmIfNeeded()
}

async function onExtractDone(job: BatchJobPayload) {
  extractActive.value = false
  await refreshAll()
  if ((job.progress?.failed ?? 0) > 0) {
    extractPaused.value = true
  } else {
    extractJobId.value = null
  }
}

async function autoConfirmIfNeeded() {
  if (confirming.value) return
  if (!entities.value.length) return
  if (!pendingMerges.value.length && allConfirmed.value) return
  confirming.value = true
  try {
    if (pendingMerges.value.length) {
      // 与后端一致：same 自动合并，其余（unsure）自动驳回
      await decideEntityMerges(
        props.seriesId,
        pendingMerges.value.map((m) => ({
          pair: [m.entity_a.id, m.entity_b.id] as [string, string],
          decision: m.verdict === 'same' ? 'merge' : 'different',
        })),
      )
    }
    await confirmSeriesEntities(props.seriesId)
    await refreshAll()
  } catch {
    /* 自动确认失败不打断页面，轮询/重试会再次触发 */
  } finally {
    confirming.value = false
  }
}

// 章节变化（新增/改写）后：有未提取章节则自动提取，有未确认/待合并实体则自动确认
watch(
  () => extractableEpisodes.value.map((e) => `${e.id}:${e.chapter_hash ?? ''}`).join(','),
  (signature) => {
    if (signature !== autoSignature.value) {
      autoSignature.value = signature
      extractPaused.value = false
    }
    if (episodesQuery.data.value) void autoExtractIfNeeded()
  },
  { immediate: true },
)
watch(
  () => [entities.value, pendingMerges.value, allConfirmed.value] as const,
  () => {
    if (extractActive.value && !extractableEpisodes.value.length) {
      extractActive.value = false
    }
    if (entitiesQuery.data.value && !extractActive.value) void autoConfirmIfNeeded()
  },
  { immediate: true },
)

/* ---------------- 选择与出图 ---------------- */
const selectedAssetIds = ref<string[]>([])
const selectedAssetSet = computed(() => new Set(selectedAssetIds.value))
const selectedTotal = computed(() => selectedAssetIds.value.length)
function canRenderEntity(e: SeriesEntityItem) {
  return !e.canonical_asset_id && !e.approved_asset_version && !e.asset_id && !e.render_status
}
const renderableAssetIds = computed(() => entities.value.filter(canRenderEntity).map((e) => e.id))
const selectableTotal = computed(() => renderableAssetIds.value.length)
const allSelected = computed(
  () => selectableTotal.value > 0 && selectedTotal.value >= selectableTotal.value,
)

function toggleAsset(id: string, checked: boolean) {
  if (checked) {
    if (!selectedAssetSet.value.has(id)) selectedAssetIds.value = [...selectedAssetIds.value, id]
  } else {
    selectedAssetIds.value = selectedAssetIds.value.filter((x) => x !== id)
  }
}
function toggleSelectAll() {
  if (allSelected.value) {
    selectedAssetIds.value = []
    return
  }
  selectedAssetIds.value = renderableAssetIds.value
}
// 实体状态变化（已出图/进入排队）后，自动清理不可再选中的项
watch(entities, (list) => {
  const okAssets = new Set(list.filter(canRenderEntity).map((e) => e.id))
  if (selectedAssetIds.value.some((id) => !okAssets.has(id))) {
    selectedAssetIds.value = selectedAssetIds.value.filter((id) => okAssets.has(id))
  }
})

function assetImageUrl(assetId: string | null, version?: number | null) {
  if (!assetId) return ''
  const suffix = version ? `&v=${version}` : ''
  return apiUrl(`/assets/${assetId}/file?thumb=true${suffix}`)
}
function mainImage(e: SeriesEntityItem) {
  return assetImageUrl(
    e.canonical_asset_id ?? e.asset_id,
    e.canonical_asset_version ?? e.approved_asset_version,
  )
}
function hasCandidate(e: SeriesEntityItem) {
  return Boolean(e.canonical_asset_id) && e.canonical_asset_version !== e.approved_asset_version
}
function isApproved(e: SeriesEntityItem) {
  return Boolean(e.approved_asset_version)
}
function renderTag(e: SeriesEntityItem): {
  status: 'succeeded' | 'pending' | 'running' | 'locked'
  label: string
} {
  if (hasCandidate(e)) return { status: 'pending', label: '待入库' }
  if (isApproved(e)) return { status: 'succeeded', label: `已入公共资产库 v${e.approved_asset_version}` }
  if (e.render_status === 'rendering') return { status: 'running', label: '出图中' }
  if (e.render_status === 'queued') return { status: 'pending', label: '排队中' }
  return { status: 'locked', label: '未出图' }
}
function usedIn(e: SeriesEntityItem) {
  if (!e.source_chapters.length) return '—'
  return `第 ${e.source_chapters.join('、')} 集`
}
function typeLabel(type: string) {
  return type === 'character' ? '角色' : type === 'scene' ? '场景' : '道具'
}

/* ---------------- 出图 / 入库 ---------------- */
const pendingApprovalCount = computed(() => entities.value.filter(hasCandidate).length)
const assetJobId = ref<string | null>(null)
const jobActive = ref(false)
const submitting = ref(false)
const approvingAll = ref(false)

async function onRender() {
  if (!selectedTotal.value) return
  submitting.value = true
  try {
    const res = await renderSeriesAssets(props.seriesId, {
      series_asset_ids: selectedAssetIds.value,
    })
    if (res.job_id) {
      assetJobId.value = res.job_id
      jobActive.value = true
      renderPollBoost.value = true
      message.info(
        `已入队 ${res.item_count ?? selectedTotal.value} 个出图任务${res.skipped ? `，跳过 ${res.skipped} 个已出图/在途项` : ''}`,
      )
    } else {
      renderPollBoost.value = false
      message.info(`无需重复出图：${res.skipped ?? 0} 项已出图或正在排队`)
    }
    selectedAssetIds.value = []
    await refreshAll()
  } catch (e) {
    message.error(e instanceof Error ? e.message : '出图任务创建失败')
  } finally {
    submitting.value = false
  }
}

async function onApproveEntity(e: SeriesEntityItem) {
  try {
    const res = await approveSeriesAsset(props.seriesId, e.id, e.canonical_asset_version ?? null)
    const synced = res.affected_episodes?.length ?? 0
    message.success(
      synced > 0
        ? `已存入公共资产库 v${res.approved_version}，已同步 ${synced} 集引用`
        : `已存入公共资产库 v${res.approved_version}`,
    )
    await refreshAll()
  } catch (err) {
    message.error(err instanceof Error ? err.message : '存入公共资产库失败')
  }
}

async function onApproveAll() {
  if (approvingAll.value) return
  const targets = entities.value.filter(hasCandidate)
  if (!targets.length) return
  approvingAll.value = true
  let ok = 0
  let failed = 0
  let synced = 0
  for (const entity of targets) {
    try {
      const res = await approveSeriesAsset(props.seriesId, entity.id, entity.canonical_asset_version ?? null)
      ok += 1
      synced += res.affected_episodes?.length ?? 0
    } catch {
      failed += 1
    }
  }
  approvingAll.value = false
  await refreshAll()
  if (failed) {
    message.warning(`已存入公共资产库 ${ok} 项，${failed} 项失败，请重试`)
  } else if (synced > 0) {
    message.success(`已存入公共资产库 ${ok} 项，已同步 ${synced} 集引用`)
  } else {
    message.success(`已存入公共资产库 ${ok} 项`)
  }
}

async function onAssetJobDone(_job: BatchJobPayload) {
  const active = ['queued', 'running'].includes(_job.status)
  jobActive.value = active
  if (!active) renderPollBoost.value = false
  await refreshAll()
}
function onAssetJobRetried(job: BatchJobPayload) {
  assetJobId.value = job.id
  jobActive.value = true
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="production" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="assets" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <header class="page-head">
          <div class="head-copy">
            <h2 class="section-title">公共资产出图</h2>
            <p class="page-desc">
              系统会自动提取并确认角色 / 场景 / 道具；为全部实体出图并存入公共资产库后，各集统一复用同一批形象，不再每集重复出图。
            </p>
          </div>
          <div class="head-actions">
            <n-button
              v-if="nextTarget"
              size="small"
              type="primary"
              @click="router.push({ name: nextTarget.to, params: { id: seriesId } })"
            >
              {{ nextTarget.label }}
              <n-icon :component="ArrowForwardOutline" :size="14" />
            </n-button>
            <n-button
              v-else-if="entityGate && withChapters.length"
              size="small"
              type="primary"
              :loading="extracting || confirming"
              @click="onExtract"
            >
              {{ entities.length && !extractableEpisodes.length ? '重新确认实体表' : '重新提取实体' }}
            </n-button>
          </div>
        </header>

        <section
          v-if="progress.total > 0 || readiness?.gate_passed"
          class="readiness-card panel-card"
          aria-label="公共资产入库进度"
        >
          <div class="readiness-top">
            <h3 class="block-title">公共资产库入库进度</h3>
            <span class="readiness-pct">{{ approvedPercent }}%</span>
          </div>
          <div
            class="progress-track"
            role="progressbar"
            :aria-valuenow="approvedPercent"
            aria-valuemin="0"
            aria-valuemax="100"
            aria-label="已存入公共资产库进度"
          >
            <span class="progress-fill" :style="{ width: `${approvedPercent}%` }" />
          </div>
          <div class="summary-row" aria-label="公共资产概况">
            <span>实体总数 <strong>{{ progress.total }}</strong></span>
            <span>已确认 <strong>{{ progress.confirmed }}</strong></span>
            <span>已入库 <strong>{{ progress.approved }}</strong></span>
            <span :class="{ 'is-warn': progress.pendingApproval > 0 }">待入库 <strong>{{ progress.pendingApproval }}</strong></span>
            <span :class="{ 'is-warn': progress.unrendered > 0 }">未出图 <strong>{{ progress.unrendered }}</strong></span>
          </div>
          <p class="readiness-hint">
            <template v-if="entityGate">{{ entityGateReason }}</template>
            <template v-else-if="readiness?.gate_passed">
              基线已完成<template v-if="(readiness?.incremental_pending ?? 0) > 0">；增量待处理 {{ readiness?.incremental_pending }}（不影响进入下一步）</template>
            </template>
            <template v-else-if="assetsReady">全部实体已存入公共资产库，可以进入下一步。</template>
            <template v-else-if="progress.pendingApproval > 0">
              还有 {{ progress.pendingApproval }} 项已出图待入库，点击「全部存入公共资产库」完成审核。
            </template>
            <template v-else>
              还有 {{ progress.unrendered }} 项未出图，全选后点击「出图」。
            </template>
          </p>
        </section>

        <BatchJobPanel
          v-if="extractJobId"
          :series-id="seriesId"
          :job-id="extractJobId"
          @done="onExtractDone"
          @retried="(j) => (extractJobId = j.id)"
          @close="extractJobId = null"
        />

        <section v-if="entityGate && !extractJobId" class="panel-card gate-card" aria-label="前置条件">
          <p class="gate-line">{{ entityGateReason }}</p>
          <n-button
            v-if="withChapters.length"
            size="small"
            type="primary"
            :loading="extracting || confirming"
            @click="onExtract"
          >
            {{ entities.length && !extractableEpisodes.length ? '重新确认实体表' : '重新提取实体' }}
            <n-icon :component="ArrowForwardOutline" :size="14" />
          </n-button>
        </section>

        <template v-else-if="!entityGate">
            <section class="asset-toolbar panel-card" aria-label="公共资产出图操作">
              <div class="toolbar-left">
                <span class="muted">
                  已选 <strong :class="{ 'is-active': selectedTotal > 0 }">{{ selectedTotal }}</strong> 项
                </span>
                <n-button
                  size="small"
                  secondary
                  :disabled="(!selectableTotal && !allSelected) || jobActive || approvingAll"
                  :aria-pressed="allSelected"
                  @click="toggleSelectAll"
                >
                  {{ allSelected ? '全部清除' : '全选' }}
                </n-button>
              </div>
              <div class="toolbar-actions">
                <n-button
                  v-if="pendingApprovalCount > 0"
                  size="small"
                  secondary
                  type="primary"
                  :loading="approvingAll"
                  :disabled="jobActive"
                  @click="onApproveAll"
                >
                  全部存入公共资产库（{{ pendingApprovalCount }}）
                </n-button>
                <n-button
                  type="primary"
                  size="small"
                  :loading="submitting"
                  :disabled="!selectedTotal || jobActive || approvingAll"
                  @click="onRender"
                >
                  出图（{{ selectedTotal }}）
                </n-button>
              </div>
            </section>

            <BatchJobPanel
              v-if="assetJobId"
              :series-id="seriesId"
              :job-id="assetJobId"
              @done="onAssetJobDone"
              @retried="onAssetJobRetried"
              @close="assetJobId = null"
            />

            <section v-for="g in groups" :key="g.type" class="entity-group">
              <h3 class="group-title">
                {{ g.label }} <span class="count-chip">{{ g.items.length }}</span>
              </h3>
              <p v-if="!g.items.length" class="muted">暂无{{ g.label }}</p>
              <div v-else class="entity-grid">
                <article
                  v-for="e in g.items"
                  :key="e.id"
                  class="entity-card panel-card"
                  :class="{ 'is-selected': selectedAssetSet.has(e.id) }"
                >
                  <div class="card-main">
                    <n-checkbox
                      :checked="selectedAssetSet.has(e.id)"
                      :disabled="!canRenderEntity(e)"
                      :aria-label="`选择 ${e.canonical_name} 出图`"
                      @update:checked="(v: boolean) => toggleAsset(e.id, v)"
                    />
                    <div class="thumb">
                      <img
                        v-if="mainImage(e)"
                        :src="mainImage(e)"
                        :alt="`${e.canonical_name} 主形象`"
                        loading="lazy"
                      />
                      <span v-else class="thumb-empty">{{ typeLabel(e.asset_type) }}</span>
                    </div>
                    <div class="card-info">
                      <div class="card-title-row">
                        <strong class="entity-name">{{ e.canonical_name }}</strong>
                        <StatusTag :status="renderTag(e).status" :label="renderTag(e).label" />
                      </div>
                      <p class="line"><span class="k">外形：</span>{{ e.appearance || '—' }}</p>
                      <p class="line"><span class="k">出场：</span>{{ usedIn(e) }}</p>
                      <div v-if="hasCandidate(e)" class="card-actions">
                        <n-button
                          size="small"
                          type="primary"
                          :disabled="approvingAll"
                          @click="onApproveEntity(e)"
                        >
                          存入公共资产库 v{{ e.canonical_asset_version }}
                        </n-button>
                      </div>
                    </div>
                  </div>

                </article>
              </div>
            </section>
        </template>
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
.page-desc {
  margin: 0;
  max-width: 640px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.head-actions,
.card-actions,
.entity-actions,
.merge-meta,
.merge-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.readiness-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
  padding: var(--sp-4);
}
.readiness-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
}
.block-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0;
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.readiness-pct {
  font-family: var(--font-mono);
  font-size: 15px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--brand-hover);
}
.progress-track {
  height: 6px;
  border-radius: var(--radius-pill);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  overflow: hidden;
}
.progress-fill {
  display: block;
  height: 100%;
  border-radius: var(--radius-pill);
  background: var(--brand-gradient);
  transition: width var(--transition-fast);
}
.summary-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2) var(--sp-5);
  font-size: 12px;
  color: var(--text-secondary);
}
.summary-row strong {
  font-family: var(--font-mono);
  font-size: 14px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
}
.summary-row strong.is-warn {
  color: var(--state-warning);
}
.readiness-hint {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.gate-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
  padding: var(--sp-4);
}
.gate-line {
  margin: 0;
  color: var(--state-warning);
  font-size: 12px;
}
.asset-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-bottom: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
}
.toolbar-left,
.toolbar-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.toolbar-left strong {
  font-family: var(--font-mono);
  font-size: 14px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
  transition: color var(--transition-fast);
}
.toolbar-left strong.is-active {
  color: var(--brand-hover);
}
.muted {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.count-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  padding: 0 6px;
  line-height: 18px;
  border-radius: var(--radius-pill);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 500;
  color: var(--text-secondary);
}
.count-chip.is-warn {
  color: var(--state-warning);
  border-color: var(--warning-line);
  background: var(--warning-soft);
}
.group-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: var(--sp-4) 0 var(--sp-2);
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.entity-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  gap: var(--sp-3);
}
.entity-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  padding: var(--sp-3);
  min-width: 0;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast);
}
.entity-card:hover {
  border-color: var(--border-strong);
}
.entity-card.is-selected {
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.entity-card.is-selected .entity-name {
  color: var(--brand-hover);
}
.card-main {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-3);
  min-width: 0;
}
.card-main > .n-checkbox {
  margin-top: 3px;
}
.thumb {
  width: 76px;
  height: 102px;
  flex: 0 0 auto;
  border-radius: var(--radius);
  border: 1px solid var(--border-subtle);
  background: var(--bg-sunken);
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: border-color var(--transition-fast);
}
.entity-card.is-selected .thumb {
  border-color: var(--brand-line);
}
.thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.thumb-empty {
  font-size: 11px;
  color: var(--text-tertiary);
}
.card-info {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.card-title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.entity-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  transition: color var(--transition-fast);
}
.line {
  margin: 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}
.k {
  color: var(--text-tertiary);
}
.card-actions {
  margin-top: var(--sp-1);
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 768px) {
  .entity-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .readiness-card {
    padding: var(--sp-3);
  }
}
@media (max-width: 480px) {
  .thumb {
    width: 64px;
    height: 86px;
  }
  .head-actions .n-button,
  .card-actions .n-button,
  .toolbar-actions .n-button {
    min-height: 28px;
  }
}
</style>
