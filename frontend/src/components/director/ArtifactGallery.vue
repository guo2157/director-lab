<script setup lang="ts">
/**
 * 会话内联产物画廊：资产图 / 分镜图 / 分镜视频 / 合成成片 / 导出成片 /
 * 歌曲 / MV 关键帧 / MV 成片。
 *
 * 只消费后端写入的 payload.artifacts（真实生成结果），不使用 LLM 编造内容；
 * 预览与操作（下载 / 重新生成 / 审核）全部在导演台气泡内完成，不跳转其他页面。
 */
import { computed, ref } from 'vue'
import { NImage, useMessage } from 'naive-ui'
import { regenerateAsset } from '@/api/assets'
import { regenerateShot, regenerateShotClip } from '@/api/storyboard'
import { reviewAsset } from '@/api/reviews'
import type { ReviewAction } from '@/api/reviews'
import MusicSongCard from './MusicSongCard.vue'
import MvKeyframesCard from './MvKeyframesCard.vue'
import MvOutputCard from './MvOutputCard.vue'
import { artifactGroups, type ArtifactItem, type AssetRef, type MvAssetItem } from './helpers'

const props = defineProps<{
  artifacts: ArtifactItem[]
  /** 所属项目：审核接口需要；缺失时隐藏审核按钮 */
  projectId?: string | null
}>()
const emit = defineEmits<{
  (e: 'refresh'): void
  /** 歌曲卡的后续动作：再来一版 / 做成 MV，交给父组件以对话形式发起 */
  (e: 'music-action', action: 'regenerate' | 'to-mv', item: ArtifactItem): void
  /** 图片产物「用这张图生成视频」：父组件把资产转存为参考图附件并聚焦输入框 */
  (e: 'use-image-for-video', asset: AssetRef): void
}>()

const message = useMessage()
/** 歌曲产物单独成组：播放 / 波形 / 下载 / 再来一版 / 做成 MV */
const musicItems = computed(() => props.artifacts.filter((a) => a.kind === 'music_song'))
/** MV 关键帧产物：分段网格预览；确认与重新生成走对话确认卡（P25） */
const mvKeyframeItems = computed(() =>
  props.artifacts.filter((a) => a.kind === 'mv_keyframes'),
)
/** MV 成片产物：播放 / 下载 */
const mvOutputItems = computed(() => props.artifacts.filter((a) => a.kind === 'mv_output'))
/** MV 形象资产（角色定妆 / 场景基准 / 道具锚定）：高清大图回显，点击可放大 */
const mvAssetItems = computed(() => props.artifacts.filter((a) => a.kind === 'mv_assets'))
const mvAssetCards = computed<MvAssetItem[]>(() => {
  const first = mvAssetItems.value[0]
  return (first?.items ?? []) as MvAssetItem[]
})
const ASSET_TYPE_TEXT: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}
/** 其余产物沿用原画廊分组（歌曲与 MV 各自成组，避免生成无法渲染的空卡片） */
const groups = computed(() =>
  artifactGroups(
    props.artifacts.filter(
      (a) =>
        a.kind !== 'music_song' &&
        a.kind !== 'mv_assets' &&
        a.kind !== 'mv_keyframes' &&
        a.kind !== 'mv_output',
    ),
  ),
)

function onMusicAction(action: 'regenerate' | 'to-mv', item: ArtifactItem): void {
  emit('music-action', action, item)
}
const busyKey = ref<string | null>(null)

function keyOf(a: ArtifactItem): string {
  return a.asset_id || a.composition_id || a.export_id || `${a.kind}-${a.name}`
}

function isImage(a: ArtifactItem): boolean {
  return a.kind === 'asset' || a.kind === 'keyframe'
}

function reviewText(a: ArtifactItem): string {
  if (a.review_status === 'pending') return '待审核'
  if (a.review_status === 'approved') return '已通过'
  if (a.review_status === 'rejected') return '已驳回'
  return ''
}

function canRegenerate(a: ArtifactItem): boolean {
  if (a.kind === 'asset') return !!a.asset_id
  return !!a.shot_id && (a.kind === 'keyframe' || a.kind === 'clip')
}

function canReview(a: ArtifactItem): boolean {
  return (
    !!props.projectId &&
    !!a.asset_id &&
    a.review_status === 'pending' &&
    (a.kind === 'asset' || a.kind === 'keyframe')
  )
}

function errorText(e: unknown): string {
  const err = e as { message?: string; detail?: string }
  return err?.detail || err?.message || '操作失败，请重试'
}

async function regenerate(a: ArtifactItem): Promise<void> {
  const key = keyOf(a)
  if (busyKey.value) return
  busyKey.value = key
  try {
    if (a.kind === 'asset' && a.asset_id) {
      await regenerateAsset(a.asset_id, {})
    } else if (a.kind === 'keyframe' && a.shot_id) {
      await regenerateShot(a.shot_id, { target: 'keyframe' })
    } else if (a.kind === 'clip' && a.shot_id) {
      await regenerateShotClip(a.shot_id)
    }
    message.success('已提交重新生成，完成后会出现在对话里')
    emit('refresh')
  } catch (e) {
    message.error(errorText(e))
  } finally {
    busyKey.value = null
  }
}

async function review(a: ArtifactItem, action: ReviewAction): Promise<void> {
  if (!props.projectId || !a.asset_id) return
  const key = keyOf(a)
  if (busyKey.value) return
  busyKey.value = key
  try {
    await reviewAsset(props.projectId, a.asset_id, {
      action,
      expected_version: a.version,
    })
    message.success(action === 'approve' ? '已审核通过' : '已驳回')
    emit('refresh')
  } catch (e) {
    message.error(errorText(e))
  } finally {
    busyKey.value = null
  }
}
</script>

<template>
  <div
    v-if="
      groups.length ||
      musicItems.length ||
      mvAssetItems.length ||
      mvKeyframeItems.length ||
      mvOutputItems.length
    "
    class="artifact-gallery"
  >
    <section v-if="musicItems.length" class="artifact-group">
      <div class="artifact-group-title">
        歌曲<span class="artifact-count">{{ musicItems.length }}</span>
      </div>
      <div class="artifact-row kind-music_song">
        <MusicSongCard
          v-for="a in musicItems"
          :key="a.ref_id || a.name"
          :item="a"
          @action="onMusicAction"
        />
      </div>
    </section>
    <section v-if="mvAssetItems.length" class="artifact-group">
      <div class="artifact-group-title">
        MV 形象资产<span class="artifact-count">{{ mvAssetCards.length }}</span>
      </div>
      <div class="artifact-row kind-mv_assets">
        <figure v-for="a in mvAssetCards" :key="a.asset_id" class="mv-asset-cell">
          <div class="mv-asset-media">
            <NImage
              :src="a.image_url"
              :preview-src="a.image_url"
              :img-props="{ alt: a.name, loading: 'lazy' }"
              width="100%"
              height="100%"
              object-fit="contain"
            />
          </div>
          <figcaption class="mv-asset-caption">
            <span class="mv-asset-type">{{ ASSET_TYPE_TEXT[a.asset_type] ?? a.asset_type }}</span>
            <span class="mv-asset-name" :title="a.name">{{ a.name }}</span>
          </figcaption>
        </figure>
      </div>
    </section>
    <section v-if="mvKeyframeItems.length" class="artifact-group">
      <div class="artifact-group-title">
        MV 关键帧<span class="artifact-count">{{ mvKeyframeItems.length }}</span>
      </div>
      <div class="artifact-row kind-mv_keyframes">
        <MvKeyframesCard
          v-for="a in mvKeyframeItems"
          :key="`${a.ref_id}-${a.attempt ?? 0}`"
          :item="a"
        />
      </div>
    </section>
    <section v-if="mvOutputItems.length" class="artifact-group">
      <div class="artifact-group-title">
        MV 成片<span class="artifact-count">{{ mvOutputItems.length }}</span>
      </div>
      <div class="artifact-row kind-mv_output">
        <MvOutputCard v-for="a in mvOutputItems" :key="a.ref_id || a.name" :item="a" />
      </div>
    </section>
    <section v-for="g in groups" :key="g.kind" class="artifact-group">
      <div class="artifact-group-title">
        {{ g.label }}<span class="artifact-count">{{ g.items.length }}</span>
      </div>
      <div class="artifact-row" :class="`kind-${g.kind}`">
        <div
          v-for="a in g.items"
          :key="keyOf(a)"
          class="artifact-card"
          :class="a.kind === 'asset' && a.asset_type ? `asset-${a.asset_type}` : ''"
        >
          <div v-if="isImage(a)" class="artifact-media">
            <NImage
              :src="a.thumb_url || a.playback_url || ''"
              :preview-src="a.playback_url || a.thumb_url || ''"
              :img-props="{ alt: a.name, loading: 'lazy' }"
              width="100%"
              height="100%"
              object-fit="contain"
            />
          </div>
          <video
            v-else-if="a.playback_url"
            class="artifact-video"
            controls
            playsinline
            preload="metadata"
            :src="a.playback_url"
            :poster="a.thumb_url || undefined"
          ></video>
          <div v-else class="artifact-media artifact-missing">文件不可用</div>

          <div class="artifact-meta">
            <span class="artifact-name" :title="a.name">{{ a.name || '未命名' }}</span>
            <span class="artifact-tags">
              <span v-if="a.version">v{{ a.version }}</span>
              <span v-if="a.episode">第 {{ a.episode }} 集</span>
              <span v-if="typeof a.duration === 'number'">{{ a.duration.toFixed(1) }}s</span>
              <span v-if="reviewText(a)" class="artifact-review" :class="a.review_status">
                {{ reviewText(a) }}
              </span>
            </span>
          </div>

          <div class="artifact-actions">
            <a
              v-if="a.download_url"
              class="artifact-action"
              :href="a.download_url"
              :download="a.name || undefined"
              @click.stop
            >下载</a>
            <button
              v-if="isImage(a) && a.asset_id"
              type="button"
              class="artifact-action"
              @click="emit('use-image-for-video', { asset_id: a.asset_id, name: a.name || '', asset_type: a.asset_type || a.kind })"
            >用这张图生成视频</button>
            <button
              v-if="canRegenerate(a)"
              type="button"
              class="artifact-action"
              :disabled="busyKey === keyOf(a)"
              @click="regenerate(a)"
            >{{ busyKey === keyOf(a) ? '提交中…' : '重新生成' }}</button>
            <template v-if="canReview(a)">
              <button
                type="button"
                class="artifact-action approve"
                :disabled="busyKey === keyOf(a)"
                @click="review(a, 'approve')"
              >通过</button>
              <button
                type="button"
                class="artifact-action reject"
                :disabled="busyKey === keyOf(a)"
                @click="review(a, 'reject')"
              >驳回</button>
            </template>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.artifact-gallery {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  margin-top: var(--sp-3);
}

.artifact-group-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 11px;
  color: var(--text-tertiary);
  margin-bottom: var(--sp-2);
}

.artifact-count {
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 8px;
  background: var(--bg-sunken);
  color: var(--text-secondary);
  font-size: 10px;
  line-height: 16px;
  text-align: center;
}

.artifact-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
}

.artifact-card {
  display: flex;
  flex-direction: column;
  width: 148px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  overflow: hidden;
  background: var(--bg-panel);
}

.artifact-row.kind-clip .artifact-card,
.artifact-row.kind-compose .artifact-card,
.artifact-row.kind-export .artifact-card {
  width: 248px;
}

.artifact-media {
  width: 100%;
  height: 150px;
  background: var(--media-backdrop);
  overflow: hidden;
}

/* MV 形象资产：角色竖版、场景横版、道具方版，点击走 NImage 预览看原图 */
.mv-asset-cell {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  margin: 0;
  width: 132px;
}
.mv-asset-media {
  width: 132px;
  height: 180px;
  border-radius: var(--radius-lg);
  overflow: hidden;
  background: var(--media-backdrop);
  cursor: zoom-in;
}
.mv-asset-media :deep(.n-image),
.mv-asset-media :deep(.n-image img) {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
}
.mv-asset-caption {
  display: flex;
  gap: var(--sp-1);
  min-width: 0;
  font-size: 11px;
  color: var(--text-tertiary);
}
.mv-asset-type {
  flex: 0 0 auto;
  color: var(--text-secondary);
}
.mv-asset-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 角色：竖版画幅优先，完整展示全身/半身，不再裁掉头部；
   场景/道具：给更宽的卡片与更高画框，尽量看清全貌 */
.artifact-card.asset-character {
  width: 148px;
}

.artifact-card.asset-character .artifact-media {
  height: 200px;
}

.artifact-card.asset-scene {
  width: 208px;
}

.artifact-card.asset-scene .artifact-media {
  height: 132px;
}

.artifact-card.asset-prop {
  width: 168px;
}

.artifact-card.asset-prop .artifact-media {
  height: 150px;
}

.artifact-row.kind-keyframe .artifact-media {
  height: 96px;
}

.artifact-row.kind-clip .artifact-media,
.artifact-row.kind-compose .artifact-media,
.artifact-row.kind-export .artifact-media {
  height: 132px;
}

.artifact-card :deep(.n-image) {
  width: 100%;
  height: 100%;
  cursor: zoom-in;
}

.artifact-card :deep(.n-image img) {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
}

.artifact-video {
  width: 100%;
  height: 132px;
  display: block;
  background: #000;
}

.artifact-missing {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 100%;
  font-size: 11px;
  color: var(--text-tertiary);
}

.artifact-meta {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--sp-2);
  min-width: 0;
}

.artifact-name {
  font-size: 12px;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.artifact-tags {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-1);
  font-size: 10px;
  color: var(--text-tertiary);
}

.artifact-review.pending {
  color: var(--warning-text, #b8860b);
}

.artifact-review.approved {
  color: var(--success-text, #2e7d32);
}

.artifact-review.rejected {
  color: var(--error-text, #c62828);
}

.artifact-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-1);
  padding: 0 var(--sp-2) var(--sp-2);
}

.artifact-action {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 var(--sp-2);
  font-size: 11px;
  color: var(--text-secondary);
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  text-decoration: none;
  cursor: pointer;
  transition: color var(--transition-fast), border-color var(--transition-fast);
}

.artifact-action:hover:not(:disabled) {
  color: var(--brand-hover);
  border-color: var(--brand-line);
}

.artifact-action:disabled {
  opacity: 0.55;
  cursor: default;
}

.artifact-action.approve:hover:not(:disabled) {
  color: var(--success-text, #2e7d32);
}

.artifact-action.reject:hover:not(:disabled) {
  color: var(--error-text, #c62828);
}
</style>
