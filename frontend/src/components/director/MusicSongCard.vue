<script setup lang="ts">
/**
 * 歌曲产物卡片（媒体对话 MC4 / §7.1）。
 *
 * 只消费后端写入 payload.artifacts 的真实产物（kind=music_song）：
 * 播放 / 波形 / 下载 / 再来一版 / 做成 MV。
 * 音频 URL 失效（文件被清理）时显示「已清理」，不伪造可播放状态。
 */
import { computed, ref } from 'vue'
import { useMessage } from 'naive-ui'
import { musicAudioUrl, musicWaveformUrl } from '@/api/music'
import type { ArtifactItem } from './helpers'

const props = defineProps<{
  item: ArtifactItem
}>()

const emit = defineEmits<{
  /** 交给父组件以对话形式发起后续动作（再来一版 / 做成 MV） */
  (e: 'action', action: 'regenerate' | 'to-mv', item: ArtifactItem): void
}>()

const message = useMessage()
const missing = ref(false)

const audioSrc = computed(() => {
  if (props.item.audio_url) return props.item.audio_url
  const id = props.item.ref_id
  return id ? musicAudioUrl(id) : ''
})

const waveSrc = computed(() => {
  if (props.item.waveform_url) return props.item.waveform_url
  const id = props.item.ref_id
  return id ? musicWaveformUrl(id) : ''
})

const downloadUrl = computed(
  () => props.item.download_url || (audioSrc.value ? `${audioSrc.value}?download=1` : ''),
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
  message.warning('这首歌的音频文件已清理，无法播放')
}

function act(action: 'regenerate' | 'to-mv'): void {
  if (!props.item.ref_id) {
    message.warning('缺少歌曲标识，无法继续')
    return
  }
  emit('action', action, props.item)
}
</script>

<template>
  <div class="music-card">
    <div class="music-head">
      <span class="music-icon" aria-hidden="true">🎵</span>
      <div class="music-title-wrap">
        <span class="music-title" :title="item.title || item.name">
          {{ item.title || item.name || '未命名歌曲' }}
        </span>
        <span class="music-tags">
          <span v-if="item.style">{{ item.style }}</span>
          <span v-if="durationText">{{ durationText }}</span>
        </span>
      </div>
    </div>

    <div v-if="missing" class="music-missing">已清理</div>
    <audio
      v-else-if="audioSrc"
      class="music-audio"
      controls
      preload="metadata"
      :src="audioSrc"
      @error="onMediaError"
    ></audio>
    <div v-else class="music-missing">音频不可用</div>

    <img
      v-if="!missing && waveSrc"
      class="music-wave"
      :src="waveSrc"
      alt="波形"
      loading="lazy"
    />

    <div class="music-actions">
      <a v-if="!missing && downloadUrl" class="music-action" :href="downloadUrl" download>下载</a>
      <button type="button" class="music-action" :disabled="missing" @click="act('regenerate')">
        再来一版
      </button>
      <button type="button" class="music-action" :disabled="missing" @click="act('to-mv')">
        做成 MV
      </button>
    </div>
  </div>
</template>

<style scoped>
.music-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  width: 268px;
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.music-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}
.music-icon {
  font-size: 18px;
  line-height: 1;
}
.music-title-wrap {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.music-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.music-tags {
  display: flex;
  gap: var(--sp-2);
  font-size: 11px;
  color: var(--text-tertiary);
}
.music-audio {
  width: 100%;
  height: 32px;
}
.music-wave {
  width: 100%;
  height: 48px;
  object-fit: fill;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
.music-missing {
  padding: var(--sp-2);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  color: var(--text-tertiary);
  font-size: 12px;
  text-align: center;
}
.music-actions {
  display: flex;
  gap: var(--sp-2);
}
.music-action {
  padding: 2px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
  text-decoration: none;
}
.music-action:hover:not(:disabled) {
  color: var(--text-primary);
  border-color: var(--border-strong);
}
.music-action:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
</style>
