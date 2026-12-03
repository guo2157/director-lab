<script setup lang="ts">
/**
 * 人工审核面板（Phase D D8）：开关开启时才渲染。
 *
 * 只做「能审核、能看到为什么被拦」：列出当前待审版本（未审核 / 驳回 / 需修改），
 * 支持逐条通过与驳回（驳回必填意见），提交时带 expected_version 防止审错版本。
 * 开关关闭（policy_off 或项目未开启对应项）时整块不渲染，页面与改动前一致。
 */
import { computed, ref } from 'vue'
import { NButton, NInput, NTag, useMessage } from 'naive-ui'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { listReviewQueue, reviewAsset, reviewAssetsBatch, reviewBatchFailuresOf } from '@/api/reviews'
import type { ReviewAction, ReviewQueueItem } from '@/api/reviews'

const props = defineProps<{
  projectId: string
  stage: 'assets' | 'keyframes'
  /** 项目审核开关；关闭时不查询、不渲染 */
  enabled: boolean
}>()

const emit = defineEmits<{ reviewed: [] }>()

const message = useMessage()
const queryClient = useQueryClient()
const busyId = ref<string>('')
const rejectingId = ref<string>('')
const rejectComment = ref('')
const batchBusy = ref(false)
/** 批量通过失败的具体资产与原因：列表内高亮，避免用户逐条盲试 */
const batchFailures = ref<Map<string, string>>(new Map())
function failureReason(assetId: string): string {
  return batchFailures.value.get(assetId) || ''
}

const queueQuery = useQuery({
  queryKey: computed(() => ['review-queue', props.projectId, props.stage, props.enabled]),
  queryFn: () => listReviewQueue(props.projectId, props.stage),
  enabled: computed(() => props.enabled),
})

const items = computed<ReviewQueueItem[]>(() =>
  props.enabled ? queueQuery.data.value?.items ?? [] : [],
)
const policyOff = computed(() => !!queueQuery.data.value?.policy_off)

const STATUS_LABEL: Record<string, string> = {
  approved: '已通过',
  rejected: '已驳回',
  revision_required: '需修改',
}

function labelOf(item: ReviewQueueItem): string {
  return item.label || item.name || item.asset_id
}

async function refresh() {
  await queryClient.invalidateQueries({ queryKey: ['review-queue', props.projectId, props.stage] })
  // 通知父页面刷新资产/镜头卡片上的审核标记
  emit('reviewed')
}

async function submit(item: ReviewQueueItem, action: ReviewAction, comment?: string) {
  busyId.value = item.asset_id
  try {
    await reviewAsset(props.projectId, item.asset_id, {
      action,
      comment,
      expected_version: item.version,
    })
    message.success(action === 'approve' ? `已通过：${labelOf(item)}` : `已驳回：${labelOf(item)}`)
    rejectingId.value = ''
    rejectComment.value = ''
    await refresh()
  } catch (err) {
    message.error((err as Error).message || '审核提交失败')
  } finally {
    busyId.value = ''
  }
}

async function approveAll() {
  const targets = items.value.filter((i) => i.review_status !== 'rejected')
  if (!targets.length) return
  batchBusy.value = true
  try {
    await reviewAssetsBatch(
      props.projectId,
      targets.map((i) => ({ asset_id: i.asset_id, action: 'approve' as ReviewAction, expected_version: i.version })),
    )
    batchFailures.value = new Map()
    message.success(`已批量通过 ${targets.length} 项`)
    await refresh()
  } catch (err) {
    const failures = reviewBatchFailuresOf(err)
    batchFailures.value = new Map(failures.map((f) => [f.asset_id, f.reason || f.code || '校验失败']))
    if (failures.length) {
      message.error(`批量审核失败（整批已回滚）：${failures.length} 项未通过预校验，已在下方标红`)
    } else {
      message.error((err as Error).message || '批量审核失败（整批已回滚）')
    }
  } finally {
    batchBusy.value = false
  }
}
</script>

<template>
  <section v-if="enabled && !policyOff && items.length" class="review-panel">
    <header class="review-head">
      <h3>待审核 {{ items.length }}</h3>
      <n-button size="small" :loading="batchBusy" @click="approveAll">批量通过</n-button>
    </header>
    <ul class="review-list">
      <li
        v-for="item in items"
        :key="item.asset_id"
        class="review-item"
        :class="{ 'is-review-failed': batchFailures.has(item.asset_id) }"
      >
        <div class="review-main">
          <span class="review-name">{{ labelOf(item) }}</span>
          <span class="review-meta">v{{ item.version }}</span>
          <n-tag v-if="item.review_status" size="small" :type="item.review_status === 'approved' ? 'success' : 'warning'">
            {{ STATUS_LABEL[item.review_status] || item.review_status }}
          </n-tag>
          <span v-if="item.review_comment" class="review-comment" :title="item.review_comment">
            {{ item.review_comment }}
          </span>
          <span v-if="failureReason(item.asset_id)" class="review-failure">
            未通过：{{ failureReason(item.asset_id) }}
          </span>
        </div>
        <div class="review-actions">
          <n-button
            size="small"
            type="primary"
            secondary
            :loading="busyId === item.asset_id"
            @click="submit(item, 'approve')"
          >
            通过
          </n-button>
          <n-button size="small" secondary @click="rejectingId = rejectingId === item.asset_id ? '' : item.asset_id">
            驳回
          </n-button>
        </div>
        <div v-if="rejectingId === item.asset_id" class="review-reject">
          <n-input
            v-model:value="rejectComment"
            size="small"
            type="textarea"
            :autosize="{ minRows: 1, maxRows: 3 }"
            placeholder="请填写驳回意见（会作为重新生成的说明）"
          />
          <n-button
            size="small"
            type="error"
            :disabled="!rejectComment.trim()"
            :loading="busyId === item.asset_id"
            @click="submit(item, 'reject', rejectComment.trim())"
          >
            确认驳回
          </n-button>
        </div>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.review-panel {
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
  padding: var(--sp-3);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.review-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.review-head h3 {
  font-size: 13px;
  margin: 0;
}
.review-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.review-item {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: var(--sp-2);
  align-items: center;
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
}
.review-item.is-review-failed {
  border-color: var(--danger-line);
  background: var(--overlay-selected);
}
.review-main {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
  flex-wrap: wrap;
}
.review-failure {
  font-size: 12px;
  color: var(--danger-text);
}
.review-name {
  font-weight: 500;
}
.review-meta {
  color: var(--text-tertiary);
  font-size: 12px;
}
.review-comment {
  color: var(--text-secondary);
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.review-actions {
  display: flex;
  gap: var(--sp-2);
}
.review-reject {
  grid-column: 1 / -1;
  display: flex;
  gap: var(--sp-2);
  align-items: flex-start;
}
</style>