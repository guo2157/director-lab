<script setup lang="ts">
/**
 * MV 关键帧产物卡片（媒体对话 MC5 / 7.2 节）。
 *
 * 只消费后端写入 payload.artifacts 的真实产物（kind=mv_keyframes）：
 * 逐段关键帧网格加点击预览。是否继续生成由对话里的确认卡决定，
 * 卡片本身不发裁决，避免绕开 pending_resolver（P25）。
 */
import { computed, ref } from 'vue'
import { NImage, useMessage } from 'naive-ui'
import type { ArtifactItem, MvKeyframeItem } from './helpers'

const props = defineProps<{
  item: ArtifactItem
}>()

const message = useMessage()
/** 加载失败的分段：仅影响展示，不伪造可预览状态 */
const missingIds = ref<Set<string>>(new Set())

const items = computed<MvKeyframeItem[]>(
  () => (props.item.items ?? []) as MvKeyframeItem[],
)
const attemptText = computed(() => {
  const n = props.item.attempt
  return typeof n === 'number' && n > 0 ? `重生成 ${n} 次` : ''
})

function markMissing(segmentId: string): void {
  missingIds.value = new Set(missingIds.value).add(segmentId)
  message.warning('这张关键帧已清理，无法预览')
}
</script>

<template>
  <div class="mv-keyframes-card">
    <div class="mv-head">
      <span class="mv-icon" aria-hidden="true">🎞️</span>
      <div class="mv-title-wrap">
        <span class="mv-title">{{ item.name || 'MV 关键帧' }}</span>
        <span class="mv-tags">
          <span>{{ items.length }} 段</span>
          <span v-if="attemptText">{{ attemptText }}</span>
        </span>
      </div>
    </div>
    <div v-if="items.length" class="mv-grid">
      <figure v-for="seg in items" :key="seg.segment_id" class="mv-cell">
        <div class="mv-media">
          <NImage
            v-if="!missingIds.has(seg.segment_id)"
            :src="seg.keyframe_url"
            :preview-src="seg.keyframe_url"
            :img-props="{
              alt: `第 ${seg.seq} 段关键帧`,
              loading: 'lazy',
              onError: () => markMissing(seg.segment_id),
            }"
            width="100%"
            height="100%"
            object-fit="cover"
          />
          <div v-else class="mv-missing">已清理</div>
        </div>
        <figcaption class="mv-caption" :title="seg.description || ''">
          <span class="mv-seq">#{{ seg.seq }}</span>
          <span class="mv-desc">{{ seg.description || '未填写画面描述' }}</span>
        </figcaption>
      </figure>
    </div>
    <div v-else class="mv-missing">关键帧尚未生成</div>
  </div>
</template>

<style scoped>
.mv-keyframes-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  width: 100%;
  max-width: 460px;
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.mv-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}
.mv-icon {
  font-size: 18px;
  line-height: 1;
}
.mv-title-wrap {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.mv-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mv-tags {
  display: flex;
  gap: var(--sp-2);
  font-size: 11px;
  color: var(--text-tertiary);
}
.mv-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(96px, 1fr));
  gap: var(--sp-2);
}
.mv-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin: 0;
  min-width: 0;
}
.mv-media {
  position: relative;
  width: 100%;
  aspect-ratio: 1 / 1;
  overflow: hidden;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.mv-caption {
  display: flex;
  gap: 4px;
  min-width: 0;
  font-size: 11px;
  color: var(--text-tertiary);
}
.mv-seq {
  flex: 0 0 auto;
  color: var(--text-secondary);
}
.mv-desc {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mv-missing {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
  min-height: 48px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  color: var(--text-tertiary);
  font-size: 12px;
  text-align: center;
}
</style>
