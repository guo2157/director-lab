<script setup lang="ts">
/**
 * MV 成片产物卡片（媒体对话 MC5 / 7.2 节）。
 *
 * 只消费后端写入 payload.artifacts 的真实产物（kind=mv_output）：
 * 播放 / 下载。成片文件被清理时显示「已清理」，不伪造可播放状态。
 */
import { computed, ref } from 'vue'
import { useMessage } from 'naive-ui'
import type { ArtifactItem } from './helpers'

const props = defineProps<{
  item: ArtifactItem
}>()

const message = useMessage()
const missing = ref(false)

const videoSrc = computed(() => props.item.video_url || props.item.playback_url || '')
const downloadUrl = computed(
  () => props.item.download_url || (videoSrc.value ? `${videoSrc.value}?download=1` : ''),
)
const durationText = computed(() => {
  const ms = props.item.duration_ms
  if (typeof ms === 'number' && ms > 0) {
    const total = Math.round(ms / 1000)
    const mm = Math.floor(total / 60)
    const ss = total % 60
    return `${mm}:${String(ss).padStart(2, '0')}`
  }
  return ''
})

function onMediaError(): void {
  missing.value = true
  message.warning('这支 MV 的成片文件已清理，无法播放')
}
</script>

<template>
  <div class="mv-output-card">
    <div class="mv-head">
      <span class="mv-icon" aria-hidden="true">🎬</span>
      <div class="mv-title-wrap">
        <span class="mv-title" :title="item.name">{{ item.name || 'MV 成片' }}</span>
        <span class="mv-tags">
          <span v-if="durationText">{{ durationText }}</span>
        </span>
      </div>
    </div>
    <div v-if="missing" class="mv-missing">已清理</div>
    <video
      v-else-if="videoSrc"
      class="mv-video"
      controls
      playsinline
      preload="metadata"
      :src="videoSrc"
      @error="onMediaError"
    ></video>
    <div v-else class="mv-missing">成片不可用</div>
    <div class="mv-actions">
      <a v-if="!missing && downloadUrl" class="mv-action" :href="downloadUrl" download>下载</a>
    </div>
  </div>
</template>

<style scoped>
.mv-output-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  width: 268px;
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
.mv-video {
  width: 100%;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.mv-missing {
  padding: var(--sp-2);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  color: var(--text-tertiary);
  font-size: 12px;
  text-align: center;
}
.mv-actions {
  display: flex;
  gap: var(--sp-2);
}
.mv-action {
  padding: 2px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
  text-decoration: none;
}
.mv-action:hover {
  color: var(--text-primary);
  border-color: var(--border-strong);
}
</style>
