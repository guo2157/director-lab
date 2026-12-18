<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { NButton, useMessage } from 'naive-ui'
import {
  cancelSeriesJob,
  getSeriesJob,
  retrySeriesJobFailed,
} from '@/api/seriesV3'
import type { BatchJobPayload, BatchJobItem } from '@/types/seriesV3'
import StatusTag from '@/components/ui/StatusTag.vue'

/** 批量任务进度面板：直接内联展示进度、失败清单、只重跑失败与取消。 */
const props = defineProps<{
  seriesId: string
  jobId: string | null
}>()
const emit = defineEmits<{
  done: [BatchJobPayload]
  retried: [BatchJobPayload]
  update: [BatchJobPayload]
  close: []
}>()

const message = useMessage()
const job = ref<BatchJobPayload | null>(null)
const loading = ref(false)
const error = ref('')
let timer: number | null = null

const isActive = computed<boolean>(() => Boolean(job.value && ['queued', 'running'].includes(job.value.status)))
const failedCount = computed(() => job.value?.progress.failed ?? 0)

function stopTimer() {
  if (timer !== null) {
    window.clearTimeout(timer)
    timer = null
  }
}

function statusKind(status: string): 'pending' | 'running' | 'succeeded' | 'failed' | 'locked' | 'stale' {
  if (status === 'failed') return 'failed'
  if (status === 'running') return 'running'
  if (status === 'succeeded') return 'succeeded'
  if (status === 'cancelled') return 'stale'
  if (status === 'skipped') return 'locked'
  return 'pending'
}
const STATUS_LABEL: Record<string, string> = {
  pending: '排队',
  running: '进行中',
  succeeded: '成功',
  failed: '失败',
  cancelled: '已取消',
  skipped: '已跳过',
}
const REASON_LABEL: Record<string, string> = {
  already_extracted: '已提取，跳过',
  already_generated: '已生成，跳过',
  already_confirmed: '已确认，跳过',
  episode_not_found: '剧集不存在',
  chapter_empty: '章节为空',
  final_exists: '已有成片，跳过',
  project_not_created: '尚未创建单集工作空间',
  project_archived: '项目已归档',
  in_flight: '已有合成/导出任务进行中',
  no_shots: '尚未生成分镜',
  shots_not_ready: '镜头尚未全部生成完成',
  review_required: '存在待审核的超容差镜头',
  output_missing: '存在缺失视频产物的镜头',
}
const STAGE_LABEL: Record<string, string> = {
  composing: '合成中',
  exporting: '导出中',
}
function itemReasonText(reason?: string | null) {
  if (!reason) return ''
  return REASON_LABEL[reason] ?? reason
}
function itemLabel(item: BatchJobItem) {
  if (item.title) return item.title
  if (item.episode_number) return `第 ${item.episode_number} 集`
  if (item.series_asset_id) return `实体 ${item.series_asset_id.slice(-6)}`
  return item.item_id ?? '子项'
}
function itemStatusText(item: BatchJobItem) {
  if (item.status === 'running' && item.stage && STAGE_LABEL[item.stage]) {
    return STAGE_LABEL[item.stage]
  }
  return STATUS_LABEL[item.status] ?? item.status
}

async function refresh() {
  if (!props.jobId) return
  loading.value = true
  error.value = ''
  try {
    const data = await getSeriesJob(props.seriesId, props.jobId)
    job.value = data
    emit('update', data)
    if (['queued', 'running'].includes(data.status)) {
      stopTimer()
      timer = window.setTimeout(() => void refresh(), 1500)
    } else {
      stopTimer()
      emit('done', data)
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : '任务状态读取失败'
  } finally {
    loading.value = false
  }
}

async function onRetryFailed() {
  if (!props.jobId) return
  try {
    const data = await retrySeriesJobFailed(props.seriesId, props.jobId)
    message.success(`已重新入队 ${data.retried} 个失败子项`)
    emit('retried', data)
    jobIdChange(data.id)
  } catch (e) {
    message.error(e instanceof Error ? e.message : '重试失败')
  }
}

function jobIdChange(newId: string) {
  // 由父组件更新 jobId 并触发 watch；此处先刷新当前面板
  job.value = null
  if (newId) {
    // 通过重新调用刷新指向新任务
    getSeriesJob(props.seriesId, newId)
      .then((data) => {
        job.value = data
        emit('update', data)
        if (['queued', 'running'].includes(data.status)) {
          stopTimer()
          timer = window.setTimeout(() => void refreshById(newId), 1500)
        }
      })
      .catch(() => undefined)
  }
}

async function refreshById(id: string) {
  try {
    const data = await getSeriesJob(props.seriesId, id)
    job.value = data
    emit('update', data)
    if (['queued', 'running'].includes(data.status)) {
      stopTimer()
      timer = window.setTimeout(() => void refreshById(id), 1500)
    } else {
      emit('done', data)
    }
  } catch {
    /* 忽略单次轮询失败 */
  }
}

async function onCancel() {
  if (!props.jobId) return
  try {
    const data = await cancelSeriesJob(props.seriesId, props.jobId)
    message.info('已请求取消，未开始的子项会跳过')
    job.value = data
    emit('update', data)
    if (['queued', 'running'].includes(data.status)) {
      stopTimer()
      timer = window.setTimeout(() => void refresh(), 1500)
    }
  } catch (e) {
    message.error(e instanceof Error ? e.message : '取消失败')
  }
}

watch(
  () => [props.jobId, props.seriesId],
  () => {
    stopTimer()
    job.value = null
    if (props.jobId) void refresh()
  },
  { immediate: true },
)
onUnmounted(stopTimer)
</script>

<template>
  <section v-if="jobId" class="batch-panel" aria-label="批量任务进度">
    <header class="batch-head">
      <div class="batch-title">
        <strong>批量任务</strong>
        <StatusTag
          v-if="job"
          :status="statusKind(job.status)"
          :label="STATUS_LABEL[job.status] ?? job.status"
          :pulse="isActive"
        />
        <span v-if="loading" class="batch-muted">刷新中…</span>
      </div>
      <div class="batch-actions">
        <n-button
          v-if="failedCount > 0"
          size="small"
          secondary
          type="warning"
          @click="onRetryFailed"
        >
          重试失败（{{ failedCount }}）
        </n-button>
        <n-button v-if="isActive" size="small" secondary type="error" @click="onCancel">
          取消
        </n-button>
        <n-button size="small" quaternary @click="emit('close')">收起</n-button>
      </div>
    </header>
    <p v-if="error" class="batch-error">{{ error }}</p>
    <template v-if="job">
      <div class="batch-progress" aria-label="子项进度">
        <span>共 {{ job.progress.total }}</span>
        <span>成功 {{ job.progress.succeeded }}</span>
        <span :class="{ 'is-danger': job.progress.failed > 0 }">失败 {{ job.progress.failed }}</span>
        <span>跳过 {{ job.progress.skipped }}</span>
        <span>取消 {{ job.progress.cancelled }}</span>
      </div>
      <p v-if="job.error_msg" class="batch-error">{{ job.error_msg }}</p>
      <ul class="batch-items">
        <li v-for="item in job.items" :key="item.item_id ?? item.episode_id ?? ''" class="batch-item">
          <span class="item-name">{{ itemLabel(item) }}</span>
          <StatusTag :status="statusKind(item.status)" :label="itemStatusText(item)" />
          <span v-if="item.reason" class="item-note">{{ itemReasonText(item.reason) }}</span>
          <span v-if="item.error" class="item-error">{{ item.error }}</span>
        </li>
      </ul>
    </template>
  </section>
</template>

<style scoped>
.batch-panel {
  margin-top: var(--sp-3);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
  box-shadow: var(--card-sheen);
}
.batch-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.batch-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.batch-muted {
  font-size: 12px;
  color: var(--text-tertiary);
}
.batch-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.batch-progress {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-4);
  margin-top: var(--sp-2);
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}
.batch-progress .is-danger {
  color: var(--danger-text);
}
.batch-error {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  color: var(--danger-text);
}
.batch-items {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  max-height: 240px;
  overflow-y: auto;
}
.batch-item {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  font-size: 12px;
}
.item-name {
  min-width: 100px;
  color: var(--text-primary);
}
.item-note {
  color: var(--text-tertiary);
}
.item-error {
  color: var(--danger-text);
}
@media (max-width: 480px) {
  .batch-panel {
    padding: var(--sp-3);
  }
  .batch-item {
    align-items: flex-start;
  }
}
</style>
