<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useMutation, useQuery } from '@tanstack/vue-query'
import { NButton, NInput, NSelect, NSpin, NTabPane, NTabs, useMessage } from 'naive-ui'
import {
  getAssetLibrary,
  getAssetReviewSummary,
  listSeriesAssetProposals,
  mergeSeriesAssets,
  previewAssetMerge,
} from '@/api/seriesV3'
import StatusTag from '@/components/ui/StatusTag.vue'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 系列公共资产库：已确认的角色 / 场景 / 道具身份，可被本系列各集复用。
 * 只统计已确认身份；待审核提案单独成 Tab，不冒充资产数量。
 */
const route = useRoute()
const router = useRouter()
const message = useMessage()
const seriesId = computed(() => String(route.params.id ?? ''))

const activeTab = ref<'character' | 'scene' | 'prop' | 'review'>('character')
const keyword = ref('')

const libraryQuery = useQuery({
  queryKey: ['series-asset-library', seriesId, activeTab, keyword],
  queryFn: () =>
    getAssetLibrary(seriesId.value, {
      asset_type: activeTab.value === 'review' ? undefined : activeTab.value,
      keyword: keyword.value || undefined,
      page_size: 120,
    }),
  enabled: computed(() => Boolean(seriesId.value)),
})

const reviewQuery = useQuery({
  queryKey: ['series-asset-review-summary', seriesId],
  queryFn: () => getAssetReviewSummary(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const pendingQuery = useQuery({
  queryKey: ['series-asset-proposals', seriesId],
  queryFn: () => listSeriesAssetProposals(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const items = computed(() => libraryQuery.data.value?.items ?? [])
const libraryVersion = computed(() => libraryQuery.data.value?.asset_library_version ?? 1)
const pendingTotal = computed(() => reviewQuery.data.value?.pending_total ?? 0)
const pendingItems = computed(() => pendingQuery.data.value?.items ?? [])

const TYPE_LABEL: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}
const ACTION_LABEL: Record<string, string> = {
  reuse_existing: '建议复用',
  add_variant: '建议新增变体',
  create_shared: '建议新增公共资产',
  keep_episode_local: '建议保留本集临时',
  unresolved: '待确认',
  ignore: '忽略',
}
const CONFIDENCE_LABEL: Record<string, string> = {
  high: '高置信',
  medium: '中等',
  low: '低置信',
}

function openDetail(item: { series_asset_id: string }) {
  void router.push({
    name: 'series-asset-detail',
    params: { id: seriesId.value, assetId: item.series_asset_id },
  })
}

function openEpisode(item: { episode_id: string }) {
  void router.push({
    name: 'series-episode',
    params: { id: seriesId.value, episodeId: item.episode_id },
    query: { tab: 'assets' },
  })
}

/* ---------------- 合并身份：先看影响再执行 ---------------- */
const mergeOpen = ref(false)
const mergeSource = ref<string | null>(null)
const mergeTarget = ref<string | null>(null)
const mergePreview = ref<{ affected_episode_count: number; affected_usage_count: number } | null>(
  null,
)

const mergeOptions = computed(() =>
  items.value.map((item) => ({
    label: `${TYPE_LABEL[item.asset_type] ?? item.asset_type} · ${item.canonical_name}`,
    value: item.series_asset_id,
    disabled: item.lifecycle_status !== 'active',
  })),
)

const previewMerge = useMutation({
  mutationFn: () => {
    if (!mergeSource.value || !mergeTarget.value) {
      throw new Error('请选择要合并的两个资产')
    }
    return previewAssetMerge(seriesId.value, mergeSource.value, mergeTarget.value)
  },
  onSuccess: (data) => {
    mergePreview.value = {
      affected_episode_count: data.affected_episode_count,
      affected_usage_count: data.affected_usage_count,
    }
  },
  onError: (err: any) => message.error(err?.message ?? '预览失败'),
})

const runMerge = useMutation({
  mutationFn: () => {
    if (!mergeSource.value || !mergeTarget.value) throw new Error('请选择要合并的两个资产')
    return mergeSeriesAssets(seriesId.value, {
      source_id: mergeSource.value,
      target_id: mergeTarget.value,
      expected_asset_library_version: libraryVersion.value,
    })
  },
  onSuccess: () => {
    message.success('已合并，旧身份 ID 永久可解析到目标身份')
    mergeOpen.value = false
    mergePreview.value = null
    mergeSource.value = null
    mergeTarget.value = null
    void libraryQuery.refetch()
    void reviewQuery.refetch()
  },
  onError: (err: any) => {
    if (err?.code === 'series_asset_library_version_conflict') {
      message.warning('资产库已更新，请刷新后重试')
      void libraryQuery.refetch()
      return
    }
    message.error(err?.message ?? '合并失败')
  },
})

function openMerge() {
  mergePreview.value = null
  mergeOpen.value = true
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="assets">
    <n-spin :show="libraryQuery.isFetching.value">
      <header class="page-head">
        <div class="head-row">
          <div>
            <h2 class="page-title">公共资产</h2>
            <p class="sub">
              确认后的角色、场景和道具可供本系列各集复用。资产库版本 v{{ libraryVersion }}
              <span v-if="pendingTotal" class="pending">· {{ pendingTotal }} 条匹配待审核</span>
            </p>
          </div>
          <div class="head-ops">
            <n-button secondary size="small" @click="openMerge">合并身份</n-button>
          </div>
        </div>
      </header>

      <n-tabs v-model:value="activeTab" type="line" animated>
        <n-tab-pane name="character" tab="角色">
          <div class="toolbar">
            <n-input
              v-model:value="keyword"
              size="small"
              clearable
              placeholder="搜索规范名 / 别名"
              class="search"
            />
            <span class="hint">{{ items.length }} 个已确认角色</span>
          </div>
          <div v-if="!items.length" class="empty-block">
            <p>还没有已确认的公共角色。</p>
            <p class="hint">完成某集分析后，在单集工作区「资产」里确认即可登记。</p>
          </div>
          <div v-else class="asset-grid">
            <button
              v-for="item in items"
              :key="item.series_asset_id"
              type="button"
              class="asset-card"
              @click="openDetail(item)"
            >
              <div class="card-cover">
                <img
                  v-if="item.canonical_asset?.has_file"
                  :src="item.canonical_asset.file_url"
                  :alt="item.canonical_name"
                  loading="lazy"
                />
                <span v-else class="cover-placeholder">暂无参考图</span>
              </div>
              <div class="card-body">
                <div class="card-title">
                  <b>{{ item.canonical_name }}</b>
                  <StatusTag
                    v-if="item.lifecycle_status !== 'active'"
                    status="locked"
                    :label="item.lifecycle_status === 'archived' ? '已归档' : '已合并'"
                  />
                </div>
                <p class="card-meta">
                  {{ TYPE_LABEL[item.asset_type] }} · 出场 {{ item.episode_count }} 集 ·
                  变体 {{ item.variant_count }}
                </p>
                <p v-if="item.aliases.length" class="card-alias">
                  别名：{{ item.aliases.join('、') }}
                </p>
              </div>
            </button>
          </div>
        </n-tab-pane>

        <n-tab-pane name="scene" tab="场景">
          <div class="toolbar">
            <n-input
              v-model:value="keyword"
              size="small"
              clearable
              placeholder="搜索场景名"
              class="search"
            />
            <span class="hint">{{ items.length }} 个已确认场景</span>
          </div>
          <div v-if="!items.length" class="empty-block">
            <p>还没有已确认的公共场景。</p>
            <p class="hint">同一地点的昼夜 / 天气差异会作为变体，不会重复建地点。</p>
          </div>
          <div v-else class="asset-grid">
            <button
              v-for="item in items"
              :key="item.series_asset_id"
              type="button"
              class="asset-card"
              @click="openDetail(item)"
            >
              <div class="card-cover">
                <img
                  v-if="item.canonical_asset?.has_file"
                  :src="item.canonical_asset.file_url"
                  :alt="item.canonical_name"
                  loading="lazy"
                />
                <span v-else class="cover-placeholder">暂无参考图</span>
              </div>
              <div class="card-body">
                <div class="card-title">
                  <b>{{ item.canonical_name }}</b>
                </div>
                <p class="card-meta">
                  出场 {{ item.episode_count }} 集 · 变体 {{ item.variant_count }}
                </p>
              </div>
            </button>
          </div>
        </n-tab-pane>

        <n-tab-pane name="prop" tab="道具">
          <div class="toolbar">
            <n-input
              v-model:value="keyword"
              size="small"
              clearable
              placeholder="搜索道具名"
              class="search"
            />
            <span class="hint">{{ items.length }} 个已确认道具</span>
          </div>
          <div v-if="!items.length" class="empty-block">
            <p>还没有已确认的公共道具。</p>
            <p class="hint">一次性消耗品默认留在单集，不会自动进入公共库。</p>
          </div>
          <div v-else class="asset-grid">
            <button
              v-for="item in items"
              :key="item.series_asset_id"
              type="button"
              class="asset-card"
              @click="openDetail(item)"
            >
              <div class="card-cover">
                <img
                  v-if="item.canonical_asset?.has_file"
                  :src="item.canonical_asset.file_url"
                  :alt="item.canonical_name"
                  loading="lazy"
                />
                <span v-else class="cover-placeholder">暂无参考图</span>
              </div>
              <div class="card-body">
                <div class="card-title">
                  <b>{{ item.canonical_name }}</b>
                </div>
                <p class="card-meta">
                  出场 {{ item.episode_count }} 集 · 变体 {{ item.variant_count }}
                </p>
              </div>
            </button>
          </div>
        </n-tab-pane>

        <n-tab-pane name="review">
          <template #tab>
            待审核<span v-if="pendingTotal" class="tab-badge">{{ pendingTotal }}</span>
          </template>
          <div v-if="!pendingItems.length" class="empty-block">
            <p>没有待审核的资产匹配。</p>
          </div>
          <ul v-else class="review-list">
            <li v-for="item in pendingItems" :key="item.proposal_id" class="review-item">
              <div class="review-head">
                <b>{{ item.candidate_name }}</b>
                <span class="type-tag">{{ TYPE_LABEL[item.candidate_type] }}</span>
                <span class="action-tag">{{ ACTION_LABEL[item.proposed_action] }}</span>
                <span class="confidence" :class="item.confidence">
                  {{ CONFIDENCE_LABEL[item.confidence] }}
                </span>
                <span class="ep-tag">第 {{ item.episode_number }} 集</span>
              </div>
              <p v-if="item.reason" class="reason">{{ item.reason }}</p>
              <div class="review-ops">
                <n-button size="tiny" secondary @click="openEpisode(item)">去单集审核</n-button>
              </div>
            </li>
          </ul>
        </n-tab-pane>
      </n-tabs>

      <!-- 合并身份 -->
      <div v-if="mergeOpen" class="merge-mask" @click.self="mergeOpen = false">
        <div class="merge-panel">
          <h3>合并两个系列身份</h3>
          <p class="hint">
            合并后源身份标记为已合并，旧 ID 永久可解析到目标身份；历史出场记录与媒体文件不删除。
          </p>
          <label class="field">
            <span>被合并（源）</span>
            <n-select
              v-model:value="mergeSource"
              size="small"
              :options="mergeOptions"
              placeholder="选择要合并掉的资产"
            />
          </label>
          <label class="field">
            <span>保留（目标）</span>
            <n-select
              v-model:value="mergeTarget"
              size="small"
              :options="mergeOptions"
              placeholder="选择保留的资产"
            />
          </label>
          <div v-if="mergePreview" class="preview">
            影响 {{ mergePreview.affected_episode_count }} 集 /
            {{ mergePreview.affected_usage_count }} 条使用记录
          </div>
          <div class="merge-ops">
            <n-button quaternary size="small" @click="mergeOpen = false">取消</n-button>
            <n-button
              size="small"
              secondary
              :loading="previewMerge.isPending.value"
              :disabled="!mergeSource || !mergeTarget"
              @click="previewMerge.mutate()"
            >
              预览影响
            </n-button>
            <n-button
              size="small"
              type="primary"
              :loading="runMerge.isPending.value"
              :disabled="!mergePreview"
              @click="runMerge.mutate()"
            >
              确认合并
            </n-button>
          </div>
        </div>
      </div>
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
.page-title {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  color: var(--text-primary);
}
.head-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.sub {
  margin: var(--sp-2) 0 0;
  font-size: 13px;
  color: var(--text-tertiary);
}
.pending {
  color: var(--state-warning);
}
.toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin: var(--sp-3) 0 var(--sp-4);
}
.search {
  max-width: 260px;
}
.hint {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.empty-block {
  padding: var(--sp-10);
  text-align: center;
  color: var(--text-secondary);
}
.asset-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
  gap: var(--sp-3);
}
.asset-card {
  display: flex;
  flex-direction: column;
  padding: 0;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
  color: inherit;
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  transition: border-color 0.2s ease, transform 0.2s ease;
}
.asset-card:hover {
  border-color: var(--brand-line);
  transform: translateY(-1px);
}
.card-cover {
  aspect-ratio: 3 / 4;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--bg-sunken);
}
.card-cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.cover-placeholder {
  font-size: 12px;
  color: var(--text-tertiary);
}
.card-body {
  padding: var(--sp-3);
}
.card-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  font-size: 14px;
  color: var(--text-primary);
}
.card-meta,
.card-alias {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.tab-badge {
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--state-warning);
  background: var(--warning-soft);
}
.review-list {
  list-style: none;
  margin: var(--sp-3) 0 0;
  padding: 0;
}
.review-item {
  padding: var(--sp-3) 0;
  border-bottom: 1px solid var(--border-subtle);
}
.review-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
  font-size: 13px;
  color: var(--text-primary);
}
.type-tag,
.ep-tag {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.action-tag {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--brand-hover);
  background: var(--brand-soft);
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
.reason {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.review-ops {
  margin-top: var(--sp-2);
}
.merge-mask {
  position: fixed;
  inset: 0;
  z-index: 40;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--scrim);
}
.merge-panel {
  width: min(440px, calc(100vw - 32px));
  padding: var(--sp-5);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-lg);
  background: var(--bg-elevated);
}
.merge-panel h3 {
  margin: 0 0 var(--sp-2);
  font-size: 16px;
  color: var(--text-primary);
}
.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: var(--sp-3);
  font-size: 12px;
  color: var(--text-secondary);
}
.preview {
  margin-top: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--warning-line);
  border-radius: var(--radius);
  background: var(--warning-soft);
  font-size: 12px;
  color: var(--text-secondary);
}
.merge-ops {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
  margin-top: var(--sp-4);
}
@media (max-width: 768px) {
  .asset-grid {
    grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  }
}
</style>
