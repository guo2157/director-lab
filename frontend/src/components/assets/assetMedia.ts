/** 资产图片地址：追加 updated_at 版本参数，替换/更新后自动换图，避免浏览器缓存旧图。 */
import type { Asset } from '@/types/asset'

export function assetImgUrl(asset: Pick<Asset, 'thumb_url' | 'url' | 'updated_at'> | null | undefined): string {
  if (!asset) return ''
  const base = asset.thumb_url || asset.url || ''
  if (!base) return ''
  const sep = base.includes('?') ? '&' : '?'
  return `${base}${sep}v=${encodeURIComponent(asset.updated_at ?? '')}`
}

/** 160px 小图地址；后端未生成小图时返回空串，由 srcset 自动退回 400px */
export function assetImgUrlSmall(
  asset: Pick<Asset, 'thumb_small_url' | 'updated_at'> | null | undefined,
): string {
  if (!asset?.thumb_small_url) return ''
  const base = asset.thumb_small_url
  const sep = base.includes('?') ? '&' : '?'
  return `${base}${sep}v=${encodeURIComponent(asset.updated_at ?? '')}`
}
