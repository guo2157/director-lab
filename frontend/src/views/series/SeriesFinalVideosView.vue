<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NIcon, NModal, NSpin, useMessage } from 'naive-ui'
import {
  DownloadOutline,
  PlaySkipBackOutline,
  PlaySkipForwardOutline,
} from '@vicons/ionicons5'
import SeriesShell from '@/components/series/SeriesShell.vue'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { downloadExportUrl } from '@/api/compose'
import {
  batchComposeSeriesFinalVideos,
  getSeriesFinalVideos,
  getSeriesFinalVideosBatchPlan,
  seriesFinalVideosDownloadAllUrl,
} from '@/api/seriesV3'
import type {
  BatchJobItem,
  BatchJobPayload,
  FinalVideoItem,
  FinalVideosBatchPlan,
  FinalVideosResponse,
} from '@/types/seriesV3'

/**
 * 最终成片：整部剧各集最终视频联播、单集/整部下载与批量合成导出。
 * 数据只取每集最新一条已完成导出；未出片的集在监看区占位并给出下一步入口。
 */
const props = defineProps<{ seriesId: string }>()
const router = useRouter()
const message = useMessage()
const queryClient = useQueryClient()

const query = useQuery<FinalVideosResponse>({
  queryKey: ['series-final-videos', computed(() => props.seriesId)],
  queryFn: () => getSeriesFinalVideos(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
  staleTime: 30_000,
})

const data = computed(() => query.data.value)
const items = computed<FinalVideoItem[]>(() => data.value?.items ?? [])
const readyCount = computed(() => data.value?.ready_count ?? 0)
const loading = computed(() => query.isFetching.value && !data.value)
const loadError = computed(() => {
  if (!query.isError.value || data.value) return ''
  const err = query.error.value
  return err instanceof Error && err.message ? err.message : '请确认后端服务可用后重试。'
})

const selectedId = ref<string | null>(null)
const selectedItem = computed<FinalVideoItem | null>(
  () => items.value.find((i) => i.episode_id === selectedId.value) ?? null,
)

watch(
  items,
  (list) => {
    if (selectedId.value && list.some((i) => i.episode_id === selectedId.value)) return
    const firstReady = list.find((i) => i.status === 'ready')
    // 没有成片时也落在一集上，让监看区直接给出下一步，而不是一块空白
    selectedId.value = firstReady?.episode_id ?? list[0]?.episode_id ?? null
  },
  { immediate: true },
)

/* ---------------- 画幅比 ---------------- */
const aspectRatio = computed(() => data.value?.aspect_ratio ?? '16:9')
const ratioValue = computed(() => {
  const map: Record<string, string> = {
    '16:9': '16 / 9', '9:16': '9 / 16', '1:1': '1 / 1', '4:3': '4 / 3', '3:4': '3 / 4',
  }
  return map[aspectRatio.value] ?? '16 / 9'
})
const ratioNumber = computed(() => {
  const map: Record<string, number> = {
    '16:9': 16 / 9, '9:16': 9 / 16, '1:1': 1, '4:3': 4 / 3, '3:4': 3 / 4,
  }
  return map[aspectRatio.value] ?? 16 / 9
})

/* ---------------- 展示辅助 ---------------- */
function pad2(n: number): string {
  return String(n).padStart(2, '0')
}
function episodeTitle(ep: FinalVideoItem): string {
  return ep.title || `第 ${ep.episode_number} 集`
}
function episodeLabel(ep: FinalVideoItem): string {
  return `第 ${ep.episode_number} 集`
}
function formatDuration(sec?: number | null): string {
  if (!sec || sec <= 0) return '—'
  const m = Math.floor(sec / 60)
  const s = Math.round(sec % 60)
  return `${m}:${String(s).padStart(2, '0')}`
}
function formatSize(bytes?: number | null): string {
  if (!bytes || bytes <= 0) return '—'
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`
  return `${Math.max(1, Math.round(bytes / 1024))} KB`
}
function formatTime(value?: string | null): string {
  if (!value) return '—'
  return new Date(value).toLocaleString('zh-CN', { hour12: false })
}

/* ---------------- 批量任务状态 ---------------- */
const jobId = ref<string | null>(null)
const batchJob = ref<BatchJobPayload | null>(null)
const batchBusy = computed(
  () =>
    Boolean(jobId.value) &&
    (!batchJob.value || ['queued', 'running'].includes(batchJob.value.status)),
)
const liveItems = computed<Record<string, BatchJobItem>>(() => {
  const map: Record<string, BatchJobItem> = {}
  for (const item of batchJob.value?.items ?? []) {
    if (item.episode_id) map[item.episode_id] = item
  }
  return map
})

const STAGE_LABEL: Record<string, string> = {
  composing: '合成中',
  exporting: '导出中',
}
const REASON_LABEL: Record<string, string> = {
  final_exists: '已有成片，跳过',
  project_not_created: '尚未创建单集工作空间',
  project_archived: '项目已归档',
  in_flight: '已有合成/导出任务进行中',
  no_shots: '尚未生成分镜',
  shots_not_ready: '镜头尚未全部生成完成',
  review_required: '存在待审核的超容差镜头',
  output_missing: '存在缺失视频产物的镜头',
  episode_not_found: '剧集不存在',
}
function reasonText(reason?: string | null): string {
  if (!reason) return ''
  return REASON_LABEL[reason] ?? reason
}

function liveNote(ep: FinalVideoItem): string {
  const live = liveItems.value[ep.episode_id]
  if (!live) return ''
  if (live.status === 'pending') return '排队中'
  if (live.status === 'running') return STAGE_LABEL[live.stage ?? ''] ?? '处理中'
  if (live.status === 'failed') return live.error ? `失败：${live.error}` : '失败'
  if (live.status === 'skipped') return reasonText(live.reason) || '已跳过'
  if (live.status === 'cancelled') return '已取消'
  return ''
}

function statusOf(ep: FinalVideoItem): {
  status: 'pending' | 'running' | 'succeeded' | 'failed' | 'locked'
  label: string
  pulse: boolean
} {
  const live = liveItems.value[ep.episode_id]
  if (live) {
    if (live.status === 'pending') return { status: 'pending', label: '排队中', pulse: false }
    if (live.status === 'running') {
      return {
        status: 'running',
        label: STAGE_LABEL[live.stage ?? ''] ?? '处理中',
        pulse: true,
      }
    }
    if (live.status === 'failed') return { status: 'failed', label: '合成导出失败', pulse: false }
    if (live.status === 'skipped') return { status: 'locked', label: '已跳过', pulse: false }
  }
  if (ep.status === 'ready') {
    if (ep.badge === 'composing') return { status: 'running', label: '合成中', pulse: true }
    if (ep.badge === 'exporting') return { status: 'running', label: '导出中', pulse: true }
    if (ep.badge === 'failed') return { status: 'failed', label: '上次导出失败', pulse: false }
    return { status: 'succeeded', label: '已出片', pulse: false }
  }
  if (ep.status === 'composing') return { status: 'running', label: '合成中', pulse: true }
  if (ep.status === 'exporting') return { status: 'running', label: '导出中', pulse: true }
  if (ep.status === 'failed') return { status: 'failed', label: '生成失败', pulse: false }
  return { status: 'locked', label: '未生成', pulse: false }
}
const selectedStatus = computed(() => (selectedItem.value ? statusOf(selectedItem.value) : null))

/* ---------------- 轮询 ---------------- */
const polling = computed(() => {
  if (batchJob.value && ['queued', 'running'].includes(batchJob.value.status)) return true
  return items.value.some(
    (i) =>
      ['composing', 'exporting'].includes(i.status) ||
      ['composing', 'exporting'].includes(i.badge ?? ''),
  )
})
watch(
  polling,
  (on, _prev, onCleanup) => {
    if (!on) return
    const timer = window.setInterval(() => void query.refetch(), 3000)
    onCleanup(() => window.clearInterval(timer))
  },
  { immediate: true },
)

/* ---------------- 播放与选集 ---------------- */
const videoRef = ref<HTMLVideoElement | null>(null)
const listRef = ref<HTMLElement | null>(null)
const autoplayNext = ref(true)
const shouldPlay = ref(false)

function selectEpisode(ep: FinalVideoItem, autoplay = false) {
  if (ep.episode_id === selectedId.value) {
    if (autoplay && ep.status === 'ready') void videoRef.value?.play().catch(() => undefined)
    return
  }
  shouldPlay.value = autoplay && ep.status === 'ready'
  selectedId.value = ep.episode_id
}

watch(selectedId, async () => {
  await nextTick()
  listRef.value
    ?.querySelector('[aria-current="true"]')
    ?.scrollIntoView?.({ block: 'nearest' })
  if (!shouldPlay.value) return
  shouldPlay.value = false
  void videoRef.value?.play().catch(() => undefined)
})

function neighborReady(dir: -1 | 1): FinalVideoItem | null {
  const list = items.value
  const idx = list.findIndex((i) => i.episode_id === selectedId.value)
  if (idx < 0) return null
  for (let i = idx + dir; i >= 0 && i < list.length; i += dir) {
    if (list[i].status === 'ready') return list[i]
  }
  return null
}
const prevReady = computed(() => neighborReady(-1))
const nextReady = computed(() => neighborReady(1))

function onEnded() {
  if (!autoplayNext.value) return
  const next = nextReady.value
  if (next) selectEpisode(next, true)
}
function goPrev() {
  if (prevReady.value) selectEpisode(prevReady.value, autoplayNext.value)
}
function goNext() {
  if (nextReady.value) selectEpisode(nextReady.value, autoplayNext.value)
}
function goSingleEpisode(ep: FinalVideoItem) {
  if (ep.project_id) {
    void router.push(`/project/${ep.project_id}/compose`)
    return
  }
  goEpisodes()
}
function goEpisodes() {
  void router.push({ name: 'series-episodes', params: { id: props.seriesId } })
}
function goImport() {
  void router.push({ name: 'series-import', params: { id: props.seriesId } })
}

/* ---------------- 下载 ---------------- */
function onDownloadOne(ep: FinalVideoItem) {
  if (!ep.export) return
  window.location.href = downloadExportUrl(ep.export.export_id)
}
function onDownloadAll() {
  if (!readyCount.value) return
  window.location.href = seriesFinalVideosDownloadAllUrl(props.seriesId)
}

/* ---------------- 批量合成并导出 ---------------- */
const showPlanModal = ref(false)
const planLoading = ref(false)
const submitting = ref(false)
const plan = ref<FinalVideosBatchPlan | null>(null)
const planItems = computed(() => plan.value?.items ?? [])
const planProcess = computed(() => planItems.value.filter((i) => i.action === 'process'))
const planSkip = computed(() => planItems.value.filter((i) => i.action === 'skip'))

async function onOpenBatch() {
  if (batchBusy.value) return
  planLoading.value = true
  try {
    plan.value = await getSeriesFinalVideosBatchPlan(props.seriesId)
    showPlanModal.value = true
  } catch (e) {
    message.error(e instanceof Error ? e.message : '读取批量计划失败')
  } finally {
    planLoading.value = false
  }
}

async function onConfirmBatch() {
  if (!plan.value?.process_count) return
  submitting.value = true
  try {
    const res = await batchComposeSeriesFinalVideos(props.seriesId)
    showPlanModal.value = false
    if (!res.job_id) {
      message.info('没有可处理的剧集')
      return
    }
    batchJob.value = null
    jobId.value = res.job_id
    message.info(`已提交 ${res.episode_count ?? 0} 集合成导出任务`)
    await queryClient.invalidateQueries({
      queryKey: ['series-final-videos', props.seriesId],
    })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '提交批量任务失败')
  } finally {
    submitting.value = false
  }
}

function onJobUpdate(job: BatchJobPayload) {
  batchJob.value = job
}
async function onJobDone(job: BatchJobPayload) {
  batchJob.value = job
  await queryClient.invalidateQueries({
    queryKey: ['series-final-videos', props.seriesId],
  })
}
function onRetried(job: BatchJobPayload) {
  batchJob.value = null
  jobId.value = job.id
}
function onCloseJob() {
  jobId.value = null
  batchJob.value = null
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="final">
    <div class="fv-page">
      <header class="page-head">
        <div class="head-copy">
          <h2 class="section-title">最终成片</h2>
          <div v-if="data" class="head-status">
            <span class="head-meta">
              已出片 <b>{{ readyCount }}</b> / {{ items.length }} 集
            </span>
            <span class="head-meta">{{ aspectRatio }} 画幅</span>
          </div>
          <div v-if="items.length" class="reel-strip" role="group" aria-label="各集出片状态">
            <button
              v-for="ep in items"
              :key="ep.episode_id"
              type="button"
              class="reel-tick"
              :class="[`is-${statusOf(ep).status}`, { 'is-active': ep.episode_id === selectedId }]"
              :title="`第 ${ep.episode_number} 集 · ${statusOf(ep).label}`"
              :aria-label="`第 ${ep.episode_number} 集，${statusOf(ep).label}`"
              :aria-current="ep.episode_id === selectedId ? 'true' : undefined"
              @click="selectEpisode(ep)"
            />
          </div>
        </div>
        <div class="head-actions">
          <n-button
            size="small"
            secondary
            :type="readyCount ? 'default' : 'primary'"
            :loading="planLoading"
            :disabled="batchBusy || !items.length"
            @click="onOpenBatch"
          >
            {{ batchBusy ? '批量处理中…' : '批量合成并导出' }}
          </n-button>
          <n-button size="small" secondary :disabled="!readyCount" @click="onDownloadAll">
            下载全部
          </n-button>
        </div>
      </header>

      <BatchJobPanel
        v-if="jobId"
        :series-id="seriesId"
        :job-id="jobId"
        @update="onJobUpdate"
        @done="onJobDone"
        @retried="onRetried"
        @close="onCloseJob"
      />

      <n-spin :show="loading">
        <EmptyState
          v-if="loadError"
          title="最终成片加载失败"
          :description="loadError"
          action-text="重新加载"
          @action="query.refetch()"
        />

        <EmptyState
          v-else-if="!items.length && data"
          title="还没有剧集"
          description="请先导入章节并确认剧本。"
          action-text="前往导入与章节"
          @action="goImport"
        />

        <div v-else-if="items.length" class="fv-layout" :style="{ '--fv-ratio-num': ratioNumber }">
          <section class="stage-col" aria-label="成片监看">
            <header class="stage-head">
              <template v-if="selectedItem">
                <span class="stage-no" aria-hidden="true">{{ pad2(selectedItem.episode_number) }}</span>
                <div class="stage-titles">
                  <h3 class="stage-title">{{ episodeTitle(selectedItem) }}</h3>
                  <div class="stage-sub">
                    <StatusTag
                      v-if="selectedStatus"
                      :status="selectedStatus.status"
                      :label="selectedStatus.label"
                      :pulse="selectedStatus.pulse"
                    />
                    <span v-if="selectedItem.export?.duration" class="stage-meta">
                      {{ formatDuration(selectedItem.export.duration) }}
                    </span>
                    <span v-if="selectedItem.export" class="stage-meta">
                      {{ formatSize(selectedItem.export.size) }} · {{ formatTime(selectedItem.export.created_at) }}
                    </span>
                    <span v-if="liveNote(selectedItem)" class="stage-live">{{ liveNote(selectedItem) }}</span>
                  </div>
                </div>
              </template>
              <h3 v-else class="stage-title">请选择一集</h3>
            </header>

            <div
              v-if="selectedItem?.status === 'ready' && selectedItem.export?.preview_url"
              class="stage-frame"
              :style="{ '--fv-ratio': ratioValue }"
            >
              <video
                :key="selectedItem.export.export_id"
                ref="videoRef"
                class="video-player"
                :src="selectedItem.export.preview_url"
                :aria-label="`${episodeLabel(selectedItem)} ${episodeTitle(selectedItem)}`"
                controls
                playsinline
                preload="metadata"
                @ended="onEnded"
              />
            </div>

            <div v-else class="stage-frame is-empty" :style="{ '--fv-ratio': ratioValue }">
              <div class="frame-empty">
                <p class="frame-empty-title">
                  {{ selectedItem ? `${episodeLabel(selectedItem)} ${selectedStatus?.label ?? ''}` : '请从右侧选择一集' }}
                </p>
                <p v-if="selectedItem?.error" class="frame-empty-hint">{{ selectedItem.error }}</p>
                <p v-else class="frame-empty-hint">
                  该集还没有最终视频，可前往单集完成合成与导出，或用上方的「批量合成并导出」一次处理多集。
                </p>
                <n-button
                  v-if="selectedItem"
                  size="small"
                  type="primary"
                  @click="goSingleEpisode(selectedItem)"
                >
                  {{ selectedItem.project_id ? '前往单集合成与导出' : '前往分析与制作' }}
                </n-button>
              </div>
            </div>

            <footer v-if="selectedItem" class="stage-bar">
              <div class="bar-nav">
                <n-button
                  size="small"
                  secondary
                  :disabled="!prevReady"
                  :title="prevReady ? `上一集：${episodeTitle(prevReady)}` : '前面没有已出片的剧集'"
                  @click="goPrev"
                >
                  <template #icon>
                    <n-icon :component="PlaySkipBackOutline" />
                  </template>
                  上一集
                </n-button>
                <n-button
                  size="small"
                  secondary
                  :disabled="!nextReady"
                  :title="nextReady ? `下一集：${episodeTitle(nextReady)}` : '后面没有已出片的剧集'"
                  @click="goNext"
                >
                  下一集
                  <template #icon>
                    <n-icon :component="PlaySkipForwardOutline" />
                  </template>
                </n-button>
              </div>
              <div class="bar-ops">
                <button
                  v-if="readyCount > 1"
                  type="button"
                  class="autoplay-toggle"
                  :class="{ 'is-on': autoplayNext }"
                  :aria-pressed="autoplayNext"
                  @click="autoplayNext = !autoplayNext"
                >
                  <span class="toggle-dot" aria-hidden="true" />
                  连播下一集
                </button>
                <n-button
                  v-if="selectedItem.status === 'ready' && selectedItem.export"
                  size="small"
                  type="primary"
                  @click="onDownloadOne(selectedItem)"
                >
                  <template #icon>
                    <n-icon :component="DownloadOutline" />
                  </template>
                  下载本集
                </n-button>
                <n-button size="small" secondary @click="goSingleEpisode(selectedItem)">
                  {{ selectedItem.project_id ? '进入单集' : '前往制作' }}
                </n-button>
              </div>
            </footer>
          </section>

          <aside class="episode-col panel-card" aria-label="选集">
            <header class="list-head">
              <span class="list-title">选集</span>
              <span class="muted">共 {{ items.length }} 集</span>
            </header>
            <ul ref="listRef" class="episode-list">
              <li v-for="ep in items" :key="ep.episode_id">
                <button
                  type="button"
                  class="episode-item"
                  :class="{
                    'is-active': ep.episode_id === selectedId,
                    'is-missing': ep.status !== 'ready',
                  }"
                  :aria-current="ep.episode_id === selectedId ? 'true' : undefined"
                  @click="selectEpisode(ep)"
                >
                  <span class="ep-no">{{ pad2(ep.episode_number) }}</span>
                  <span class="ep-main">
                    <span class="ep-title">{{ episodeTitle(ep) }}</span>
                    <span class="ep-sub">
                      <StatusTag
                        :status="statusOf(ep).status"
                        :label="statusOf(ep).label"
                        :pulse="statusOf(ep).pulse"
                      />
                      <span v-if="liveNote(ep)" class="ep-live">{{ liveNote(ep) }}</span>
                    </span>
                  </span>
                  <span v-if="ep.status === 'ready' && ep.export?.duration" class="ep-dur">
                    {{ formatDuration(ep.export.duration) }}
                  </span>
                </button>
              </li>
            </ul>
          </aside>
        </div>
      </n-spin>

      <n-modal
        v-model:show="showPlanModal"
        preset="card"
        title="批量合成并导出"
        class="fv-modal"
        :bordered="false"
        style="width: min(560px, 92vw)"
      >
        <p class="modal-note">
          逐集串行执行「合成 → 导出」，已有成片或未就绪的集会自动跳过。
        </p>
        <div v-if="planProcess.length" class="modal-group">
          <p class="group-title">
            将处理
            <span class="group-count">{{ planProcess.length }} 集</span>
          </p>
          <ul class="modal-list">
            <li v-for="it in planProcess" :key="it.episode_id" class="modal-row">
              <span class="modal-ep">{{ pad2(it.episode_number) }}</span>
              <span class="modal-name">{{ it.title || `第 ${it.episode_number} 集` }}</span>
            </li>
          </ul>
        </div>
        <div v-if="planSkip.length" class="modal-group">
          <p class="group-title">
            将跳过
            <span class="group-count">{{ planSkip.length }} 集</span>
          </p>
          <ul class="modal-list">
            <li v-for="it in planSkip" :key="it.episode_id" class="modal-row">
              <span class="modal-ep">{{ pad2(it.episode_number) }}</span>
              <span class="modal-name">{{ it.title || `第 ${it.episode_number} 集` }}</span>
              <span class="modal-reason">{{ reasonText(it.reason) }}</span>
            </li>
          </ul>
        </div>
        <p v-if="plan && !plan.process_count" class="modal-note is-warn">
          当前没有可处理的剧集。
        </p>
        <template #footer>
          <div class="modal-foot">
            <n-button size="small" secondary @click="showPlanModal = false">取消</n-button>
            <n-button
              size="small"
              type="primary"
              :loading="submitting"
              :disabled="!plan?.process_count"
              @click="onConfirmBatch"
            >
              开始合成并导出（{{ plan?.process_count ?? 0 }} 集）
            </n-button>
          </div>
        </template>
      </n-modal>
    </div>
  </SeriesShell>
</template>

<style scoped>
.fv-page {
  min-width: 0;
}
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
}
.head-copy {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
  flex: 1 1 320px;
}
.head-copy .section-title {
  margin: 0;
}
.head-status {
  display: flex;
  align-items: baseline;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.head-meta {
  font-size: 12px;
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
}
.head-meta b {
  font-family: var(--font-mono);
  font-weight: 600;
  color: var(--text-secondary);
}
.head-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

/* 各集出片状态条：一条胶片齿孔式的细刻度，点击即可切集 */
.reel-strip {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 3px;
  width: 100%;
  max-width: 360px;
  padding: 6px 0;
}
.reel-tick {
  position: relative;
  flex: 1 1 4px;
  min-width: 3px;
  height: 6px;
  padding: 0;
  border: none;
  border-radius: var(--radius-pill);
  background: var(--border-strong);
  cursor: pointer;
  transition:
    background var(--transition-fast),
    box-shadow var(--transition-fast);
}
/* 视觉上是 6px 细条，点击热区向上下各扩 6px */
.reel-tick::before {
  content: '';
  position: absolute;
  inset: -6px 0;
}
.reel-tick.is-succeeded {
  background: var(--state-success);
}
.reel-tick.is-running {
  background: var(--brand-primary);
}
.reel-tick.is-pending {
  background: var(--state-warning);
}
.reel-tick.is-failed {
  background: var(--danger);
}
.reel-tick.is-locked {
  background: var(--border-strong);
}
.reel-tick.is-active {
  box-shadow: 0 0 0 1px var(--brand-hover);
}
.reel-tick:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.fv-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 320px;
  gap: var(--sp-5);
  align-items: start;
  margin-top: var(--sp-2);
}

/* ── 监看区 ── */
.stage-col {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  min-width: 0;
}
.stage-head {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  min-width: 0;
  min-height: 40px;
}
.stage-no {
  flex: none;
  font-family: var(--font-display);
  font-size: 34px;
  font-weight: 700;
  line-height: 1;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
  color: var(--brand-hover);
}
.stage-titles {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.stage-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.008em;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.stage-sub {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.stage-meta {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
}
.stage-live {
  font-size: 11.5px;
  color: var(--text-secondary);
}
.stage-frame {
  width: 100%;
  max-width: calc(calc(100vh - 380px) * var(--fv-ratio-num, 1.7778));
  aspect-ratio: var(--fv-ratio, 16 / 9);
  max-height: calc(100vh - 380px);
  margin: 0 auto;
  background: var(--media-backdrop);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
}
.stage-frame.is-empty {
  background: var(--bg-panel);
  border-style: dashed;
  box-shadow: var(--card-sheen);
}
.video-player {
  width: 100%;
  height: 100%;
  object-fit: contain;
  background: var(--media-backdrop);
  display: block;
}
.frame-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-6);
  text-align: center;
}
.frame-empty-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-secondary);
}
.frame-empty-hint {
  margin: 0;
  max-width: 38ch;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.frame-empty :deep(.n-button) {
  margin-top: var(--sp-2);
}
.stage-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
  box-shadow: var(--card-sheen);
}
.bar-nav,
.bar-ops {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.autoplay-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  background: none;
  font-family: inherit;
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background var(--transition-fast),
    border-color var(--transition-fast);
}
.autoplay-toggle:hover {
  color: var(--text-primary);
  border-color: var(--border-strong);
}
.autoplay-toggle:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.toggle-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--text-disabled);
  transition: background var(--transition-fast);
}
.autoplay-toggle.is-on {
  color: var(--brand-hover);
  background: var(--brand-soft);
  border-color: var(--brand-line);
}
.autoplay-toggle.is-on .toggle-dot {
  background: var(--brand-primary);
}

/* ── 选集 ── */
.episode-col {
  padding: var(--sp-3);
  min-width: 0;
}
.list-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: 0 var(--sp-1) var(--sp-2);
  border-bottom: 1px solid var(--border-subtle);
}
.list-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.muted {
  font-size: 12px;
  color: var(--text-tertiary);
}
.episode-list {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  max-height: calc(100vh - 380px);
  overflow-y: auto;
  scrollbar-gutter: stable;
}
.episode-item {
  position: relative;
  width: 100%;
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-3) var(--sp-2) calc(var(--sp-3) + 3px);
  border: 1px solid transparent;
  border-radius: var(--radius);
  background: none;
  text-align: left;
  font-family: inherit;
  cursor: pointer;
  transition:
    background var(--transition-fast),
    border-color var(--transition-fast);
}
.episode-item::before {
  content: '';
  position: absolute;
  left: 0;
  top: 7px;
  bottom: 7px;
  width: 3px;
  border-radius: var(--radius-pill);
  background: transparent;
  transition: background var(--transition-fast);
}
.episode-item:hover {
  background: var(--overlay-hover);
  border-color: var(--border-subtle);
}
.episode-item:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.episode-item.is-active {
  background: var(--overlay-selected);
  border-color: var(--brand-line);
}
.episode-item.is-active::before {
  background: var(--brand-primary);
}
.episode-item.is-missing .ep-title {
  color: var(--text-secondary);
}
.ep-no {
  flex: none;
  width: 26px;
  font-family: var(--font-mono);
  font-size: 16px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
  transition: color var(--transition-fast);
}
.episode-item.is-active .ep-no {
  color: var(--brand-hover);
}
.ep-main {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ep-title {
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ep-sub {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.ep-live {
  font-size: 11px;
  color: var(--text-tertiary);
}
.ep-dur {
  flex: none;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
}

/* ── 批量确认弹窗 ── */
.modal-note {
  margin: 0 0 var(--sp-3);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.modal-note.is-warn {
  color: var(--state-warning);
  margin-bottom: 0;
}
.modal-group {
  margin-bottom: var(--sp-4);
}
.modal-group:last-of-type {
  margin-bottom: 0;
}
.group-title {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  margin: 0 0 var(--sp-2);
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.group-count {
  font-family: var(--font-mono);
  font-size: 11.5px;
  font-weight: 500;
  color: var(--text-tertiary);
}
.modal-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  max-height: 200px;
  overflow-y: auto;
}
.modal-row {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding: 6px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  font-size: 12px;
}
.modal-ep {
  flex: none;
  width: 22px;
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}
.modal-name {
  flex: 1 1 140px;
  min-width: 0;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.modal-reason {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--text-tertiary);
  text-align: right;
}
.modal-foot {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}

@media (max-width: 1100px) {
  .fv-layout {
    grid-template-columns: minmax(0, 1fr);
  }
  .episode-list {
    max-height: 300px;
  }
}
@media (max-width: 768px) {
  .stage-frame {
    max-width: 100%;
    max-height: none;
  }
  .stage-no {
    font-size: 28px;
  }
  .stage-bar {
    align-items: stretch;
  }
  .bar-nav,
  .bar-ops {
    width: 100%;
  }
  .bar-nav :deep(.n-button),
  .bar-ops :deep(.n-button) {
    flex: 1 1 auto;
  }
}
@media (max-width: 480px) {
  .ep-title {
    white-space: normal;
  }
  .head-actions {
    width: 100%;
  }
  .head-actions :deep(.n-button) {
    flex: 1 1 auto;
  }
  .modal-reason {
    margin-left: 0;
    width: 100%;
    text-align: left;
  }
  .modal-foot {
    flex-wrap: wrap;
  }
  .modal-foot :deep(.n-button) {
    flex: 1 1 auto;
  }
}
</style>
