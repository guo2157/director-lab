<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NCheckbox, useMessage } from 'naive-ui'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import { apiUrl } from '@/api/client'
import {
  approveSeriesAsset,
  listNovelEpisodes,
  listSeriesEntities,
  renderSeriesAssets,
  syncSeriesRefs,
} from '@/api/seriesV3'
import type { BatchJobPayload, SeriesEntityItem } from '@/types/seriesV3'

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

const entities = computed(() => entitiesQuery.data.value?.items ?? [])
const pendingMerges = computed(() => entitiesQuery.data.value?.pending_merges ?? [])
const episodes = computed(() => episodesQuery.data.value?.items ?? [])
const allConfirmed = computed(
  () =>
    entities.value.length > 0 &&
    entities.value.every((e) => e.entity_status === 'confirmed') &&
    pendingMerges.value.length === 0,
)

const railSteps = computed<FlowStep[]>(() => [
  { key: 'import', no: '01', label: '导入', routeName: 'series-import', count: episodes.value.filter((e) => e.source_kind === 'import').length },
  { key: 'chapters', no: '02', label: '切章', routeName: 'series-chapters', count: episodes.value.length },
  { key: 'entities', no: '03', label: '实体表', routeName: 'series-entities', count: entities.value.length },
  { key: 'scripts', no: '04', label: '剧本', routeName: 'series-scripts', count: episodes.value.filter((e) => e.generation_status === 'confirmed').length },
  { key: 'assets', no: '05', label: '资产出图', routeName: 'series-assets', count: entities.value.filter((e) => e.approved_asset_version).length },
  { key: 'analysis', no: '06', label: '分析', routeName: 'series-analysis', count: episodes.value.filter((e) => e.narrative_status === 'confirmed').length },
  { key: 'production', no: '07', label: '单集制作', routeName: 'series-episodes' },
])
const hasConfirmedScript = computed(() =>
  episodes.value.some((e) => e.generation_status === 'confirmed'),
)
const assetGateReason = computed(() => {
  if (!episodes.value.length) return '请先导入章节'
  if (!allConfirmed.value) {
    return entities.value.length ? '请先确认实体表' : '请先提取并确认实体表'
  }
  if (!hasConfirmedScript.value) return '请先确认剧本'
  return ''
})
const assetGate = computed(() => Boolean(assetGateReason.value))
const approvedCount = computed(() => entities.value.filter((e) => e.approved_asset_version).length)

const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.entities = '请先导入章节'
    locks.scripts = '请先导入章节'
    locks.assets = '请先导入章节'
    locks.analysis = '请先导入章节'
    return locks
  }
  if (!allConfirmed.value) {
    const reason = entities.value.length ? '请先确认实体表' : '请先提取并确认实体表'
    locks.scripts = reason
    locks.assets = reason
    locks.analysis = '请先确认实体表并生成确认剧本'
    return locks
  }
  if (!hasConfirmedScript.value) {
    locks.assets = '请先确认剧本'
    locks.analysis = '请先确认剧本'
  }
  return locks
})

const TYPE_LABEL: Record<string, string> = { character: '角色', scene: '场景', prop: '道具' }
const groups = computed(() => {
  const order: Array<'character' | 'scene' | 'prop'> = ['character', 'scene', 'prop']
  return order
    .map((type) => ({
      type,
      label: TYPE_LABEL[type],
      items: entities.value.filter((e) => e.asset_type === type),
    }))
    .filter((g) => g.items.length > 0)
})

const selectedAssetIds = ref<string[]>([])
const selectedVariantIds = ref<string[]>([])
const selectedAssetSet = computed(() => new Set(selectedAssetIds.value))
const selectedVariantSet = computed(() => new Set(selectedVariantIds.value))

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
function clearSelection() {
  selectedAssetIds.value = []
  selectedVariantIds.value = []
}
const selectedTotal = computed(
  () => selectedAssetIds.value.length + selectedVariantIds.value.length,
)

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
  return `用于第 ${e.source_chapters.join('、')} 集`
}
function hasNewVersion(e: SeriesEntityItem) {
  return Boolean(e.episode_refs?.some((r) => r.has_new_version))
}

const jobId = ref<string | null>(null)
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
    jobId.value = res.job_id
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
    jobId.value = res.job_id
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

async function onJobDone(job: BatchJobPayload) {
  jobActive.value = ['queued', 'running'].includes(job.status)
  await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
}
function onRetried(job: BatchJobPayload) {
  jobId.value = job.id
  jobActive.value = true
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="assets" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="assets" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <header class="page-head">
          <div>
            <h2 class="section-title">05 资产出图</h2>
            <p class="lead">按已确认的实体 / 变体出图，每个实体或变体只出一次；未审核结果只作为候选版本，不进入公共库。审核通过后写入公共资产库并给各集写引用快照，后续分析会自动引入。</p>
          </div>
          <div class="head-actions">
            <n-button
              size="small"
              secondary
              :disabled="!selectedTotal || jobActive || assetGate"
              @click="clearSelection"
            >
              清空选择
            </n-button>
            <n-button
              size="small"
              secondary
              :disabled="jobActive || assetGate"
              @click="onSyncRefs"
            >
              同步快照
            </n-button>
            <n-button
              type="primary"
              size="small"
              :loading="submitting"
              :disabled="!selectedTotal || jobActive || assetGate"
              @click="onRender"
            >
              出图（{{ selectedTotal }}）
            </n-button>
          </div>
        </header>

        <BatchJobPanel
          v-if="jobId"
          :series-id="seriesId"
          :job-id="jobId"
          @done="onJobDone"
          @retried="onRetried"
          @close="jobId = null"
        />

        <EmptyState
          v-if="!entities.length"
          title="还没有实体"
          description="请先在「03 实体表」提取并确认实体表。"
          compact
        />
        <p v-else-if="assetGateReason" class="gate-line">{{ assetGateReason }}，资产出图暂不可操作。</p>

        <div v-if="!assetGate" class="next-step-bar">
          <span class="muted">
            已审核 {{ approvedCount }} / {{ entities.length }} 个实体进入公共资产库；审核后的资产会在下一步分析时自动引入各集
          </span>
          <n-button
            secondary
            type="primary"
            @click="router.push({ name: 'series-analysis', params: { id: seriesId } })"
          >
            下一步：批量分析 →
          </n-button>
        </div>

        <section v-for="g in groups" :key="g.type" class="asset-group">
          <h3 class="group-title">{{ g.label }}（{{ g.items.length }}）</h3>
          <div class="asset-grid">
            <article v-for="e in g.items" :key="e.id" class="asset-card panel-card">
              <header class="asset-head">
                <n-checkbox
                  :checked="selectedAssetSet.has(e.id)"
                  :disabled="assetGate"
                  :aria-label="`选择 ${e.canonical_name}`"
                  @update:checked="(v: boolean) => toggleAsset(e.id, v)"
                />
                <strong class="asset-name">{{ e.canonical_name }}</strong>
                <StatusTag
                  :status="isApproved(e) ? 'succeeded' : hasCandidate(e) ? 'pending' : 'locked'"
                  :label="isApproved(e) ? `已审核 v${e.approved_asset_version}` : hasCandidate(e) ? '待审核' : '未出图'"
                />
                <StatusTag v-if="hasNewVersion(e)" status="stale" label="有新版本" />
              </header>

              <div class="asset-body">
                <div class="asset-thumb">
                  <img
                    v-if="mainImage(e)"
                    :src="mainImage(e)"
                    :alt="`${e.canonical_name} 主形象`"
                    loading="lazy"
                  />
                  <span v-else class="thumb-empty">暂无图片</span>
                </div>
                <div class="asset-info">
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
                  <div v-if="hasCandidate(e)" class="approve-row">
                    <n-button size="small" type="primary" @click="onApproveEntity(e)">
                      审核通过 v{{ e.canonical_asset_version }}
                    </n-button>
                  </div>
                </div>
              </div>

              <div v-if="e.variants.length" class="variant-list">
                <div v-for="v in e.variants" :key="v.id" class="variant-card">
                  <header class="variant-head">
                    <n-checkbox
                      :checked="selectedVariantSet.has(v.id)"
                      :aria-label="`选择造型 ${v.name}`"
                      @update:checked="(checked: boolean) => toggleVariant(v.id, checked)"
                    />
                    <span class="variant-name">造型：{{ v.name }}</span>
                    <span v-if="v.description" class="muted">{{ v.description }}</span>
                  </header>
                  <div class="variant-body">
                    <div class="variant-thumb">
                      <img
                        v-if="variantImage(v)"
                        :src="variantImage(v)"
                        :alt="`${e.canonical_name} ${v.name}`"
                        loading="lazy"
                      />
                      <span v-else class="thumb-empty">暂无图片</span>
                    </div>
                    <n-button
                      v-if="v.project_asset_id"
                      size="small"
                      type="primary"
                      @click="onApproveVariant(v.id, v.asset_version)"
                    >
                      审核变体 v{{ v.asset_version ?? 1 }}
                    </n-button>
                  </div>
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
}
.lead {
  margin: 0;
  max-width: 80ch;
  color: var(--text-secondary);
  font-size: 13px;
}
.head-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.next-step-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin: var(--sp-4) 0;
  padding: var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--muted-soft);
  border: 1px solid var(--muted-line);
}
.gate-line {
  margin: var(--sp-3) 0;
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--warning-line);
  border-radius: var(--radius-sm);
  background: var(--warning-soft);
  color: var(--state-warning);
  font-size: 12px;
}
.group-title {
  margin: var(--sp-4) 0 var(--sp-2);
  font-family: var(--font-display);
  font-size: 15px;
  color: var(--text-primary);
}
.asset-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: var(--sp-3);
}
.asset-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
.asset-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.asset-name {
  font-size: 15px;
  color: var(--text-primary);
}
.asset-body {
  display: grid;
  grid-template-columns: 88px minmax(0, 1fr);
  gap: var(--sp-3);
}
.asset-thumb,
.variant-thumb {
  width: 88px;
  height: 118px;
  border-radius: var(--radius);
  border: 1px solid var(--border-subtle);
  background: var(--bg-sunken);
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
}
.asset-thumb img,
.variant-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.thumb-empty {
  font-size: 11px;
  color: var(--text-tertiary);
}
.asset-info {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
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
.approve-row {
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
.variant-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  border-top: 1px solid var(--border-subtle);
  padding-top: var(--sp-2);
}
.variant-card {
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.variant-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}
.variant-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.muted {
  font-size: 12px;
  color: var(--text-tertiary);
}
.variant-body {
  display: flex;
  align-items: flex-end;
  gap: var(--sp-2);
}
.variant-thumb {
  width: 52px;
  height: 68px;
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 768px) {
  .asset-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 480px) {
  .asset-body {
    grid-template-columns: 72px minmax(0, 1fr);
  }
  .asset-thumb {
    width: 72px;
    height: 96px;
  }
  .head-actions .n-button {
    min-height: 28px;
  }
}
</style>
