<script setup lang="ts">
/**
 * 审核记录时间线。
 *
 * 折叠规则：按「审核对象 + 版本」把连续记录合并成一组（如「剧本草稿 · 审核 4 轮」），
 * 组间以竖线 + 节点表达时间序列（最新在上），默认只展开最新一组，其余点击展开历史。
 * 节点颜色使用语义令牌（成功 / 警告 / 失败 / 进行中），并配合文字标签，不单靠颜色表意。
 */
import { computed, ref, watch } from 'vue'
import type { ReviewCard } from '@/api/agent'
import StatusTag from '@/components/ui/StatusTag.vue'
import SkeletonList from '@/components/ui/SkeletonList.vue'
import { fmtTime } from './helpers'
import { domainLabelOf as domainLabelOfPure, targetLabelFor, paramRows } from './reviewParams'

const props = withDefaults(
  defineProps<{
    cards: ReviewCard[]
    loading?: boolean
    /** 嵌入右栏任务上下文：去掉外层分隔线与标题，由父容器提供小标题 */
    embedded?: boolean
    /** 正在裁决的确认卡 ID（按钮置灰，避免重复点击） */
    resolvingId?: string | null
  }>(),
  { loading: false, embedded: false, resolvingId: null },
)

/** 裁决事件：带上卡片 ID（confirmation_id），由父组件提交后端 */
const emit = defineEmits<{
  resolve: [card: ReviewCard, action: string]
}>()

type Tone = 'success' | 'warning' | 'danger' | 'running' | 'muted'
type TagKind = 'pending' | 'running' | 'succeeded' | 'failed' | 'locked' | 'stale'

interface StatusMeta {
  label: string
  kind: TagKind
  tone: Tone
}

/** 审核状态 → 中文标签 + 语义令牌（颜色只作辅助通道） */
const STATUS_META: Record<string, StatusMeta> = {
  pending: { label: '待审核', kind: 'pending', tone: 'warning' },
  approved: { label: '已通过', kind: 'succeeded', tone: 'success' },
  rejected: { label: '已驳回', kind: 'failed', tone: 'danger' },
  revision_requested: { label: '修改中', kind: 'running', tone: 'running' },
  cancelled: { label: '已取消', kind: 'stale', tone: 'muted' },
  deferred: { label: '已暂缓', kind: 'locked', tone: 'muted' },
  expired: { label: '已过期', kind: 'stale', tone: 'muted' },
}

function metaOf(status: string): StatusMeta {
  return STATUS_META[status] ?? { label: status, kind: 'locked', tone: 'muted' }
}

/** 领域标签：短剧 / 音乐 / MV / 口播 / 唱歌 / 音色 / 对话（优先用后端 domain_label，缺失时按 domain 兜底） */
function domainLabelOf(r: ReviewCard): string | null {
  return domainLabelOfPure(r.domain, r.domain_label)
}

/** 审核对象/参数中文名称（剧本草稿 / 口播参数 / 唱歌参数 / 克隆音色 …） */
function targetLabel(r: ReviewCard): string {
  return targetLabelFor(r.target_type, r.target_version)
}

/** 参数卡的结构化 key-value 行（口播 / 唱歌参数卡） */
function paramRowsOf(r: ReviewCard): Array<{ k: string; v: string }> {
  return paramRows(r.params)
}

interface ReviewGroup {
  key: string
  label: string
  domainLabel: string | null
  status: StatusMeta
  rounds: ReviewCard[]
  latestAt: string | null
}

/** 按版本倒序、同版本按轮次倒序，保证同类记录相邻（连续）便于合并 */
const sortedCards = computed(() =>
  [...props.cards].sort((a, b) => {
    const va = a.target_version ?? -1
    const vb = b.target_version ?? -1
    if (va !== vb) return vb - va
    return (b.round ?? 0) - (a.round ?? 0)
  }),
)

const groups = computed<ReviewGroup[]>(() => {
  const out: ReviewGroup[] = []
  for (const r of sortedCards.value) {
    const key = `${r.target_type}:${r.target_version ?? 0}`
    const last = out[out.length - 1]
    if (last && last.key === key) {
      last.rounds.push(r)
      continue
    }
    out.push({
      key,
      label: targetLabel(r),
      domainLabel: domainLabelOf(r),
      status: metaOf(r.status),
      rounds: [r],
      latestAt: r.created_at,
    })
  }
  // 组内按轮次升序（时间从上往下递进），最新一轮落在组尾
  for (const g of out) g.rounds.sort((a, b) => (a.round ?? 0) - (b.round ?? 0))
  return out
})

const totalRounds = computed(() => props.cards.length)

/** 展开的组：默认只展开最新一组 */
const expandedKeys = ref<string[]>([])

watch(
  groups,
  (list) => {
    expandedKeys.value = list.length ? [list[0].key] : []
  },
  { immediate: true },
)

function isOpen(key: string): boolean {
  return expandedKeys.value.includes(key)
}

function toggle(key: string): void {
  expandedKeys.value = isOpen(key)
    ? expandedKeys.value.filter((k) => k !== key)
    : [...expandedKeys.value, key]
}
</script>

<template>
  <section
    class="review-timeline"
    :class="{ 'is-embedded': embedded }"
    aria-label="审核记录"
  >
    <div v-if="!embedded" class="tl-caption">
      <span class="tl-caption-title">审核记录</span>
      <span class="tl-caption-meta">
        {{ groups.length }} 类 · {{ totalRounds }} 条
      </span>
    </div>

    <SkeletonList v-if="loading && !groups.length" variant="row" :rows="3" />

    <ol v-else class="tl-list">
      <li v-for="(g, gi) in groups" :key="g.key" class="tl-item" :class="`tone-${g.status.tone}`">
        <span class="tl-node" aria-hidden="true" />
        <div class="tl-body">
          <button
            type="button"
            class="tl-head"
            :aria-expanded="isOpen(g.key)"
            :aria-controls="`review-rounds-${gi}`"
            @click="toggle(g.key)"
          >
            <span v-if="g.domainLabel" class="tl-domain">{{ g.domainLabel }}</span>
            <span class="tl-title">{{ g.label }} · 审核 {{ g.rounds.length }} 轮</span>
            <StatusTag :status="g.status.kind" :label="g.status.label" />
            <span class="tl-time">{{ fmtTime(g.latestAt) }}</span>
            <span class="tl-toggle">
              {{ isOpen(g.key) ? '收起历史' : `展开历史（${g.rounds.length}）` }}
            </span>
          </button>

          <ol v-show="isOpen(g.key)" :id="`review-rounds-${gi}`" class="round-list">
            <li
              v-for="(r, ri) in g.rounds"
              :key="r.confirmation_id"
              class="round-item"
              :class="{ 'is-latest': ri === g.rounds.length - 1 }"
            >
              <div class="round-head">
                <span class="round-no">{{ r.round != null ? `第 ${r.round} 轮` : '审核' }}</span>
                <StatusTag
                  :status="metaOf(r.status).kind"
                  :label="metaOf(r.status).label"
                />
                <span class="round-time">{{ fmtTime(r.created_at) }}</span>
                <span v-if="r.resolved_at" class="round-time">裁决于 {{ fmtTime(r.resolved_at) }}</span>
              </div>
              <p v-if="r.question && !paramRowsOf(r).length" class="round-question">{{ r.question }}</p>
              <dl v-if="paramRowsOf(r).length" class="round-params">
                <template v-for="row in paramRowsOf(r)" :key="row.k">
                  <dt>{{ row.k }}</dt>
                  <dd>{{ row.v }}</dd>
                </template>
              </dl>
              <p v-if="r.user_response" class="round-response">用户回复：{{ r.user_response }}</p>
              <p v-if="r.comment" class="round-comment">备注：{{ r.comment }}</p>
              <div v-if="r.status === 'pending'" class="round-actions">
                <button
                  type="button"
                  class="round-action is-primary"
                  :disabled="resolvingId === r.confirmation_id"
                  @click="emit('resolve', r, 'approve')"
                >通过</button>
                <button
                  type="button"
                  class="round-action"
                  :disabled="resolvingId === r.confirmation_id"
                  @click="emit('resolve', r, 'revise')"
                >要改</button>
                <button
                  type="button"
                  class="round-action is-danger"
                  :disabled="resolvingId === r.confirmation_id"
                  @click="emit('resolve', r, 'reject')"
                >驳回</button>
                <button
                  type="button"
                  class="round-action"
                  :disabled="resolvingId === r.confirmation_id"
                  @click="emit('resolve', r, 'defer')"
                >暂缓</button>
              </div>
            </li>
          </ol>
        </div>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.review-timeline {
  flex-shrink: 0;
  max-height: 42vh;
  overflow-y: auto;
  padding: var(--sp-3) var(--sp-4) var(--sp-4);
  border-top: 1px solid var(--border-subtle);
  background: var(--bg-sunken);
}

/* 右栏内嵌：容器已有分隔线与标题，这里只保留时间线本体 */
.review-timeline.is-embedded {
  max-height: none;
  padding: 0;
  border-top: none;
  background: transparent;
}

.tl-caption {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  margin-bottom: var(--sp-3);
}

.tl-caption-title {
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--text-primary);
}

.tl-caption-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}

/* 时间线：竖线由列表本身绘制，节点绝对定位在线上 */
.tl-list {
  position: relative;
  margin: 0;
  padding: 0 0 0 var(--sp-4);
  list-style: none;
}

.tl-list::before {
  content: '';
  position: absolute;
  left: 4px;
  top: var(--sp-2);
  bottom: var(--sp-3);
  width: 1px;
  background: var(--border-subtle);
}

.tl-item {
  position: relative;
  padding-bottom: var(--sp-3);
}

.tl-item:last-child {
  padding-bottom: 0;
}

.tl-node {
  position: absolute;
  left: calc(-1 * var(--sp-4) + 1px);
  top: 7px;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--text-tertiary);
  box-shadow: 0 0 0 3px var(--bg-sunken);
}

.tl-item.tone-success .tl-node {
  background: var(--state-success);
  box-shadow: 0 0 0 3px var(--bg-sunken), 0 0 0 4px var(--success-line);
}

.tl-item.tone-warning .tl-node {
  background: var(--state-warning);
  box-shadow: 0 0 0 3px var(--bg-sunken), 0 0 0 4px var(--warning-line);
}

.tl-item.tone-danger .tl-node {
  background: var(--state-danger);
  box-shadow: 0 0 0 3px var(--bg-sunken), 0 0 0 4px var(--danger-line);
}

.tl-item.tone-running .tl-node {
  background: var(--brand-primary);
  box-shadow: 0 0 0 3px var(--bg-sunken), 0 0 0 4px var(--brand-line);
}

.tl-item.tone-muted .tl-node {
  background: var(--text-tertiary);
  box-shadow: 0 0 0 3px var(--bg-sunken), 0 0 0 4px var(--muted-line);
}

.tl-body {
  min-width: 0;
}

.tl-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  width: 100%;
  padding: var(--sp-1) var(--sp-2);
  margin-left: calc(-1 * var(--sp-2));
  font-family: inherit;
  font-size: 12px;
  text-align: left;
  color: var(--text-primary);
  background: transparent;
  border: 1px solid transparent;
  border-radius: var(--radius);
  cursor: pointer;
  transition: background var(--transition-fast), border-color var(--transition-fast);
}

.tl-head:hover {
  background: var(--overlay-hover);
  border-color: var(--border-subtle);
}

.tl-head:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 1px;
}

.tl-domain {
  flex-shrink: 0;
  padding: 0 var(--sp-1);
  font-size: 11px;
  font-weight: 500;
  color: var(--text-secondary);
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
}

.tl-title {
  font-weight: 600;
  color: var(--text-primary);
}

.tl-time {
  font-size: 11px;
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
}

.tl-toggle {
  margin-left: auto;
  font-size: 11px;
  color: var(--brand-primary);
}

.round-list {
  margin: var(--sp-1) 0 0;
  padding: 0 0 0 var(--sp-2);
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  border-left: 1px solid var(--border-subtle);
}

.round-item {
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}

.round-item.is-latest {
  border-color: var(--border-strong);
}

.round-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}

.round-no {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.round-time {
  font-size: 11px;
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
}

.round-question {
  margin: var(--sp-1) 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
}

.round-params {
  display: grid;
  grid-template-columns: max-content 1fr;
  gap: 2px var(--sp-2);
  margin: var(--sp-2) 0 0;
  padding: var(--sp-2);
  font-size: 12px;
  line-height: 1.5;
  background: var(--surface-2, rgba(255, 255, 255, 0.03));
  border-radius: var(--radius-sm);
}

.round-params dt {
  color: var(--text-tertiary);
  white-space: nowrap;
}

.round-params dd {
  margin: 0;
  color: var(--text-primary);
  font-weight: 600;
}

.round-response {
  margin: var(--sp-1) 0 0;
  padding: var(--sp-1) var(--sp-2);
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-primary);
  background: var(--brand-soft);
  border-radius: var(--radius-sm);
}

.round-comment {
  margin: var(--sp-1) 0 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-tertiary);
}

.round-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-1);
  margin-top: var(--sp-2);
}

.round-action {
  padding: 2px var(--sp-2);
  font-family: inherit;
  font-size: 11px;
  color: var(--text-secondary);
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  cursor: pointer;
  transition: color var(--transition-fast), border-color var(--transition-fast);
}

.round-action:hover:not(:disabled) {
  color: var(--text-primary);
  border-color: var(--border-strong);
}

.round-action:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.round-action.is-primary {
  color: var(--brand-primary);
  border-color: var(--brand-line);
}

.round-action.is-danger {
  color: var(--state-danger);
  border-color: var(--danger-line);
}
</style>
