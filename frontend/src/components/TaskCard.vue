<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { NIcon, NTag } from 'naive-ui'
import { CheckmarkCircle, CloseCircle, DownloadOutline, FilmOutline, TimeOutline } from '@vicons/ionicons5'
import type { TaskCardData, TaskMediaAsset } from '@/api/tasks'

const props = defineProps<{
  /** 初始卡片（assistant payload.task_card） */
  card: TaskCardData
  /** SSE 事件合并后的最新快照（无则回退初始卡片） */
  snapshot?: (Partial<TaskCardData> & { lastEvent?: unknown }) | null
}>()

/** 合并视图：初始卡片 + SSE 快照（快照优先，单卡片动态更新不刷屏） */
const view = computed<TaskCardData>(() => ({
  ...props.card,
  ...(props.snapshot ?? {}),
}))

const STATUS_TEXT: Record<string, string> = {
  pending: '排队中',
  running: '进行中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
}
const STATUS_TYPE: Record<string, 'default' | 'info' | 'success' | 'error' | 'warning'> = {
  pending: 'default',
  running: 'info',
  completed: 'success',
  failed: 'error',
  cancelled: 'warning',
}
const TASK_TYPE_TEXT: Record<string, string> = {
  parse: '剧本解析',
  generate: '生成',
  compose: '视频合成',
  export: '导出',
  // MC3：音乐 / MV 任务走独立表，不产生 Job，卡片需要自己的类型文案
  music: '音乐生成',
  mv: 'MV 生成',
}

/** MV 形象资产类型文案（「生成形象资产」阶段缩略图） */
const ASSET_TYPE_TEXT: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}

/** MV 形象资产缩略图列表（后端 task_payload.media_assets） */
const mediaAssets = computed<TaskMediaAsset[]>(() => view.value.media_assets ?? [])

const statusText = computed(() => STATUS_TEXT[view.value.status] ?? view.value.status)
const statusType = computed(() => STATUS_TYPE[view.value.status] ?? 'default')
const taskTypeText = computed(
  () => TASK_TYPE_TEXT[view.value.task_type] ?? view.value.task_type,
)
const progressPercent = computed(() =>
  Math.max(0, Math.min(100, Math.round(view.value.progress ?? 0))),
)
const isTerminal = computed(() => ['completed', 'failed', 'cancelled'].includes(view.value.status))
/**
 * 解析类任务没有可用的百分比进度（后端进度恒为 0，只有「正在拆解第 N 集」文案），
 * 因此展示动态耗时而不是进度条：耗时由 started_at 推导，前端只负责每秒刷新显示。
 *
 * 注意：对话里「分析剧本」走 pipeline_action 统一任务时，task_type 不是 parse，
 * 需要结合阶段信息识别（阶段名/键为剧本解析）。
 */
const isParse = computed(() => {
  if (view.value.task_type === 'parse' || view.value.task_type === 'analyze_script') return true
  return (view.value.stages ?? []).some(
    (s) =>
      s.stage_key === 'parse' ||
      s.stage_key === 'analyze_script' ||
      /剧本解析|解析剧本/.test(s.stage_name ?? ''),
  )
})

/** 媒体任务（音乐 / MV）：进度靠 started_at + eta_seconds 估算，不依赖心跳（P16） */
const isMedia = computed(
  () =>
    view.value.media != null || view.value.task_type === 'music' || view.value.task_type === 'mv',
)

/** 动态耗时：解析任务运行中每秒刷新，终态冻结为总耗时 */
const nowMs = ref(Date.now())
const mountMs = Date.now()
let timer: ReturnType<typeof setInterval> | undefined

function parseTime(value?: string | null): number | null {
  if (!value) return null
  // 后端 datetime.isoformat() 可能带 6 位微秒（如 2026-12-05T10:00:00.123456），
  // 部分浏览器只接受 3 位毫秒，先截断再解析。
  const normalized = value.replace(/(\.\d{3})\d+/, '$1')
  const ts = Date.parse(normalized)
  return Number.isNaN(ts) ? null : ts
}

function syncTimer(): void {
  const needTick = (isParse.value || isMedia.value) && !isTerminal.value
  if (needTick && timer === undefined) {
    timer = setInterval(() => {
      nowMs.value = Date.now()
    }, 1000)
  } else if (!needTick && timer !== undefined) {
    clearInterval(timer)
    timer = undefined
  }
}

onMounted(() => {
  nowMs.value = Date.now()
  syncTimer()
})
onUnmounted(() => {
  if (timer !== undefined) clearInterval(timer)
})
watch([isParse, isMedia, isTerminal], syncTimer)

/**
 * 解析流式字符数：后端 job.progress 事件带 chars（已接收字符数），
 * 经 SSE 合并进快照。用于运行中展示「已生成 N 字符」，让长解析有推进感。
 */
const streamChars = computed(() => {
  const v = (props.snapshot as Record<string, unknown> | null | undefined)?.chars
  const n = typeof v === 'number' ? v : 0
  return n > 0 ? Math.floor(n) : 0
})

function formatChars(n: number): string {
  if (n >= 10000) return `${(n / 10000).toFixed(1)} 万`
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`
  return String(n)
}

const elapsedSeconds = computed(() => {
  const start = parseTime(view.value.started_at)
  if (start !== null) {
    const end = isTerminal.value
      ? (parseTime(view.value.updated_at) ?? start + (view.value.elapsed_seconds ?? 0) * 1000)
      : nowMs.value
    return Math.max(0, Math.floor((end - start) / 1000))
  }
  // 无 started_at 时用后端耗时兜底，运行中再叠加本地流逝时间
  const base = Math.max(0, Math.floor(view.value.elapsed_seconds ?? 0))
  if (isTerminal.value) return base
  return base + Math.floor((nowMs.value - mountMs) / 1000)
})

function formatDuration(totalSeconds: number): string {
  const seconds = Math.max(0, Math.floor(totalSeconds))
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  return minutes > 0 ? `${minutes} 分 ${String(rest).padStart(2, '0')} 秒` : `${rest} 秒`
}
const mediaProgress = computed(() => {
  const base = progressPercent.value
  const eta = view.value.media?.eta_seconds
  const start = parseTime(view.value.started_at)
  if (isTerminal.value || eta == null || eta <= 0 || start === null) return base
  const elapsed = Math.max(0, (nowMs.value - start) / 1000)
  const estimated = Math.round((elapsed / (elapsed + eta)) * 100)
  // 进度只进不退：后端聚合进度更高时以后端为准
  return Math.max(base, Math.min(95, estimated))
})
const displayProgress = computed(() =>
  isMedia.value ? mediaProgress.value : progressPercent.value,
)

/** 结果卡片常用字段（composition_id/export_id/download_url 等） */
const resultEntries = computed(() => {
  const r = view.value.result
  if (!r || typeof r !== 'object') return []
  return Object.entries(r).filter(
    ([, v]) => v != null && (typeof v !== 'object' || Array.isArray(v)),
  )
})
const downloadUrl = computed(() => {
  const r = view.value.result as Record<string, unknown> | null
  const u = r?.download_url
  return typeof u === 'string' ? u : null
})
</script>

<template>
  <div class="task-card" :data-status="view.status">
    <div class="task-card-header">
      <span class="task-card-icon"><n-icon :component="FilmOutline" :size="16" /></span>
      <span class="task-card-title" :title="view.title">{{ view.title }}</span>
      <NTag size="small" :type="statusType" :bordered="false">{{ statusText }}</NTag>
    </div>
    <div class="task-card-meta">
      <span>{{ taskTypeText }}</span>
      <!-- 解析类任务没有真实百分比：展示动态耗时 -->
      <span v-if="isParse" class="task-card-elapsed">
        {{ isTerminal ? '总耗时' : '耗时' }} {{ formatDuration(elapsedSeconds) }}
      </span>
      <span v-if="isParse && !isTerminal && streamChars > 0" class="task-card-stream">
        已生成 {{ formatChars(streamChars) }} 字符
      </span>
      <span v-else-if="!isTerminal">进度 {{ displayProgress }}%</span>
      <span v-if="view.error_code" class="task-card-error-code">{{ view.error_code }}</span>
    </div>
    <!-- 进度条：仅进度可用的非终态任务展示；解析任务用耗时替代 -->
    <div v-if="!isTerminal && !isParse" class="task-card-progress">
      <div class="task-card-progress-bar" :style="{ width: `${displayProgress}%` }" />
    </div>
    <!-- 媒体任务：排队位次与预计剩余时间（后端已把短剧队列算进去，P15） -->
    <div v-if="!isTerminal && isMedia" class="task-card-media">
      <span v-if="view.media?.queue_position">排队第 {{ view.media.queue_position }} 位</span>
      <span v-if="view.media?.eta_seconds != null">
        预计还需 {{ formatDuration(view.media.eta_seconds) }}
      </span>
    </div>
    <!-- MV 形象资产缩略图：生成资产阶段逐张点亮，完成后保留结果 -->
    <div v-if="mediaAssets.length" class="task-card-assets">
      <div
        v-for="a in mediaAssets"
        :key="a.asset_id"
        class="task-asset"
        :data-status="a.status"
        :title="`${ASSET_TYPE_TEXT[a.asset_type] ?? a.asset_type} · ${a.name}`"
      >
        <div class="task-asset-thumb">
          <img
            v-if="a.image_url && a.status === 'succeeded'"
            :src="a.image_url"
            :alt="a.name"
            loading="lazy"
          />
          <span v-else-if="a.status === 'failed'" class="task-asset-state">失败</span>
          <span v-else-if="a.status === 'generating'" class="task-asset-state task-asset-busy" />
          <span v-else class="task-asset-state">排队</span>
        </div>
        <span class="task-asset-name">{{ a.name }}</span>
      </div>
    </div>
    <!-- 当前步骤：后端过程事件上报的真实阶段文案（如「正在拆解第 1–6 集」） -->
    <div v-if="!isTerminal && view.current_message" class="task-card-step">
      {{ view.current_message }}
    </div>
    <!-- 阶段列表 -->
    <div v-if="view.stages?.length" class="task-card-stages">
      <div
        v-for="s in view.stages"
        :key="s.stage_id"
        class="task-stage"
        :data-status="s.status"
      >
        <span class="task-stage-dot" />
        <span class="task-stage-name">{{ s.stage_name }}</span>
        <span class="task-stage-status">
          <!-- 解析任务的百分比恒为 0，没有信息量：运行中只保留状态点 -->
          <template v-if="s.status === 'running' && !isParse">{{ Math.round(s.progress ?? 0) }}%</template>
          <n-icon
            v-else
            :component="s.status === 'succeeded' ? CheckmarkCircle : s.status === 'failed' ? CloseCircle : TimeOutline"
            :size="14"
          />
        </span>
      </div>
    </div>
    <!-- 错误信息 -->
    <div v-if="view.error_msg" class="task-card-error">{{ view.error_msg }}</div>
    <!-- 结果摘要 -->
    <div v-if="isTerminal && view.status === 'completed' && resultEntries.length" class="task-card-result">
      <div v-for="[k, v] in resultEntries.slice(0, 6)" :key="k" class="task-card-result-item">
        <span class="task-card-result-key">{{ k }}</span>
        <span class="task-card-result-value">{{ Array.isArray(v) ? v.length : String(v).slice(0, 80) }}</span>
      </div>
    </div>
    <a
      v-if="downloadUrl"
      class="task-card-download"
      :href="downloadUrl"
      target="_blank"
      rel="noopener"
    ><n-icon :component="DownloadOutline" :size="14" /> 下载结果</a>
  </div>
</template>

<style scoped>
.task-card {
  margin-top: 8px;
  padding: 10px 12px;
  border: 1px solid var(--n-border-color);
  border-radius: 8px;
  background: var(--n-color);
  font-size: 13px;
}
.task-card-header {
  display: flex;
  align-items: center;
  gap: 8px;
}
.task-card-title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
}
.task-card-meta {
  display: flex;
  gap: 12px;
  margin-top: 4px;
  color: var(--text-tertiary);
  font-size: 12px;
}
.task-card-error-code {
  color: var(--state-danger);
}
.task-card-elapsed {
  color: var(--brand-primary);
  font-variant-numeric: tabular-nums;
}
.task-card-stream {
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
}
.task-card-progress {
  margin-top: 8px;
  height: 4px;
  border-radius: 2px;
  background: var(--border-subtle);
  overflow: hidden;
}
.task-card-progress-bar {
  height: 100%;
  border-radius: 2px;
  background: var(--brand-primary);
  transition: width 0.3s ease;
}
.task-card-media {
  display: flex;
  gap: 12px;
  margin-top: 6px;
  color: var(--text-tertiary);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.task-card-assets {
  display: flex;
  gap: 8px;
  margin-top: 10px;
  overflow-x: auto;
  padding-bottom: 2px;
}
.task-asset {
  display: flex;
  flex-direction: column;
  gap: 4px;
  width: 64px;
  flex: 0 0 auto;
  min-width: 0;
}
.task-asset-thumb {
  position: relative;
  width: 64px;
  height: 64px;
  border-radius: 6px;
  overflow: hidden;
  background: var(--bg-sunken, #f4f4f5);
  display: flex;
  align-items: center;
  justify-content: center;
}
.task-asset-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.task-asset-state {
  font-size: 11px;
  color: var(--text-tertiary);
}
.task-asset-busy {
  width: 16px;
  height: 16px;
  border: 2px solid var(--brand-primary);
  border-top-color: transparent;
  border-radius: 50%;
  animation: task-asset-spin 0.8s linear infinite;
}
.task-asset[data-status='failed'] .task-asset-thumb {
  border: 1px solid var(--state-danger);
}
.task-asset[data-status='failed'] .task-asset-state {
  color: var(--state-danger);
}
.task-asset-name {
  font-size: 11px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  text-align: center;
}
@keyframes task-asset-spin {
  to {
    transform: rotate(360deg);
  }
}
.task-card-step {
  margin-top: 6px;
  font-size: 12px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.task-card-stages {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.task-stage {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}
.task-stage[data-status='succeeded'] {
  color: var(--state-success);
}
.task-stage[data-status='failed'] {
  color: var(--state-danger);
}
.task-stage[data-status='running'] {
  color: var(--brand-primary);
}
.task-stage-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
.task-stage-name {
  flex: 1;
}
.task-stage-status {
  font-variant-numeric: tabular-nums;
}
.task-card-error {
  margin-top: 8px;
  padding: 6px 8px;
  border-radius: 4px;
  background: var(--danger-soft);
  color: var(--state-danger);
  font-size: 12px;
  word-break: break-all;
}
.task-card-result {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.task-card-result-item {
  display: flex;
  gap: 8px;
  font-size: 12px;
}
.task-card-result-key {
  color: var(--text-tertiary);
  min-width: 96px;
}
.task-card-result-value {
  color: var(--text-primary);
  word-break: break-all;
}
.task-card-download {
  display: inline-block;
  margin-top: 8px;
  color: var(--brand-primary);
  font-size: 12px;
  text-decoration: none;
}
.task-card-download:hover {
  text-decoration: underline;
}
</style>
