<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useMutation, useQuery } from '@tanstack/vue-query'
import {
  NButton,
  NImage,
  NInput,
  NSpin,
  NTabPane,
  NTabs,
  useDialog,
  useMessage,
} from 'naive-ui'
import {
  deleteSeriesLibraryAsset,
  getSeriesLibrary,
  getWorkspaceSummary,
  renameSeriesLibraryAsset,
  replaceSeriesLibraryAssetImage,
} from '@/api/seriesV3'
import type { SeriesLibraryItem } from '@/types/seriesV3'
import type { Asset } from '@/types/asset'
import AssetRegenDrawer from '@/components/assets/AssetRegenDrawer.vue'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 系列公共资产：某集生成的角色/场景/道具会自动进入这里。
 * 支持移除、上传替换、重新生成；替换/重新生成只改公共副本，不追溯已引入的集。
 */
const route = useRoute()
const message = useMessage()
const dialog = useDialog()

const seriesId = computed(() => String(route.params.id ?? ''))
const activeTab = ref<'character' | 'scene' | 'prop'>('character')
const keyword = ref('')

const libraryQuery = useQuery({
  queryKey: ['series-library', seriesId, activeTab, keyword],
  queryFn: () =>
    getSeriesLibrary(seriesId.value, {
      asset_type: activeTab.value,
      keyword: keyword.value || undefined,
    }),
  enabled: computed(() => Boolean(seriesId.value)),
})

const workspaceQuery = useQuery({
  queryKey: ['series-workspace', seriesId],
  queryFn: () => getWorkspaceSummary(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const items = computed<SeriesLibraryItem[]>(() => libraryQuery.data.value?.items ?? [])
const episodeNumberById = computed<Record<string, number>>(() => {
  const map: Record<string, number> = {}
  for (const ep of workspaceQuery.data.value?.episodes ?? []) {
    map[ep.episode_id] = ep.episode_number
  }
  return map
})

const TYPE_LABEL: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}

const totalCount = computed(() => {
  const c = workspaceQuery.data.value?.shared_asset_counts
  return c ? c.characters + c.scenes + c.props : 0
})

function sourceLabel(item: SeriesLibraryItem): string {
  if (!item.source_episode_id) return '来源：未知'
  const no = episodeNumberById.value[item.source_episode_id]
  return no ? `来源：第 ${no} 集` : '来源：本系列某集'
}

/* ---------------- 改名 ---------------- */
const editingId = ref<string | null>(null)
const editingName = ref('')

function startRename(item: SeriesLibraryItem) {
  editingId.value = item.id
  editingName.value = item.name
}

function cancelRename() {
  editingId.value = null
  editingName.value = ''
}

const renameMutation = useMutation({
  mutationFn: (item: SeriesLibraryItem) =>
    renameSeriesLibraryAsset(seriesId.value, item.id, editingName.value.trim()),
  onSuccess: () => {
    message.success('已改名')
    cancelRename()
    void refreshLibrary()
  },
  onError: (err: any) => message.error(err?.message ?? '改名失败'),
})

/* ---------------- 删除 ---------------- */
const deleteMutation = useMutation({
  mutationFn: (itemId: string) => deleteSeriesLibraryAsset(seriesId.value, itemId),
  onSuccess: () => {
    message.success('已移除，后续集不会再自动引入')
    void refreshLibrary()
  },
  onError: (err: any) => message.error(err?.message ?? '移除失败'),
})

function confirmDelete(item: SeriesLibraryItem) {
  dialog.warning({
    title: '从公共资产中移除？',
    content: `「${item.name}」将不再出现在公共资产中；已经引入到某一集的图不受影响。`,
    positiveText: '移除',
    negativeText: '取消',
    onPositiveClick: () => deleteMutation.mutate(item.id),
  })
}

/* ---------------- 上传替换 ---------------- */
const fileInput = ref<HTMLInputElement | null>(null)
const replaceTarget = ref<SeriesLibraryItem | null>(null)
const replaceBusyId = ref<string | null>(null)

function pickReplace(item: SeriesLibraryItem) {
  replaceTarget.value = item
  fileInput.value?.click()
}

async function onFilePicked(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  const item = replaceTarget.value
  input.value = ''
  if (!file || !item) return
  replaceBusyId.value = item.id
  try {
    await replaceSeriesLibraryAssetImage(seriesId.value, item.id, file)
    message.success('已替换公共图（已引入的集保持原图）')
    await refreshLibrary()
  } catch (err: any) {
    message.error(err?.message ?? '替换失败')
  } finally {
    replaceBusyId.value = null
    replaceTarget.value = null
  }
}

/* ---------------- 重新生成 ---------------- */
const regenVisible = ref(false)
const regenItem = ref<SeriesLibraryItem | null>(null)
const regenAsset = computed<Asset | null>(() => regenItem.value?.source_asset ?? null)

function openRegen(item: SeriesLibraryItem) {
  if (!item.source_asset) {
    message.warning('这条素材没有可重新生成的源资产，请使用「替换」上传新图')
    return
  }
  regenItem.value = item
  regenVisible.value = true
}

async function refreshLibrary() {
  await Promise.all([
    libraryQuery.refetch(),
    workspaceQuery.refetch(),
  ])
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="library">
    <n-spin :show="libraryQuery.isFetching.value">
      <header class="page-head">
        <div class="head-text">
          <h2 class="page-title">公共资产</h2>
          <p class="sub">
            各集生成的角色 / 场景 / 道具会自动汇总到这里；后续集解析完成时按同名自动引入一张独立快照。
          </p>
        </div>
        <div class="head-meta">
          <span class="meta-chip">公共素材 <b>{{ totalCount }}</b></span>
        </div>
      </header>

      <n-tabs v-model:value="activeTab" type="line" animated>
        <n-tab-pane
          v-for="tab in (['character', 'scene', 'prop'] as const)"
          :key="tab"
          :name="tab"
          :tab="TYPE_LABEL[tab]"
        >
          <div class="toolbar">
            <n-input
              v-model:value="keyword"
              size="small"
              clearable
              placeholder="搜索名称"
              class="search"
            />
            <span class="hint">{{ items.length }} 个{{ TYPE_LABEL[tab] }}</span>
          </div>

          <div v-if="!items.length" class="empty-block">
            <p>还没有{{ TYPE_LABEL[tab] }}素材。</p>
            <p class="hint">在某一集项目里生成{{ TYPE_LABEL[tab] }}资产后，这里会自动出现。</p>
          </div>

          <div v-else class="asset-grid">
            <article v-for="item in items" :key="item.id" class="asset-card">
              <div class="card-cover">
                <n-image
                  :src="item.thumb_url || item.file_url"
                  :alt="item.name"
                  object-fit="cover"
                  class="cover-img"
                />
                <span v-if="replaceBusyId === item.id" class="cover-busy">替换中…</span>
              </div>

              <div class="card-body">
                <template v-if="editingId === item.id">
                  <n-input
                    v-model:value="editingName"
                    size="tiny"
                    maxlength="200"
                    @keydown.enter="renameMutation.mutate(item)"
                    @keydown.esc="cancelRename"
                  />
                  <div class="edit-actions">
                    <n-button
                      size="tiny"
                      type="primary"
                      :loading="renameMutation.isPending.value"
                      @click="renameMutation.mutate(item)"
                    >
                      保存
                    </n-button>
                    <n-button size="tiny" quaternary @click="cancelRename">取消</n-button>
                  </div>
                </template>
                <template v-else>
                  <div class="name-row">
                    <b class="asset-name" :title="item.name">{{ item.name }}</b>
                    <button type="button" class="rename-link" @click="startRename(item)">改名</button>
                  </div>
                  <span class="asset-meta">{{ sourceLabel(item) }}</span>
                  <div class="card-actions">
                    <n-button size="tiny" quaternary @click="pickReplace(item)">替换</n-button>
                    <n-button
                      size="tiny"
                      quaternary
                      :disabled="!item.source_asset"
                      @click="openRegen(item)"
                    >
                      重新生成
                    </n-button>
                    <n-button size="tiny" quaternary @click="confirmDelete(item)">移除</n-button>
                  </div>
                </template>
              </div>
            </article>
          </div>
        </n-tab-pane>
      </n-tabs>

      <input
        ref="fileInput"
        type="file"
        accept="image/png,image/jpeg,image/webp,image/bmp"
        class="hidden-input"
        @change="onFilePicked"
      />

      <AssetRegenDrawer
        v-model:show="regenVisible"
        :asset="regenAsset"
        @refresh="refreshLibrary"
      />
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.page-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 22px;
  font-weight: 600;
  color: var(--text-primary);
}
.sub {
  margin: var(--sp-2) 0 var(--sp-5);
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-secondary);
  max-width: 720px;
}
.head-meta {
  padding-top: var(--sp-2);
}
.meta-chip {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  padding: 4px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  font-size: 12px;
  color: var(--text-tertiary);
}
.meta-chip b {
  font-family: var(--font-mono);
  font-size: 14px;
  color: var(--text-primary);
}
.toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
  flex-wrap: wrap;
}
.search {
  max-width: 280px;
}
.hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.asset-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: var(--sp-5) var(--sp-3);
}
.asset-card {
  min-width: 0;
  background: transparent;
}
.card-cover {
  position: relative;
  aspect-ratio: 3 / 4;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  overflow: hidden;
}
.asset-card:hover .card-cover,
.asset-card:focus-within .card-cover {
  border-color: var(--border-strong);
}
.cover-img {
  width: 100%;
  height: 100%;
  display: block;
}
.cover-img :deep(img) {
  width: 100%;
  height: 100%;
  object-fit: cover;
  cursor: zoom-in;
  transition: transform 160ms var(--ease-out);
}
.asset-card:hover .cover-img :deep(img) {
  transform: scale(1.02);
}
@media (prefers-reduced-motion: reduce) {
  .cover-img :deep(img) {
    transition: none;
  }
  .asset-card:hover .cover-img :deep(img) {
    transform: none;
  }
}
.cover-busy {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  color: #fff;
  background: rgba(0, 0, 0, 0.5);
}
.card-body {
  padding: var(--sp-2) 2px 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.name-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
}
.asset-name {
  font-size: 13.5px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rename-link {
  flex: none;
  padding: 0;
  border: none;
  background: none;
  font-size: 11px;
  color: var(--text-tertiary);
  cursor: pointer;
}
.rename-link:hover {
  color: var(--brand-hover);
}
.asset-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.card-actions {
  display: flex;
  gap: var(--sp-2);
  margin-top: var(--sp-1);
  padding-top: var(--sp-1);
  border-top: 1px solid var(--border-subtle);
  flex-wrap: wrap;
}
.edit-actions {
  display: flex;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.empty-block {
  padding: var(--sp-10) var(--sp-4);
  text-align: center;
  color: var(--text-secondary);
  font-size: 13px;
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-lg);
}
.empty-block p {
  margin: 0 0 var(--sp-2);
}
.hidden-input {
  display: none;
}
</style>
