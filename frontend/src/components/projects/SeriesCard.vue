<script setup lang="ts">
/**
 * 连续集卡片：与单集项目卡区分「这是一个片盒，而不是一集」。
 *
 * 视觉语言：16:9 横向封面（单集卡是 3:4 竖版海报），封面右缘一条竖向胶片脊，
 * 每格代表一集、已完成的集用成功色点亮，让「多集进度」在封面阶段就可读，
 * 而不是只能看下面的进度条。所有色值走 DESIGN.md 令牌，不引入新色。
 */
import { computed, ref, watch } from 'vue'
import { NButton, NDropdown, NProgress } from 'naive-ui'
import type { DropdownOption } from 'naive-ui'
import type { SeriesListItem } from '@/types/series'
import { relativeTime } from '@/utils/time'

const props = defineProps<{
  series: SeriesListItem
  /** 列表序号，用于错峰入场动画 */
  index: number
  /** 真实封面地址；空串表示还没有可用图片 */
  coverUrl?: string
}>()
const emit = defineEmits<{
  open: [id: string]
  action: [key: string, series: SeriesListItem]
}>()

const STATUS_LABEL: Record<SeriesListItem['status'], string> = {
  active: '进行中',
  archived: '已归档',
}

const statusLabel = computed(() => STATUS_LABEL[props.series.status])
const coverChar = computed(() => {
  const ch = props.series.name.trim().charAt(0)
  return ch ? ch.toUpperCase() : 'S'
})
const animationDelay = computed(() => `${Math.min(props.index, 12) * 0.045}s`)
const updatedTitle = computed(() => new Date(props.series.updated_at).toLocaleString('zh-CN'))
const updatedText = computed(() => relativeTime(props.series.updated_at))

const coverFailed = ref(false)
const showImage = computed(() => Boolean(props.coverUrl) && !coverFailed.value)
watch(
  () => props.coverUrl,
  () => {
    coverFailed.value = false
  },
)

const total = computed(() => props.series.episode_count ?? 0)
const confirmed = computed(() => props.series.confirmed_script_count ?? 0)
const completed = computed(() => props.series.completed_video_count ?? 0)
const percent = computed(() =>
  total.value > 0 ? Math.round((completed.value / total.value) * 100) : 0,
)

/** 胶片脊：最多 8 格，超过 8 集只表达比例，不把卡片撑高 */
const SPINE_MAX = 8
const spineSegments = computed(() => Math.min(total.value, SPINE_MAX))
const spineDone = computed(() => {
  if (total.value === 0) return 0
  return Math.min(SPINE_MAX, Math.round((completed.value / total.value) * SPINE_MAX))
})

const menuOptions = computed<DropdownOption[]>(() =>
  props.series.status === 'active'
    ? [{ key: 'archive', label: '归档连续集' }]
    : [{ key: 'unarchive', label: '恢复连续集' }],
)

function onCardKey(e: KeyboardEvent) {
  if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault()
    emit('open', props.series.id)
  }
}
</script>

<template>
  <article
    class="series-card"
    role="button"
    tabindex="0"
    :aria-label="`打开连续集 ${series.name}`"
    :style="{ animationDelay }"
    @click="emit('open', series.id)"
    @keydown="onCardKey"
  >
    <div class="cover" :class="{ 'has-image': showImage }">
      <img
        v-if="coverUrl"
        v-show="showImage"
        class="cover-img"
        :src="coverUrl"
        :alt="`${series.name} 封面`"
        loading="lazy"
        decoding="async"
        @error="coverFailed = true"
      />
      <template v-if="!showImage">
        <span class="cover-orb" aria-hidden="true" />
        <span class="cover-char" aria-hidden="true">{{ coverChar }}</span>
      </template>

      <span class="kind-badge">连续集</span>
      <span class="status-badge" :class="`is-${series.status}`">{{ statusLabel }}</span>
      <span class="episode-count"><b>{{ total }}</b> 集</span>

      <!-- 胶片脊：一格一集，已完成的集点亮 -->
      <div v-if="total > 0" class="spine" aria-hidden="true">
        <span
          v-for="seg in spineSegments"
          :key="seg"
          class="spine-seg"
          :class="{ 'is-done': seg <= spineDone }"
        />
      </div>
    </div>

    <div class="card-body">
      <div class="card-title-row">
        <h3 class="card-title" :title="series.name">{{ series.name }}</h3>
        <n-dropdown
          trigger="click"
          :options="menuOptions"
          @select="emit('action', String($event), series)"
          @click.stop
        >
          <n-button quaternary size="tiny" class="more-btn" aria-label="更多操作" @click.stop>⋯</n-button>
        </n-dropdown>
      </div>

      <div class="card-meta">
        <span>多集连续创作</span>
        <span class="meta-dot" aria-hidden="true">·</span>
        <span :title="updatedTitle">更新于 {{ updatedText }}</span>
      </div>

      <div class="progress-block">
        <div class="progress-head">
          <span class="progress-text">已确认剧情 {{ confirmed }} 集</span>
          <span class="progress-count">{{ completed }}/{{ total }} 集</span>
        </div>
        <div v-if="total > 0" class="progress-track">
          <n-progress
            class="progress-bar"
            type="line"
            :percentage="percent"
            :height="5"
            :border-radius="3"
            :show-indicator="false"
            :color="percent >= 100 ? 'var(--state-success)' : 'var(--brand-primary)'"
            :rail-color="'var(--border-subtle)'"
            :aria-label="`成片完成 ${completed} / ${total} 集`"
          />
        </div>
        <div v-else class="progress-track is-empty" aria-hidden="true" />
      </div>
    </div>
  </article>
</template>

<style scoped>
.series-card {
  position: relative;
  display: flex;
  flex-direction: column;
  border: 1px solid transparent;
  border-radius: var(--radius-xl);
  /* 与 ProjectCard 同一套卡面材质：面板面 + 顶缘内高光，不用阴影堆层级 */
  background:
    linear-gradient(180deg, var(--overlay-hover) 0%, transparent 38%, transparent 100%) padding-box,
    linear-gradient(var(--bg-elevated), var(--bg-elevated)) padding-box,
    linear-gradient(180deg, var(--border-strong) 0%, var(--border-subtle) 42%, var(--border-subtle) 100%)
      border-box;
  box-shadow: var(--card-sheen);
  overflow: hidden;
  cursor: pointer;
  transition:
    background var(--transition-fast),
    transform var(--transition-fast),
    box-shadow var(--transition-fast);
  animation: series-card-fade-up 0.4s var(--ease-out) both;
}
@keyframes series-card-fade-up {
  from {
    opacity: 0;
    transform: translateY(10px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}
.series-card:hover {
  background:
    linear-gradient(180deg, var(--overlay-active) 0%, transparent 42%) padding-box,
    linear-gradient(var(--bg-elevated), var(--bg-elevated)) padding-box,
    linear-gradient(180deg, var(--brand-line) 0%, var(--border-strong) 100%) border-box;
  box-shadow: var(--card-sheen-strong), var(--shadow-glow);
  transform: translateY(-2px);
}
.series-card:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
}
@media (prefers-reduced-motion: reduce) {
  .series-card {
    animation: none;
    transition: none;
  }
  .series-card:hover {
    transform: none;
  }
}

/* ---------- 封面：16:9 横向，和单集卡的 3:4 海报形成「片盒 vs 单张」的对比 ---------- */
.cover {
  position: relative;
  aspect-ratio: 16 / 9;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border-bottom: 1px solid var(--border-subtle);
  background: linear-gradient(160deg, var(--bg-elevated) 0%, var(--bg-sunken) 100%);
}
.cover::before {
  content: '';
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(to right, var(--neutral-line) 1px, transparent 1px),
    linear-gradient(to bottom, var(--neutral-line) 1px, transparent 1px);
  background-size: 24px 24px;
  opacity: 0.5;
  pointer-events: none;
}
.cover.has-image::before {
  display: none;
}
.cover-img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  object-position: center 26%;
  display: block;
  transition: transform var(--transition-base);
}
.series-card:hover .cover-img {
  transform: scale(1.03);
}
.cover.has-image::after {
  content: '';
  position: absolute;
  inset: 0;
  background: linear-gradient(
    180deg,
    var(--scrim) 0%,
    transparent 38%,
    transparent 66%,
    var(--scrim) 100%
  );
  opacity: 0.72;
  pointer-events: none;
}
.cover-orb {
  position: absolute;
  width: 170px;
  height: 170px;
  border-radius: 50%;
  background: radial-gradient(
    circle at 50% 46%,
    var(--brand-line) 0%,
    var(--brand-soft) 34%,
    transparent 70%
  );
  transition: background var(--transition-base);
}
.series-card:hover .cover-orb {
  background: radial-gradient(
    circle at 50% 46%,
    var(--brand-hover) 0%,
    var(--brand-line) 30%,
    transparent 72%
  );
}
.cover-char {
  position: relative;
  font-family: var(--font-display);
  font-size: 34px;
  font-weight: 700;
  line-height: 1;
  letter-spacing: -0.02em;
  color: var(--border-strong);
  text-shadow: 0 0 20px var(--brand-glow);
  user-select: none;
  transition: color var(--transition-base);
}
.series-card:hover .cover-char {
  color: var(--text-tertiary);
}

.kind-badge {
  position: absolute;
  top: 10px;
  left: 10px;
  padding: 0 8px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 18px;
  letter-spacing: 0.3px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  color: var(--brand-primary);
  backdrop-filter: blur(4px);
}
.status-badge {
  position: absolute;
  top: 10px;
  right: 10px;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  font-size: 11.5px;
  line-height: 17px;
  font-weight: 500;
  border-radius: var(--radius-pill);
  border: 1px solid transparent;
  white-space: nowrap;
  backdrop-filter: blur(4px);
}
.status-badge::before {
  content: '';
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
  flex: none;
}
.status-badge.is-active {
  color: var(--brand-hover);
  background: var(--brand-soft);
  border-color: var(--brand-line);
}
.status-badge.is-archived {
  color: var(--text-tertiary);
  background: var(--muted-soft);
  border-color: var(--muted-line);
}
.episode-count {
  position: absolute;
  left: 10px;
  bottom: 10px;
  padding: 0 8px;
  font-size: 11px;
  line-height: 18px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  color: var(--text-secondary);
  backdrop-filter: blur(4px);
}
.episode-count b {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

/* 胶片脊：右侧竖向格子，一格一集；已完成的格用成功色 */
.spine {
  position: absolute;
  right: 10px;
  bottom: 10px;
  display: flex;
  flex-direction: column;
  gap: 3px;
  align-items: center;
}
.spine-seg {
  width: 14px;
  height: 3px;
  border-radius: 1px;
  background: var(--border-strong);
}
.spine-seg.is-done {
  background: var(--state-success);
}

/* ---------- 卡身 ---------- */
.card-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  padding: var(--sp-4);
}
.card-title-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-2);
}
.card-title {
  flex: 1;
  min-width: 0;
  margin: 0;
  font-family: var(--font-display);
  font-size: 15.5px;
  line-height: 22px;
  font-weight: 600;
  letter-spacing: -0.008em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.more-btn {
  color: var(--text-secondary);
  flex: none;
  min-width: 28px;
  min-height: 28px;
  margin-top: -3px;
}
.more-btn:hover {
  color: var(--text-primary);
}
.card-meta {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 3px;
  font-size: 12px;
  line-height: 18px;
  color: var(--text-tertiary);
  white-space: nowrap;
  overflow: hidden;
}
.meta-dot {
  color: var(--border-strong);
}

.progress-block {
  margin-top: auto;
  padding-top: var(--sp-3);
  min-height: 46px;
}
.progress-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.progress-text {
  font-size: 12px;
  line-height: 18px;
  color: var(--text-secondary);
  white-space: nowrap;
}
.progress-count {
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 18px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.progress-track {
  display: flex;
  align-items: center;
  gap: 6px;
  height: 12px;
  margin-top: 6px;
}
.progress-track.is-empty {
  display: none;
}

@media (max-width: 480px) {
  .card-body {
    padding: var(--sp-2) var(--sp-3);
  }
  .card-title {
    font-size: 13.5px;
    line-height: 19px;
  }
  .card-meta {
    font-size: 11px;
  }
  .more-btn {
    min-width: 24px;
    min-height: 24px;
    margin-top: -1px;
  }
}
</style>
