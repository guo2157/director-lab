<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useMutation, useQuery } from '@tanstack/vue-query'
import {
  NButton,
  NInput,
  NSpin,
  useMessage,
} from 'naive-ui'
import {
  archiveSeriesAsset,
  getSeriesAssetDetail,
  removeEpisodeAssetUsage,
  updateSeriesAsset,
} from '@/api/seriesV3'
import StatusTag from '@/components/ui/StatusTag.vue'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 系列资产详情：稳定身份 + 跨集出场记录。
 * 剧情状态（伤势/持有物）不写在这里，只提供跳转剧情连续性的入口。
 */
const route = useRoute()
const router = useRouter()
const message = useMessage()

const seriesId = computed(() => String(route.params.id ?? ''))
const assetId = computed(() => String(route.params.assetId ?? ''))

const query = useQuery({
  queryKey: ['series-asset-detail', seriesId, assetId],
  queryFn: () => getSeriesAssetDetail(seriesId.value, assetId.value),
  enabled: computed(() => Boolean(seriesId.value && assetId.value)),
})
const detail = computed(() => query.data.value)

const TYPE_LABEL: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}
const LIFECYCLE_LABEL: Record<string, string> = {
  active: '使用中',
  archived: '已归档',
  merged: '已合并',
}

/* ---------------- 编辑身份信息 ---------------- */
const editing = ref(false)
const editName = ref('')
const editAliases = ref('')
const editDescription = ref('')
const editInitialized = ref('')

watch(
  () => detail.value?.series_asset_id ?? '',
  (id) => {
    if (!id || editInitialized.value === id) return
    const d = detail.value
    if (!d) return
    editName.value = d.canonical_name
    editAliases.value = (d.aliases ?? []).join('、')
    editDescription.value = d.description ?? ''
    editInitialized.value = id
  },
  { immediate: true },
)

const saveIdentity = useMutation({
  mutationFn: () =>
    updateSeriesAsset(seriesId.value, assetId.value, {
      canonical_name: editName.value.trim() || null,
      aliases: editAliases.value
        .split(/[、,，\s]+/)
        .map((s) => s.trim())
        .filter(Boolean),
      description: editDescription.value.trim() || null,
      expected_asset_library_version: detail.value?.asset_library_version ?? null,
    }),
  onSuccess: () => {
    message.success('已更新连续集资产说明')
    editing.value = false
    void query.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '保存失败'),
})

const archiveIdentity = useMutation({
  mutationFn: () =>
    archiveSeriesAsset(
      seriesId.value,
      assetId.value,
      detail.value?.asset_library_version ?? null,
    ),
  onSuccess: () => {
    message.success('已归档：不再参与新集匹配，历史引用与文件保留')
    void query.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '归档失败'),
})

const removeUsage = useMutation({
  mutationFn: (p: { episodeId: string; refId: string }) =>
    removeEpisodeAssetUsage(p.episodeId, p.refId),
  onSuccess: (r) => {
    message.success(r.note ?? '已解除本集使用关系')
    void query.refetch()
  },
  onError: (err: any) => message.error(err?.message ?? '解除失败'),
})

function openEpisode(episodeId: string) {
  void router.push({
    name: 'series-episode',
    params: { id: seriesId.value, episodeId },
    query: { tab: 'continuity' },
  })
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="production">
    <n-spin :show="query.isFetching.value">
      <header class="page-head">
        <n-button
          text
          size="tiny"
          class="back-link"
          @click="router.push({ name: 'series-assets', params: { id: seriesId } })"
        >
          ← 返回资产库
        </n-button>
        <div v-if="detail" class="head-row">
          <div class="head-main">
            <h2 class="asset-name">
              {{ detail.canonical_name }}
              <span class="type">{{ TYPE_LABEL[detail.asset_type] }}</span>
            </h2>
            <div class="meta">
              <StatusTag
                :status="detail.lifecycle_status === 'active' ? 'succeeded' : 'locked'"
                :label="LIFECYCLE_LABEL[detail.lifecycle_status] ?? detail.lifecycle_status"
              />
              <span>出场 {{ detail.episode_count }} 集</span>
              <span v-if="detail.aliases.length">别名：{{ detail.aliases.join('、') }}</span>
            </div>
            <p v-if="detail.description" class="desc">{{ detail.description }}</p>
          </div>
          <div class="head-ops">
            <n-button secondary size="small" @click="editing = !editing">
              {{ editing ? '收起编辑' : '编辑说明' }}
            </n-button>
            <n-button
              v-if="detail.lifecycle_status === 'active'"
              quaternary
              size="small"
              :loading="archiveIdentity.isPending.value"
              @click="archiveIdentity.mutate()"
            >
              归档
            </n-button>
          </div>
        </div>
      </header>

      <section v-if="editing" class="block">
        <h2 class="block-title">编辑连续集说明</h2>
        <div class="edit-grid">
          <label class="field">
            <span>规范名</span>
            <n-input v-model:value="editName" size="small" />
          </label>
          <label class="field">
            <span>别名（用「、」或逗号分隔）</span>
            <n-input v-model:value="editAliases" size="small" />
          </label>
          <label class="field field-wide">
            <span>连续集说明</span>
            <n-input
              v-model:value="editDescription"
              type="textarea"
              size="small"
              :autosize="{ minRows: 2, maxRows: 4 }"
            />
          </label>
        </div>
        <div class="ops">
          <n-button
            type="primary"
            size="small"
            :loading="saveIdentity.isPending.value"
            @click="saveIdentity.mutate()"
          >
            保存
          </n-button>
        </div>
      </section>

      <section v-if="detail" class="block">
        <h2 class="block-title">默认视觉资产</h2>
        <div class="canonical">
          <div class="canonical-cover">
            <img
              v-if="detail.canonical_asset?.has_file"
              :src="detail.canonical_asset.file_url"
              :alt="detail.canonical_name"
            />
            <span v-else class="cover-placeholder">暂无参考图</span>
          </div>
          <div class="canonical-meta">
            <p v-if="detail.canonical_asset">
              {{ detail.canonical_asset.name }} · v{{ detail.canonical_asset.version }}
            </p>
            <p v-else class="hint">还没有关联的生产资产。</p>
            <p class="hint">
              默认图在资产库弹窗里可直接替换或改提示词重新生成；改动会同步到各集使用该资产的资产图。
            </p>
          </div>
        </div>
      </section>

      <section v-if="detail" class="block">
        <h2 class="block-title">出场记录（{{ detail.usages.length }}）</h2>
        <p v-if="!detail.usages.length" class="hint">
          还没有任何集使用该资产。确认复用后会自动记录本集使用版本。
        </p>
        <ul v-else class="usage-list">
          <li v-for="(u, i) in detail.usages" :key="`${u.episode_id}-${i}`" class="usage-item">
            <button type="button" class="ep-link" @click="openEpisode(u.episode_id)">
              第 {{ u.episode_number }} 集
            </button>
            <span class="usage-asset">
              {{ u.asset_name }} · 使用 v{{ u.asset_version }}
              <span v-if="u.version_drift" class="drift">（当前 v{{ u.current_version }}）</span>
            </span>
            <span v-if="u.via === 'local_reference'" class="usage-via">跨集引用</span>
            <n-button
              size="tiny"
              quaternary
              :loading="removeUsage.isPending.value"
              @click="removeUsage.mutate({ episodeId: u.episode_id, refId: u.ref_id })"
            >
              解除本集使用
            </n-button>
          </li>
        </ul>
        <p class="hint">
          伤势、持有物、关系变化属于剧情状态，不写进资产身份；请到单集「剧情连续性」查看。
        </p>
      </section>
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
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
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.asset-name {
  margin: 0;
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 600;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}
.type {
  margin-left: var(--sp-2);
  font-size: 13px;
  font-weight: 500;
  color: var(--text-tertiary);
}
.meta {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-top: var(--sp-2);
  font-size: 12px;
  color: var(--text-tertiary);
}
.desc {
  margin: var(--sp-2) 0 0;
  max-width: 72ch;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.head-ops {
  display: flex;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.block {
  margin-top: var(--sp-6);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}
.block-title {
  margin: 0 0 var(--sp-3);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.hint {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.edit-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--sp-3);
}
.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}
.field-wide {
  grid-column: 1 / -1;
}
.ops {
  display: flex;
  justify-content: flex-end;
  margin-top: var(--sp-3);
}
.canonical {
  display: flex;
  gap: var(--sp-4);
  align-items: flex-start;
  flex-wrap: wrap;
}
.canonical-cover {
  width: 120px;
  aspect-ratio: 3 / 4;
  display: flex;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
  overflow: hidden;
}
.canonical-cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.cover-placeholder {
  font-size: 12px;
  color: var(--text-tertiary);
}
.canonical-meta {
  flex: 1 1 260px;
  font-size: 13px;
  color: var(--text-secondary);
}
.usage-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.usage-item {
  display: flex;
  align-items: baseline;
  gap: var(--sp-3);
  flex-wrap: wrap;
  padding: var(--sp-2) 0;
  border-top: 1px solid var(--border-subtle);
  font-size: 12px;
  color: var(--text-secondary);
}
.ep-link {
  padding: 0;
  border: none;
  background: none;
  font-size: 12px;
  color: var(--brand-hover);
  cursor: pointer;
}
.ep-link:hover {
  text-decoration: underline;
}
.drift {
  color: var(--state-warning);
}
.usage-via {
  color: var(--text-tertiary);
}
@media (max-width: 768px) {
  .asset-name {
    font-size: 20px;
  }
  .edit-grid {
    grid-template-columns: 1fr;
  }
}
</style>
