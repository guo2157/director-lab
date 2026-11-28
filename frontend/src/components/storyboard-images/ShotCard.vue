<script setup lang="ts">
/**
 * 分镜图卡片：缩略图为主体，状态角标压在图上。
 *
 * 信息分层（按 DESIGN.md「内容优先」）：
 *   图 → 镜号 + 标题 → 一行画面摘要 → 常驻操作条（ShotCardActions）
 * 提示词全文、任务类型、参考图数量都在详情弹窗里看——卡片只留一行摘要，
 * 不在每张卡上堆条件标签。
 */
import { computed } from 'vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import type { Shot } from '@/types/script'
import { shotStatus, shotThumbUrl } from './types'
import type { StatusKind } from './types'
import { promptDigest } from './promptSummary'
import ShotCardActions from './ShotCardActions.vue'

const props = withDefaults(
  defineProps<{
    shot: Shot
    /** 全片镜号 */
    seq: number
    selected?: boolean
    selectable?: boolean
    /** 在途任务文案（排队中 / 生成中 42%），空表示无在途任务 */
    inflightText?: string
    failed?: boolean
    failedMessage?: string
    /** 该卡有写操作在进行（替换 / 重新生成） */
    busy?: boolean
    prompt: string
    /** Phase D：项目开启分镜图审核时显示审核标记与「参考资产已更新」提示 */
    reviewEnabled?: boolean
  }>(),
  {
    selected: false,
    selectable: true,
    inflightText: '',
    failed: false,
    failedMessage: '',
    busy: false,
    prompt: '',
    reviewEnabled: false,
  },
)

const emit = defineEmits<{
  select: [boolean]
  open: []
  generate: []
  replace: []
}>()

const thumbUrl = computed(() => shotThumbUrl(props.shot))
const hasKeyframe = computed(() => Boolean(props.shot.current_assets?.keyframe))
const status = computed(() => shotStatus(props.shot, { inflightText: props.inflightText, failed: props.failed }))
const title = computed(() => props.shot.title || `镜头 ${props.seq}`)

/** Phase D：分镜图审核标记（开关关闭时不计算、不渲染） */
const reviewStatus = computed<{ kind: StatusKind; label: string } | null>(() => {
  if (!props.reviewEnabled) return null
  const kf = props.shot.current_assets?.keyframe
  if (!kf) return null
  if (kf.review_stale) return { kind: 'stale', label: '参考资产已更新，请重新审核' }
  const review = kf.review_status ?? null
  if (!review) return { kind: 'pending', label: '待审核' }
  if (review === 'approved') return { kind: 'succeeded', label: '已通过审核' }
  if (review === 'rejected') return { kind: 'failed', label: '审核未通过' }
  return { kind: 'stale', label: '需修改' }
})
const primaryLabel = computed(() => {
  if (props.inflightText) return props.inflightText
  return hasKeyframe.value ? '重新生成' : '生成分镜图'
})

/** 卡片摘要：只取【目标画面】一行；其余结构化段落进详情看 */
const summary = computed(() => {
  const raw = (props.prompt || '').trim()
  if (!raw) return ''
  const digest = promptDigest(raw)
  if (digest.body) return digest.body
  return digest.structured ? '结构化提示词：任务与画面要求见详情' : raw.replace(/\s+/g, ' ')
})

function onPick(e: Event) {
  emit('select', (e.target as HTMLInputElement).checked)
}
</script>

<template>
  <article
    class="sb-card"
    :class="{
      'is-selected': selected,
      'is-inflight': !!inflightText,
      'is-failed': failed,
      'is-blank': !hasKeyframe,
    }"
    tabindex="0"
    @click="emit('open')"
    @keydown.enter.prevent="emit('open')"
  >
    <div class="sb-thumb">
      <img v-if="thumbUrl" :src="thumbUrl" :alt="`镜 ${seq} 分镜图`" loading="lazy" />
      <div v-else class="sb-thumb-empty">
        <span class="sb-thumb-hint">{{ inflightText || '尚未生成分镜图' }}</span>
      </div>

      <label v-if="selectable" class="sb-pick" @click.stop>
        <input type="checkbox" :checked="selected" :aria-label="`勾选镜 ${seq}`" @change="onPick" />
      </label>

      <span class="sb-badge" :class="{ 'is-quiet': status.kind === 'succeeded' }">
        <StatusTag :status="status.kind" :label="status.label" />
      </span>

    </div>

    <div class="sb-body">
      <div class="sb-head">
        <span class="sb-seq">{{ String(seq).padStart(2, '0') }}</span>
        <h3 class="sb-title" :title="title">{{ title }}</h3>
      </div>

      <p v-if="failedMessage" class="sb-error" :title="failedMessage">失败：{{ failedMessage }}</p>

      <!-- Phase D：审核结论 / 审核过期提示 -->
      <div v-if="reviewStatus" class="sb-review">
        <StatusTag :status="reviewStatus.kind" :label="reviewStatus.label" />
      </div>

      <p v-if="summary" class="sb-summary" :title="summary">{{ summary }}</p>
      <p v-else class="sb-summary is-empty">尚未生成分镜图提示词</p>
    </div>

    <ShotCardActions
      :has-keyframe="hasKeyframe"
      :inflight-text="inflightText"
      :busy="busy"
      :primary-label="primaryLabel"
      @generate="emit('generate')"
      @replace="emit('replace')"
    />
  </article>
</template>

<style scoped>
.sb-card {
  display: flex;
  flex-direction: column;
  min-width: 0;
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  overflow: hidden;
  cursor: pointer;
  transition: border-color var(--transition-fast), box-shadow var(--transition-fast);
}
.sb-card:hover {
  border-color: var(--border-strong);
  box-shadow: var(--shadow-card);
}
.sb-card:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.sb-card.is-selected,
.sb-card.is-inflight {
  border-color: var(--brand-line);
}
.sb-card.is-failed {
  border-color: var(--danger-line);
}

/* 图为卡片主体：比例跟随项目画幅（--sb-thumb-ratio），图片未到时高度不变。
   min-height: 0 必须显式声明 —— flex item 默认 min-height:auto，会让内容
   把容器撑破 aspect-ratio。img 必须绝对定位 —— 否则 height:100% 相对
   aspect-ratio 推导高度形成循环依赖，浏览器回退到图片固有比例。
   受控实验（215px 宽）：把比例改 1:1 应 215px、改 16:9 应 121px，
   修前两者实测都是 377px —— 说明 aspect-ratio 完全没生效，高度由图片固有
   229×400 决定。本例看起来「正常」纯属巧合（0.573 ≈ 9:16 的 0.5625），
   一旦项目是横屏画幅就会高出 3 倍。 */
.sb-thumb {
  position: relative;
  width: 100%;
  aspect-ratio: var(--sb-thumb-ratio, 16 / 9);
  min-height: 0;
  overflow: hidden;
  background: var(--bg-sunken);
  border-bottom: 1px solid var(--border-subtle);
}
.sb-thumb img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
  transition: opacity var(--transition-fast);
}
.sb-card:hover .sb-thumb img {
  opacity: 0.94;
}
.sb-thumb-empty {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--sp-2);
  text-align: center;
}
.sb-thumb-hint {
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-tertiary);
}

.sb-pick {
  position: absolute;
  top: var(--sp-2);
  left: var(--sp-2);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  background: var(--bg-elevated);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  cursor: pointer;
  z-index: 2;
}
.sb-pick input {
  width: 13px;
  height: 13px;
  margin: 0;
  accent-color: var(--brand-primary);
  cursor: pointer;
}
.sb-badge {
  position: absolute;
  top: var(--sp-2);
  right: var(--sp-2);
  z-index: 2;
  display: inline-flex;
  padding: 1px;
  background: var(--scrim);
  border-radius: var(--radius-sm);
  transition: opacity var(--transition-fast);
}
/* 已完成是常态：26 张卡都挂绿标等于噪声，只在悬停/聚焦时显形 */
.sb-badge.is-quiet {
  opacity: 0.55;
}
.sb-card:hover .sb-badge.is-quiet,
.sb-card:focus-within .sb-badge.is-quiet {
  opacity: 1;
}
.sb-body {
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
  min-width: 0;
  padding: var(--sp-3) var(--sp-3) var(--sp-2);
}
.sb-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  min-width: 0;
}
.sb-seq {
  flex: none;
  font-family: var(--font-mono);
  font-size: 11px;
  letter-spacing: 0.04em;
  color: var(--text-tertiary);
}
.sb-title {
  margin: 0;
  min-width: 0;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sb-error {
  margin: 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--danger);
  background: var(--danger-soft);
  border-radius: var(--radius-sm);
  padding: 2px var(--sp-2);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.sb-review {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

/* 摘要只留一行：正文用界面字体扫描，等宽只留给镜号这类数字 */
.sb-summary {
  margin: 0;
  min-height: 20px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sb-summary.is-empty {
  color: var(--text-tertiary);
}
</style>
