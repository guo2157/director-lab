<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, NIcon, NInput, useMessage } from 'naive-ui'
import { ArrowForwardOutline } from '@vicons/ionicons5'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import { buildSeriesFlowSteps } from '@/components/series/seriesFlow'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import { apiUrl } from '@/api/client'
import {
  approveSeriesAsset,
  confirmSeriesEntities,
  decideEntityMerges,
  extractSeriesEntities,
  listNovelEpisodes,
  listSeriesEntities,
  renderSeriesAssets,
  updateSeriesEntity,
} from '@/api/seriesV3'
import type { BatchJobPayload, EntityVariantPayload, NovelEpisode, SeriesEntityItem } from '@/types/seriesV3'

/** 02 实体与资产：实体提取/确认/编辑与按实体出图/审核合并在一页。 */
const props = defineProps<{ seriesId: string }>()
const message = useMessage()
const queryClient = useQueryClient()
const router = useRouter()

const renderPollBoost = ref(false)
const hasActiveRender = ref(false)
const entitiesQuery = useQuery({
  queryKey: ['series-entities', computed(() => props.seriesId)],
  queryFn: () => listSeriesEntities(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
  // 有实体排队/出图或刚提交出图时轮询，保证卡片状态与图片自动刷新
  refetchInterval: computed(() =>
    hasActiveRender.value || renderPollBoost.value ? 3000 : false,
  ),
})
const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const entities = computed(() => entitiesQuery.data.value?.items ?? [])
watch(
  entities,
  (list) => {
    hasActiveRender.value = list.some(
      (e) => e.render_status || (e.variants ?? []).some((v) => v.render_status),
    )
  },
  { immediate: true },
)
const pendingMerges = computed(() => entitiesQuery.data.value?.pending_merges ?? [])
const episodes = computed(() => episodesQuery.data.value?.items ?? [])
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
const approvedCount = computed(() => entities.value.filter((e) => isApproved(e)).length)
const allConfirmed = computed(() => entities.value.length > 0 && draftCount.value === 0)

const railSteps = computed(() =>
  buildSeriesFlowSteps({ entities: entities.value.length }),
)
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.entities = '请先导入章节'
    locks.scripts = '请先导入章节'
    locks.production = '请先导入章节'
  } else if (!allConfirmed.value || pendingMerges.value.length > 0) {
    locks.scripts = '请先确认实体表'
    locks.production = '请先确认实体表并完成剧本'
  } else if (!episodes.value.some((e) => e.generation_status === 'confirmed')) {
    locks.production = '请先确认剧本'
  }
  return locks
})

/* ---------------- 提取 / 确认 ---------------- */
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
const extractDisabled = computed(() => !extractableEpisodes.value.length)
const extractHint = computed(() => {
  if (!withChapters.value.length) return '没有可提取的章节'
  if (!extractableEpisodes.value.length) return '全部章节已提取实体，无需重复提取'
  return ''
})

const extractJobId = ref<string | null>(null)
const extracting = ref(false)
const confirming = ref(false)

async function onExtract() {
  if (!withChapters.value.length) {
    message.warning('没有可提取的章节（请先导入或手写章节）')
    return
  }
  const targets = extractableEpisodes.value
  if (!targets.length) {
    message.info('全部章节已提取实体，无需重复提取')
    return
  }
  extracting.value = true
  try {
    const res = await extractSeriesEntities(
      props.seriesId,
      targets.map((e) => e.id),
    )
    if (res.job_id) {
      extractJobId.value = res.job_id
      const skipped = res.skipped ?? 0
      message.info(
        `已开始提取 ${res.episode_count ?? targets.length} 章实体${skipped ? `，跳过 ${skipped} 章已提取` : ''}`,
      )
    } else {
      message.info(`无需重复提取：${res.skipped ?? targets.length} 章已提取`)
    }
  } catch (e) {
    message.error(e instanceof Error ? e.message : '启动提取失败')
  } finally {
    extracting.value = false
  }
}

async function onExtractDone() {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: ['series-entities'] }),
    queryClient.invalidateQueries({ queryKey: ['series-novel-episodes'] }),
  ])
}

async function onConfirm() {
  if (pendingMerges.value.length) {
    message.warning('还有待确认的合并候选，请先处理完')
    return
  }
  confirming.value = true
  try {
    const res = await confirmSeriesEntities(props.seriesId)
    message.success(`已确认 ${res.confirmed} 个实体`)
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['series-entities'] }),
      queryClient.invalidateQueries({ queryKey: ['series-targets', props.seriesId] }),
    ])
  } catch (e) {
    message.error(e instanceof Error ? e.message : '确认失败')
  } finally {
    confirming.value = false
  }
}

/* ---------------- 合并决策 ---------------- */
const decidingId = ref<string | null>(null)

async function decideMerge(
  mergeId: string,
  pair: [string, string],
  decision: 'merge' | 'different',
) {
  decidingId.value = mergeId
  try {
    await decideEntityMerges(props.seriesId, [{ pair, decision }])
    message.success(decision === 'merge' ? '已合并为一个实体' : '已标记为不是同一个')
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '处理失败')
  } finally {
    decidingId.value = null
  }
}

/* ---------------- 编辑实体 ---------------- */
const editingId = ref<string | null>(null)
const editName = ref('')
const editAppearance = ref('')
const editAliases = ref('')
const savingEdit = ref(false)

function startEdit(entity: SeriesEntityItem) {
  editingId.value = entity.id
  editName.value = entity.canonical_name
  editAppearance.value = entity.appearance ?? ''
  editAliases.value = (entity.aliases ?? []).join('、')
}
function cancelEdit() {
  editingId.value = null
}
async function saveEdit(entity: SeriesEntityItem) {
  savingEdit.value = true
  try {
    const res = await updateSeriesEntity(props.seriesId, entity.id, {
      canonical_name: editName.value.trim() || undefined,
      appearance: editAppearance.value,
      aliases: editAliases.value
        .split(/[、,，]/)
        .map((s) => s.trim())
        .filter(Boolean),
    })
    if (res.stale_affected.length) {
      message.warning(`已保存；相关 ${res.stale_affected.length} 集被标记过期`)
    } else {
      message.success('实体已更新')
    }
    editingId.value = null
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '保存失败')
  } finally {
    savingEdit.value = false
  }
}

/* ---------------- 出图与审核 ---------------- */
const assetGateReason = computed(() => {
  if (!entities.value.length) return ''
  if (pendingMerges.value.length) return '请先处理待确认的合并候选'
  if (!allConfirmed.value) return '请先确认实体表'
  if (!episodes.value.length) return '请先导入章节'
  return ''
})
const assetGate = computed(() => Boolean(assetGateReason.value))

const selectedAssetIds = ref<string[]>([])
const selectedVariantIds = ref<string[]>([])
const selectedAssetSet = computed(() => new Set(selectedAssetIds.value))
const selectedVariantSet = computed(() => new Set(selectedVariantIds.value))
const selectedTotal = computed(() => selectedAssetIds.value.length + selectedVariantIds.value.length)
function canRenderEntity(e: SeriesEntityItem) {
  return !e.canonical_asset_id && !e.approved_asset_version && !e.asset_id && !e.render_status
}
function canRenderVariant(v: EntityVariantPayload) {
  return !v.project_asset_id && !v.render_status
}
const renderableAssetIds = computed(
  () => entities.value.filter(canRenderEntity).map((e) => e.id),
)
const renderableVariantIds = computed(() =>
  entities.value.flatMap((e) => (e.variants ?? []).filter(canRenderVariant).map((v) => v.id)),
)
const selectableTotal = computed(
  () => renderableAssetIds.value.length + renderableVariantIds.value.length,
)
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
function toggleVariant(id: string, checked: boolean) {
  if (checked) {
    if (!selectedVariantSet.value.has(id)) selectedVariantIds.value = [...selectedVariantIds.value, id]
  } else {
    selectedVariantIds.value = selectedVariantIds.value.filter((x) => x !== id)
  }
}
function toggleSelectAll() {
  if (allSelected.value) {
    selectedAssetIds.value = []
    selectedVariantIds.value = []
    return
  }
  selectedAssetIds.value = renderableAssetIds.value
  selectedVariantIds.value = renderableVariantIds.value
}
// 实体状态变化（已出图/进入排队）后，自动清理不可再选中的项
watch(entities, (list) => {
  const okAssets = new Set(list.filter(canRenderEntity).map((e) => e.id))
  const okVariants = new Set(
    list.flatMap((e) => (e.variants ?? []).filter(canRenderVariant).map((v) => v.id)),
  )
  if (selectedAssetIds.value.some((id) => !okAssets.has(id))) {
    selectedAssetIds.value = selectedAssetIds.value.filter((id) => okAssets.has(id))
  }
  if (selectedVariantIds.value.some((id) => !okVariants.has(id))) {
    selectedVariantIds.value = selectedVariantIds.value.filter((id) => okVariants.has(id))
  }
})

function assetImageUrl(assetId: string | null, version?: number | null) {
  if (!assetId) return ''
  const suffix = version ? `?v=${version}` : ''
  return apiUrl(`/assets/${assetId}/file${suffix}`)
}
function mainImage(e: SeriesEntityItem) {
  return assetImageUrl(e.canonical_asset_id ?? e.asset_id, e.canonical_asset_version ?? e.approved_asset_version)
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
  if (isApproved(e)) return { status: 'succeeded', label: `已入公共库 v${e.approved_asset_version}` }
  if (hasCandidate(e)) return { status: 'pending', label: '待入库' }
  if (e.render_status === 'rendering') return { status: 'running', label: '出图中' }
  if (e.render_status === 'queued') return { status: 'pending', label: '排队中' }
  return { status: 'locked', label: '未出图' }
}
function variantRenderLabel(v: EntityVariantPayload) {
  if (v.project_asset_id) return `存入公共资产库 v${v.asset_version ?? 1}`
  if (v.render_status === 'rendering') return '出图中'
  if (v.render_status === 'queued') return '排队中'
  return ''
}
function variantImage(v: { project_asset_id: string | null; asset_version: number | null }) {
  return v.project_asset_id ? assetImageUrl(v.project_asset_id, v.asset_version) : ''
}
function usedIn(e: SeriesEntityItem) {
  if (!e.source_chapters.length) return '—'
  return `第 ${e.source_chapters.join('、')} 集`
}
function hasNewVersion(e: SeriesEntityItem) {
  return Boolean(e.episode_refs?.some((r) => r.has_new_version))
}

const assetJobId = ref<string | null>(null)
const jobActive = ref(false)
const submitting = ref(false)

async function onRender() {
  if (!selectedTotal.value) return
  submitting.value = true
  try {
    const res = await renderSeriesAssets(props.seriesId, {
      series_asset_ids: selectedAssetIds.value,
      variant_ids: selectedVariantIds.value,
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
    selectedVariantIds.value = []
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '出图任务创建失败')
  } finally {
    submitting.value = false
  }
}

async function onApproveEntity(e: SeriesEntityItem) {
  try {
    const res = await approveSeriesAsset(props.seriesId, e.id, e.canonical_asset_version ?? null)
    message.success(`已存入公共资产库 v${res.approved_version}，已同步 ${res.affected_episodes.length} 集引用`)
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (err) {
    message.error(err instanceof Error ? err.message : '存入公共资产库失败')
  }
}

async function onApproveVariant(variantId: string, version: number | null) {
  try {
    const res = await approveSeriesAsset(props.seriesId, variantId, version)
    message.success(`造型已存入公共资产库 v${res.approved_version}，已同步 ${res.affected_episodes.length} 集引用`)
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (err) {
    message.error(err instanceof Error ? err.message : '存入公共资产库失败')
  }
}

async function onAssetJobDone(_job: BatchJobPayload) {
  const active = ['queued', 'running'].includes(_job.status)
  jobActive.value = active
  if (!active) renderPollBoost.value = false
  await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
}
function onAssetJobRetried(job: BatchJobPayload) {
  assetJobId.value = job.id
  jobActive.value = true
}

function typeLabel(type: string) {
  return type === 'character' ? '角色' : type === 'scene' ? '场景' : '道具'
}
function statusLabel(status: string) {
  if (status === 'confirmed') return '已确认'
  if (status === 'draft') return '待确认'
  if (status === 'merged') return '已合并'
  return '已归档'
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="production" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="entities" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <header class="page-head">
          <div class="head-copy">
            <h2 class="section-title">实体与资产</h2>
            <div class="summary-row" aria-label="实体概况">
              <span>实体总数 <strong>{{ entities.length }}</strong></span>
              <span>已确认 <strong>{{ confirmedCount }}</strong></span>
              <span>待确认 <strong :class="{ 'is-warn': draftCount > 0 }">{{ draftCount }}</strong></span>
              <span>已入公共库 <strong>{{ approvedCount }}</strong></span>
            </div>
          </div>
          <div class="head-actions">
            <n-button
              size="small"
              :loading="extracting"
              :disabled="extractDisabled"
              :title="extractHint || undefined"
              secondary
              @click="onExtract"
            >
              {{ extractDisabled && entities.length ? '实体已提取' : `逐章提取实体${extractableEpisodes.length && entities.length ? `（${extractableEpisodes.length}）` : ''}` }}
            </n-button>
            <n-button
              v-if="allConfirmed"
              size="small"
              secondary
              type="primary"
              @click="router.push({ name: 'series-scripts', params: { id: seriesId } })"
            >
              下一步：生成剧本
              <n-icon :component="ArrowForwardOutline" :size="14" />
            </n-button>
            <n-button
              v-else
              size="small"
              type="primary"
              :loading="confirming"
              :disabled="!entities.length || pendingMerges.length > 0"
              :title="pendingMerges.length ? '还有待确认的合并候选' : undefined"
              @click="onConfirm"
            >
              确认实体表
            </n-button>
          </div>
        </header>

        <BatchJobPanel
          v-if="extractJobId"
          :series-id="seriesId"
          :job-id="extractJobId"
          @done="onExtractDone"
          @retried="(j) => (extractJobId = j.id)"
          @close="extractJobId = null"
        />

        <EmptyState
          v-if="!entities.length"
          title="还没有实体"
          description="点击「逐章提取实体」开始。"
          compact
        />

        <section v-if="pendingMerges.length" class="panel-card merge-card" aria-label="待确认合并组">
          <h3 class="block-title">
            待确认合并
            <span class="count-chip is-warn">{{ pendingMerges.length }}</span>
          </h3>
          <ul class="merge-list">
            <li v-for="m in pendingMerges" :key="m.id" class="merge-item">
              <div class="merge-compare">
                <div class="merge-side">
                  <span class="side-name">{{ m.entity_a.canonical_name }}</span>
                  <span class="muted">{{ typeLabel(m.entity_a.asset_type) }} · 章节 {{ m.entity_a.source_chapters.join('、') || '—' }}</span>
                  <span class="side-desc">{{ m.entity_a.appearance || '（暂无外形描述）' }}</span>
                  <span v-if="m.entity_a.aliases.length" class="muted">别名：{{ m.entity_a.aliases.join('、') }}</span>
                </div>
                <div class="merge-vs" aria-hidden="true">VS</div>
                <div class="merge-side">
                  <span class="side-name">{{ m.entity_b.canonical_name }}</span>
                  <span class="muted">{{ typeLabel(m.entity_b.asset_type) }} · 章节 {{ m.entity_b.source_chapters.join('、') || '—' }}</span>
                  <span class="side-desc">{{ m.entity_b.appearance || '（暂无外形描述）' }}</span>
                  <span v-if="m.entity_b.aliases.length" class="muted">别名：{{ m.entity_b.aliases.join('、') }}</span>
                </div>
              </div>
              <div class="merge-meta">
                <StatusTag
                  :status="m.verdict === 'same' ? 'pending' : 'locked'"
                  :label="m.verdict === 'same' ? 'LLM 判断：可能同一' : 'LLM 判断：不确定'"
                />
                <span class="muted">{{ m.reason }}</span>
              </div>
              <div class="merge-actions">
                <n-button
                  size="small"
                  type="primary"
                  :loading="decidingId === m.id"
                  @click="decideMerge(m.id, [m.entity_a.id, m.entity_b.id], 'merge')"
                >
                  合并
                </n-button>
                <n-button
                  size="small"
                  secondary
                  :disabled="decidingId === m.id"
                  @click="decideMerge(m.id, [m.entity_a.id, m.entity_b.id], 'different')"
                >
                  不是同一个
                </n-button>
              </div>
            </li>
          </ul>
        </section>

        <section v-if="entities.length" class="asset-toolbar panel-card" aria-label="资产出图操作">
          <template v-if="!assetGate">
            <div class="toolbar-left">
              <span class="muted">
                已选 <strong :class="{ 'is-active': selectedTotal > 0 }">{{ selectedTotal }}</strong> 项
              </span>
              <n-button
                size="small"
                secondary
                :disabled="(!selectableTotal && !allSelected) || jobActive"
                :aria-pressed="allSelected"
                @click="toggleSelectAll"
              >
                {{ allSelected ? '全部清除' : '全选' }}
              </n-button>
            </div>
            <n-button
              type="primary"
              size="small"
              :loading="submitting"
              :disabled="!selectedTotal || jobActive"
              @click="onRender"
            >
              出图（{{ selectedTotal }}）
            </n-button>
          </template>
          <p v-else class="gate-line">{{ assetGateReason }}</p>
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
              :class="{
                'is-editing': editingId === e.id,
                'is-selected': selectedAssetSet.has(e.id),
              }"
            >
              <div class="card-main">
                <n-checkbox
                  :checked="selectedAssetSet.has(e.id)"
                  :disabled="assetGate || !canRenderEntity(e)"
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
                    <StatusTag
                      :status="e.entity_status === 'confirmed' ? 'succeeded' : 'pending'"
                      :label="statusLabel(e.entity_status)"
                    />
                    <StatusTag
                      :status="renderTag(e).status"
                      :label="renderTag(e).label"
                    />
                    <StatusTag v-if="hasNewVersion(e)" status="stale" label="有新版本" />
                  </div>
                  <p class="line"><span class="k">别名：</span>{{ e.aliases.length ? e.aliases.join('、') : '—' }}</p>
                  <p class="line"><span class="k">外形：</span>{{ e.appearance || '—' }}</p>
                  <p class="line"><span class="k">出场：</span>{{ usedIn(e) }}</p>
                  <p v-if="e.episode_refs?.length" class="line">
                    <span class="k">各集快照：</span>
                    <span v-for="r in e.episode_refs" :key="r.episode_id" class="ref-chip">
                      第{{ r.episode_number }}集 v{{ r.snapshot_version }}
                      <em v-if="r.has_new_version">（有新版本）</em>
                    </span>
                  </p>
                  <div v-if="hasCandidate(e) || editingId !== e.id" class="card-actions">
                    <n-button
                      v-if="hasCandidate(e)"
                      size="small"
                      type="primary"
                      @click="onApproveEntity(e)"
                    >
                      存入公共资产库 v{{ e.canonical_asset_version }}
                    </n-button>
                    <n-button
                      v-if="editingId !== e.id"
                      size="small"
                      quaternary
                      @click="startEdit(e)"
                    >
                      编辑
                    </n-button>
                  </div>
                </div>
              </div>

              <template v-if="editingId === e.id">
                <div class="edit-grid">
                  <label class="field-label" for="entity-name">标准名</label>
                  <n-input id="entity-name" v-model:value="editName" size="small" />
                  <label class="field-label" for="entity-aliases">别名（顿号/逗号分隔）</label>
                  <n-input id="entity-aliases" v-model:value="editAliases" size="small" />
                  <label class="field-label" for="entity-appearance">外形描述</label>
                  <n-input
                    id="entity-appearance"
                    v-model:value="editAppearance"
                    type="textarea"
                    :autosize="{ minRows: 2, maxRows: 6 }"
                  />
                </div>
                <div class="entity-actions">
                  <n-button size="small" :disabled="savingEdit" @click="cancelEdit">取消</n-button>
                  <n-button size="small" type="primary" :loading="savingEdit" @click="saveEdit(e)">
                    保存
                  </n-button>
                </div>
              </template>

              <div v-if="e.variants.length" class="variant-list">
                <div v-for="v in e.variants" :key="v.id" class="variant-row">
                  <n-checkbox
                    :checked="selectedVariantSet.has(v.id)"
                    :disabled="assetGate || !canRenderVariant(v)"
                    :aria-label="`选择 ${e.canonical_name} 造型 ${v.name} 出图`"
                    @update:checked="(checked: boolean) => toggleVariant(v.id, checked)"
                  />
                  <div class="variant-thumb">
                    <img
                      v-if="variantImage(v)"
                      :src="variantImage(v)"
                      :alt="`${e.canonical_name} ${v.name}`"
                      loading="lazy"
                    />
                    <span v-else class="thumb-empty">造型</span>
                  </div>
                  <div class="variant-info">
                    <span class="variant-name">造型：{{ v.name }}</span>
                    <span v-if="v.description" class="muted">{{ v.description }}</span>
                  </div>
                  <n-button
                    v-if="v.project_asset_id"
                    size="small"
                    secondary
                    type="primary"
                    @click="onApproveVariant(v.id, v.asset_version)"
                  >
                    {{ variantRenderLabel(v) }}
                  </n-button>
                  <StatusTag
                    v-else-if="v.render_status"
                    :status="v.render_status === 'rendering' ? 'running' : 'pending'"
                    :label="variantRenderLabel(v)"
                  />
                </div>
              </div>
            </article>
          </div>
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
.muted {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.block-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0 0 var(--sp-3);
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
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
.merge-card {
  margin-bottom: var(--sp-4);
  border-color: var(--warning-line);
}
.merge-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.merge-item {
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}
.merge-compare {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  gap: var(--sp-3);
  align-items: stretch;
}
.merge-side {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.side-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.side-desc {
  font-size: 12px;
  color: var(--text-secondary);
}
.merge-vs {
  align-self: center;
  padding: 2px 7px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  background: var(--bg-panel);
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.merge-meta {
  margin-top: var(--sp-2);
}
.asset-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin: var(--sp-4) 0;
  padding: var(--sp-3) var(--sp-4);
}
.toolbar-left {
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
.gate-line {
  margin: 0;
  color: var(--state-warning);
  font-size: 12px;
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
.entity-card.is-editing {
  grid-column: 1 / -1;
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
.thumb img,
.variant-thumb img {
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
.ref-chip {
  display: inline-block;
  margin: 2px 4px 0 0;
  padding: 0 6px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border-subtle);
  font-size: 11px;
  color: var(--text-secondary);
}
.ref-chip em {
  font-style: normal;
  color: var(--state-warning);
}
.edit-grid {
  display: grid;
  grid-template-columns: 92px minmax(0, 1fr);
  gap: var(--sp-2);
  align-items: center;
}
.field-label {
  font-size: 12px;
  color: var(--text-tertiary);
}
.entity-actions {
  justify-content: flex-end;
}
.variant-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  border-top: 1px solid var(--border-subtle);
  padding-top: var(--sp-2);
}
.variant-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.variant-thumb {
  width: 42px;
  height: 56px;
  flex: 0 0 auto;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
}
.variant-info {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.variant-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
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
  .merge-compare {
    grid-template-columns: minmax(0, 1fr);
  }
  .merge-vs {
    display: none;
  }
  .edit-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 480px) {
  .thumb {
    width: 64px;
    height: 86px;
  }
  .head-actions .n-button,
  .card-actions .n-button {
    min-height: 28px;
  }
}
</style>
