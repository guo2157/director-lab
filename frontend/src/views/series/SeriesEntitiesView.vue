<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, NInput, useMessage } from 'naive-ui'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import { buildSeriesFlowSteps } from '@/components/series/seriesFlow'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import { apiUrl } from '@/api/client'
import { getSeries } from '@/api/series'
import {
  approveSeriesAsset,
  confirmSeriesEntities,
  decideEntityMerges,
  extractSeriesEntities,
  listNovelEpisodes,
  listSeriesEntities,
  renderSeriesAssets,
  syncSeriesRefs,
  undoEntityMerge,
  updateSeriesEntity,
} from '@/api/seriesV3'
import type { BatchJobPayload, SeriesEntityItem } from '@/types/seriesV3'

/** 02 实体与资产：实体提取/确认/编辑与按实体出图/审核合并在一页。 */
const props = defineProps<{ seriesId: string }>()
const message = useMessage()
const queryClient = useQueryClient()
const router = useRouter()

const entitiesQuery = useQuery({
  queryKey: ['series-entities', computed(() => props.seriesId)],
  queryFn: () => listSeriesEntities(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})
const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const seriesQuery = useQuery({
  queryKey: ['series-targets', computed(() => props.seriesId)],
  queryFn: () => getSeries(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})

const entities = computed(() => entitiesQuery.data.value?.items ?? [])
const pendingMerges = computed(() => entitiesQuery.data.value?.pending_merges ?? [])
const exactMerges = computed(() => entitiesQuery.data.value?.exact_merges ?? [])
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
const bookSummary = computed(() => (seriesQuery.data.value?.book_summary || '').trim())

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
const extractJobId = ref<string | null>(null)
const extracting = ref(false)
const confirming = ref(false)

async function onExtract() {
  if (!withChapters.value.length) {
    message.warning('没有可提取的章节（请先导入或手写章节）')
    return
  }
  extracting.value = true
  try {
    const res = await extractSeriesEntities(
      props.seriesId,
      withChapters.value.map((e) => e.id),
    )
    extractJobId.value = res.job_id
    message.info('已开始逐章提取实体')
  } catch (e) {
    message.error(e instanceof Error ? e.message : '启动提取失败')
  } finally {
    extracting.value = false
  }
}

async function onExtractDone() {
  await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
}

async function onConfirm() {
  if (pendingMerges.value.length) {
    message.warning('还有待确认的合并候选，请先处理完')
    return
  }
  confirming.value = true
  try {
    const res = await confirmSeriesEntities(props.seriesId)
    message.success(`已确认 ${res.confirmed} 个实体${res.book_summary ? '，已生成全书梗概' : ''}`)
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

async function onUndoExact(mergeId: string) {
  try {
    await undoEntityMerge(props.seriesId, mergeId)
    message.success('已撤销合并')
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '撤销失败')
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
const unrendered = computed(() => entities.value.filter((e) => !isApproved(e) && !hasCandidate(e)))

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
function selectUnrendered() {
  selectedAssetIds.value = unrendered.value.map((e) => e.id)
}
function clearSelection() {
  selectedAssetIds.value = []
  selectedVariantIds.value = []
}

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
    assetJobId.value = res.job_id
    jobActive.value = true
    message.info(`已入队 ${res.item_count ?? selectedTotal.value} 个出图任务（渲染队列串行执行）`)
  } catch (e) {
    message.error(e instanceof Error ? e.message : '出图任务创建失败')
  } finally {
    submitting.value = false
  }
}

async function onSyncRefs() {
  try {
    const res = await syncSeriesRefs(props.seriesId, null)
    assetJobId.value = res.job_id
    jobActive.value = true
    message.info('已开始同步公共库新版本快照到各集')
  } catch (e) {
    message.error(e instanceof Error ? e.message : '同步任务创建失败')
  }
}

async function onApproveEntity(e: SeriesEntityItem) {
  try {
    const res = await approveSeriesAsset(props.seriesId, e.id, e.canonical_asset_version ?? null)
    message.success(`已审核通过 v${res.approved_version}，已同步 ${res.affected_episodes.length} 集引用`)
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (err) {
    message.error(err instanceof Error ? err.message : '审核失败')
  }
}

async function onApproveVariant(variantId: string, version: number | null) {
  try {
    const res = await approveSeriesAsset(props.seriesId, variantId, version)
    message.success(`变体已审核通过 v${res.approved_version}，已同步 ${res.affected_episodes.length} 集引用`)
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (err) {
    message.error(err instanceof Error ? err.message : '审核失败')
  }
}

async function onAssetJobDone(_job: BatchJobPayload) {
  jobActive.value = ['queued', 'running'].includes(_job.status)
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
          <div>
            <h2 class="section-title">02 实体与资产</h2>
            <p class="lead">
              提取并确认实体后即可直接出图；审核通过的图片进入公共资产库，分析与制作时按名字自动引用。
            </p>
          </div>
          <div class="head-actions">
            <n-button :loading="extracting" secondary @click="onExtract">
              逐章提取实体（{{ withChapters.length }} 章）
            </n-button>
            <n-button
              type="primary"
              :loading="confirming"
              :disabled="!entities.length || pendingMerges.length > 0 || allConfirmed"
              :title="pendingMerges.length ? '还有待确认的合并候选' : undefined"
              @click="onConfirm"
            >
              {{ allConfirmed ? '实体表已确认' : '确认实体表' }}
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

        <div class="summary-row">
          <span>实体总数 <strong>{{ entities.length }}</strong></span>
          <span>已确认 <strong>{{ confirmedCount }}</strong></span>
          <span>待确认 <strong>{{ draftCount }}</strong></span>
          <span>已审核入公共库 <strong>{{ approvedCount }}</strong></span>
          <span>
            书梗概：
            <span class="muted">{{ bookSummary ? '已生成' : '确认实体表后生成' }}</span>
          </span>
        </div>
        <details v-if="bookSummary" class="book-summary">
          <summary>查看全书梗概</summary>
          <p>{{ bookSummary }}</p>
        </details>

        <EmptyState
          v-if="!entities.length"
          title="还没有实体"
          description="点击「逐章提取实体」，每次只把一章交给 LLM，提取标准名、别名、外形与本章摘要。"
          compact
        />

        <section v-if="pendingMerges.length" class="panel-card merge-card" aria-label="待确认合并组">
          <h3 class="block-title">待确认合并（{{ pendingMerges.length }} 组）</h3>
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

        <details v-if="exactMerges.length" class="panel-card exact-card">
          <summary>代码自动合并记录（{{ exactMerges.length }}）</summary>
          <ul class="exact-list">
            <li v-for="m in exactMerges" :key="m.id" class="exact-row">
              <span class="muted">{{ m.reason || '标准名/别名完全相等' }}</span>
              <n-button size="small" quaternary @click="onUndoExact(m.id)">撤销合并</n-button>
            </li>
          </ul>
        </details>

        <section v-if="entities.length" class="asset-toolbar panel-card" aria-label="资产出图操作">
          <template v-if="!assetGate">
            <div class="toolbar-left">
              <span class="muted">已选 <strong>{{ selectedTotal }}</strong> 项</span>
              <n-button
                size="small"
                secondary
                :disabled="!unrendered.length || jobActive"
                @click="selectUnrendered"
              >
                选未出图（{{ unrendered.length }}）
              </n-button>
              <n-button
                size="small"
                quaternary
                :disabled="!selectedTotal"
                @click="clearSelection"
              >
                清空
              </n-button>
              <n-button
                size="small"
                secondary
                :disabled="jobActive"
                @click="onSyncRefs"
              >
                同步快照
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
          <p v-else class="gate-line">{{ assetGateReason }}，出图与审核暂不可操作。</p>
        </section>

        <BatchJobPanel
          v-if="assetJobId"
          :series-id="seriesId"
          :job-id="assetJobId"
          @done="onAssetJobDone"
          @retried="onAssetJobRetried"
          @close="assetJobId = null"
        />

        <div v-if="allConfirmed" class="next-step-bar">
          <span class="muted">
            实体表已确认，可在这里随时出图审核；下一步用标准名生成并确认剧本
          </span>
          <n-button
            type="primary"
            secondary
            @click="router.push({ name: 'series-scripts', params: { id: seriesId } })"
          >
            下一步：生成剧本 →
          </n-button>
        </div>

        <section v-for="g in groups" :key="g.type" class="entity-group">
          <h3 class="group-title">{{ g.label }}（{{ g.items.length }}）</h3>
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
                  :disabled="assetGate"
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
                      :status="isApproved(e) ? 'succeeded' : hasCandidate(e) ? 'pending' : 'locked'"
                      :label="isApproved(e) ? `已审核 v${e.approved_asset_version}` : hasCandidate(e) ? '待审核' : '未出图'"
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
                      审核通过 v{{ e.canonical_asset_version }}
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
                <p class="muted">只有标准名或外形描述变化才会让引用该实体的集过期。</p>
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
                    :disabled="assetGate"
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
                    审核 v{{ v.asset_version ?? 1 }}
                  </n-button>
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
  margin-bottom: var(--sp-2);
}
.lead {
  margin: var(--sp-1) 0 0;
  max-width: 80ch;
  color: var(--text-secondary);
  font-size: 13px;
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
  gap: var(--sp-5);
  margin: var(--sp-3) 0;
  font-size: 12px;
  color: var(--text-secondary);
}
.summary-row strong {
  font-family: var(--font-mono);
  color: var(--text-primary);
}
.muted {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.book-summary {
  margin-bottom: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  font-size: 12px;
}
.book-summary summary,
.exact-card summary {
  cursor: pointer;
  color: var(--text-secondary);
}
.book-summary p {
  margin: var(--sp-2) 0 0;
  line-height: 1.7;
  color: var(--text-secondary);
}
.block-title {
  margin: 0 0 var(--sp-2);
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.merge-card,
.exact-card {
  margin-bottom: var(--sp-4);
}
.merge-list,
.exact-list {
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
  border-radius: var(--radius);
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
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.merge-meta {
  margin-top: var(--sp-2);
}
.exact-card {
  padding: var(--sp-3);
}
.exact-list {
  margin-top: var(--sp-2);
}
.exact-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.asset-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin: var(--sp-4) 0;
  padding: var(--sp-3);
}
.toolbar-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.toolbar-left strong {
  font-family: var(--font-mono);
  color: var(--text-primary);
}
.gate-line {
  margin: 0;
  color: var(--state-warning);
  font-size: 12px;
}
.next-step-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-bottom: var(--sp-4);
  padding: var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--muted-soft);
  border: 1px solid var(--muted-line);
}
.group-title {
  margin: var(--sp-4) 0 var(--sp-2);
  font-family: var(--font-display);
  font-size: 15px;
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
  transition: border-color var(--transition-fast), background var(--transition-fast);
}
.entity-card:hover {
  border-color: var(--border-strong);
}
.entity-card.is-selected {
  border-color: var(--brand-line);
  background: var(--brand-soft);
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
  color: var(--text-primary);
}
.line {
  margin: 0;
  font-size: 12px;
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
