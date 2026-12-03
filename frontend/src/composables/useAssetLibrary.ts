/** 资产库数据层：分页拉全量 + 去重 + 实体索引。
 *
 * 从 AssetsView 抽出的原因：分页循环、去重键、实体关联规则都属于数据层，
 * 与页面布局/交互无关；单独成 composable 后视图只关心「展示哪些卡、怎么操作」。
 */
import { computed, type Ref } from 'vue'
import { useQuery } from '@tanstack/vue-query'

import { listAssets } from '@/api/assets'
import type { Asset } from '@/types/asset'
import type { AssetKind } from '@/components/assets/types'

export const ALL_PAGE_SIZE = 100

/** 去重键：优先稳定实体 ID，历史行退回「类型::名称」 */
export function assetDedupeKey(a: Asset): string {
  return a.entity_id
    ? `${a.entity_type || a.asset_type}::id:${a.entity_id}`
    : `${a.asset_type}::name:${a.name || a.id}`
}

/** 同一实体只保留版本最新的一条，避免历史版本/重复行在同一分类里出现两张卡 */
export function dedupeAssetsByName(items: Asset[]): Asset[] {
  const seen = new Map<string, Asset>()
  for (const a of items) {
    const key = assetDedupeKey(a)
    const prev = seen.get(key)
    if (!prev) {
      seen.set(key, a)
      continue
    }
    // 保留 version 更大者；version 相同时保留 id 字典序更大者（id 后缀单调递增）
    if (a.version > prev.version || (a.version === prev.version && a.id > prev.id)) {
      seen.set(key, a)
    }
  }
  return Array.from(seen.values())
}

export function useAssetLibrary(
  projectId: Ref<string>,
  activeCategory: Ref<AssetKind | 'voice'>,
  keyword: Ref<string>,
) {
  /** 全量拉取：按 100 条/页循环翻页直到取满 total，资产库按当前标签展示 */
  async function listAllAssets() {
    const items: Asset[] = []
    let current = 1
    let total = 0
    for (;;) {
      const res = await listAssets({
        project_id: projectId.value,
        asset_type:
          activeCategory.value && activeCategory.value !== 'voice'
            ? activeCategory.value
            : undefined,
        keyword: keyword.value || undefined,
        page: current,
        page_size: ALL_PAGE_SIZE,
      })
      const batch = res?.items ?? []
      total = res?.total ?? items.length + batch.length
      items.push(...batch)
      if (!batch.length || items.length >= total) break
      current += 1
    }
    return { items, total }
  }

  const assetsQuery = useQuery({
    queryKey: ['assets', projectId, activeCategory, keyword],
    queryFn: () => listAllAssets(),
    // 音色标签不展示资产图，避免切到音色时仍全量拉取三类资产
    enabled: computed(() => !!projectId.value && activeCategory.value !== 'voice'),
  })

  /** 资产按「实体 ID」索引，名称键保留给未回填 entity_id 的历史数据 */
  const assetByKey = computed(() => {
    const map = new Map<string, Asset>()
    for (const a of dedupeAssetsByName(assetsQuery.data.value?.items || [])) {
      if (a.entity_id) map.set(`${a.entity_type || a.asset_type}::id:${a.entity_id}`, a)
      map.set(`${a.asset_type}::name:${a.name || a.id}`, a)
    }
    return map
  })

  return { assetsQuery, assetByKey }
}
