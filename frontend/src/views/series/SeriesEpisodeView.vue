<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import {
  NAlert,
  NButton,
  NCard,
  NModal,
  NSpin,
  NTag,
  useMessage,
} from 'naive-ui'
import {
  acceptImpactReview,
  checkContinuity,
  confirmScript,
  createFirstEpisode,
  createNextEpisode,
  createRevision,
  expandOutline,
  extractFacts,
  getDirectorSummary,
  getEpisodeByNumber,
  getSeries,
  listContinuityIssues,
  listScripts,
  regenerateEpisode,
  saveScript,
  updateFacts,
} from '@/api/series'
import { ApiError } from '@/api/client'
import { getTask } from '@/api/tasks'
import { useSeriesBusinessError } from '@/composables/useSeriesBusinessError'
import EpisodeIdeaPanel from '@/components/series/EpisodeIdeaPanel.vue'
import EpisodeReviewPanel from '@/components/series/EpisodeReviewPanel.vue'
import EpisodeConfirmedPanel from '@/components/series/EpisodeConfirmedPanel.vue'
import type { ContinuityIssue, SeriesScript } from '@/types/series'

const route = useRoute()
const router = useRouter()
const message = useMessage()
const queryClient = useQueryClient()

const seriesId = computed(() => String(route.params.id ?? ''))
const episodeNumber = computed(() => Number(route.params.number ?? 1))
const businessError = useSeriesBusinessError(() => seriesId.value)

const pageQuery = useQuery({
  queryKey: ['series-episode-page', seriesId, episodeNumber],
  queryFn: () => getEpisodeByNumber(seriesId.value, episodeNumber.value),
  enabled: computed(() => Boolean(seriesId.value) && Number.isFinite(episodeNumber.value)),
  retry: false,
})
const seriesQuery = useQuery({
  queryKey: ['series-detail', seriesId],
  queryFn: () => getSeries(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const page = computed(() => pageQuery.data.value ?? null)
const episode = computed(() => page.value?.episode ?? null)
const episodeId = computed(() => episode.value?.id ?? '')

const scriptsQuery = useQuery({
  queryKey: ['episode-scripts', episodeId],
  queryFn: () => listScripts(episodeId.value),
  enabled: computed(() => Boolean(episodeId.value)),
})
const issuesQuery = useQuery({
  queryKey: ['episode-issues', episodeId],
  queryFn: () => listContinuityIssues(episodeId.value),
  enabled: computed(() => Boolean(episodeId.value)),
})
const summaryQuery = useQuery({
  queryKey: ['episode-director-summary', episodeId],
  queryFn: () => getDirectorSummary(episodeId.value),
  enabled: computed(() => Boolean(episodeId.value) && episode.value?.script_status === 'confirmed'),
})

const scripts = computed<SeriesScript[]>(() => scriptsQuery.data.value ?? [])
const selectedScriptId = ref('')
const selectedScript = computed<SeriesScript | null>(() => {
  const list = scripts.value
  if (!list.length) return null
  return list.find((s) => s.id === selectedScriptId.value) ?? list[0]
})
const issues = computed<ContinuityIssue[]>(() => (issuesQuery.data.value?.issues ?? []) as ContinuityIssue[])
const issuesStatus = computed(() => issuesQuery.data.value?.status ?? '')

watch(
  () => [scripts.value.length, episode.value?.script_current_version_id],
  () => {
    const current = episode.value?.script_current_version_id
    if (current && scripts.value.some((s) => s.id === current)) {
      selectedScriptId.value = current
      return
    }
    if (!selectedScriptId.value && scripts.value.length) {
      selectedScriptId.value = scripts.value[0].id
    }
  },
  { immediate: true },
)

const localGenerating = ref(false)

const stage = computed<'idea' | 'generating' | 'review' | 'confirmed' | 'needs_review'>(() => {
  const ep = episode.value
  if (!ep) return localGenerating.value ? 'generating' : 'idea'
  if (ep.script_status === 'needs_review') return 'needs_review'
  if (ep.script_status === 'analyzing' || localGenerating.value) return 'generating'
  if (ep.script_status === 'confirmed' && ep.script_current_version_id === ep.confirmed_script_version_id) {
    return 'confirmed'
  }
  if (ep.script_current_version_id) return 'review'
  return 'idea'
})

const title = computed(() => {
  const ep = episode.value
  if (ep) return `第 ${ep.episode_number} 集${ep.title ? ' · ' + ep.title : ''}`
  return page.value?.mode === 'first' ? '创作第 1 集' : `续写第 ${episodeNumber.value} 集`
})

const errorPayload = computed(() => {
  const err = pageQuery.error.value as ApiError | null
  if (!err) return null
  return {
    code: err.code,
    message: err.message,
    expected: Number((err.detail as Record<string, unknown> | undefined)?.expected_episode_number ?? 0),
  }
})

// ---------------- 任务轮询 ----------------
const taskId = ref('')
const taskStatus = ref('')
const taskProgress = ref(0)
const taskStep = ref('')
const taskMessage = ref('')
let pollTimer: number | null = null

function stopPolling() {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
}

async function pollTask() {
  if (!taskId.value) return
  try {
    const detail = await getTask(taskId.value)
    taskStatus.value = detail.status ?? ''
    taskProgress.value = detail.progress ?? 0
    taskStep.value = detail.current_step ?? ''
    taskMessage.value = detail.current_message ?? ''
    if (['completed', 'failed', 'cancelled'].includes(taskStatus.value)) {
      stopPolling()
      localGenerating.value = false
      if (taskStatus.value === 'completed') {
        message.success('剧本已生成，进入审核')
      } else {
        message.error(detail.error_msg || '剧本生成失败')
      }
      await refreshAll()
    }
  } catch (err) {
    stopPolling()
    taskMessage.value = err instanceof Error ? err.message : '任务状态查询失败'
  }
}

function startPolling(id: string) {
  taskId.value = id
  taskStatus.value = 'queued'
  taskProgress.value = 0
  stopPolling()
  pollTimer = window.setInterval(() => void pollTask(), 2500)
  void pollTask()
}

watch(
  () => page.value?.next_action,
  (action) => {
    if (action?.action === 'wait' && action.task_id && !pollTimer) {
      startPolling(action.task_id)
    }
  },
  { immediate: true },
)

async function refreshAll() {
  await Promise.all([
    pageQuery.refetch(),
    seriesQuery.refetch(),
    scriptsQuery.refetch(),
    issuesQuery.refetch(),
  ])
  if (stage.value === 'confirmed') void summaryQuery.refetch()
  void queryClient.invalidateQueries({ queryKey: ['series-next-action', seriesId.value] })
  void queryClient.invalidateQueries({ queryKey: ['series-episodes', seriesId.value] })
}

// ---------------- 构思 ----------------
const creating = ref(false)
const defaultIdea = ref('')
const defaultDirectionId = ref('')

async function onCreate(payload: {
  mode: 'ai' | 'manual'
  idea: string
  content: string
  title: string
  outlineFirst: boolean
  directionId: string | null
}) {
  creating.value = true
  localGenerating.value = true
  try {
    if (!episode.value || (!episode.value.script_current_version_id && page.value?.mode === 'first')) {
      const res = await createFirstEpisode(seriesId.value, {
        mode: payload.mode,
        idea: payload.idea || null,
        content: payload.mode === 'manual' ? payload.content : null,
        title: payload.title || null,
        outline_first: payload.outlineFirst,
      })
      if (res.task_id) {
        startPolling(res.task_id)
      } else if (res.script_version_id && res.episode_id) {
        message.success('剧本已保存，正在抽取剧情事实…')
        await extractFacts(res.episode_id, res.script_version_id)
        localGenerating.value = false
        message.success('事实已抽取，请核对后确认')
      }
    } else {
      const res = await createNextEpisode(seriesId.value, {
        idea: payload.idea || null,
        direction_id: payload.directionId,
        title: payload.title || null,
        outline_first: payload.outlineFirst,
        idempotency_key: `${episode.value.id}-${Date.now()}`,
      })
      startPolling(res.task_id)
    }
    await refreshAll()
  } catch (err) {
    localGenerating.value = false
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '提交失败')
  } finally {
    creating.value = false
  }
}

// ---------------- 审核 ----------------
const saving = ref(false)
const extracting = ref(false)
const confirming = ref(false)
const checking = ref(false)
const regenerating = ref(false)

async function onSave(content: string) {
  if (!episode.value) return
  saving.value = true
  try {
    const saved = await saveScript(episode.value.id, { content })
    message.success('已保存为新版本，正在抽取剧情事实…')
    extracting.value = true
    try {
      await extractFacts(episode.value.id, saved.id)
      message.success('剧情事实已抽取，请核对后确认')
    } finally {
      extracting.value = false
    }
    await scriptsQuery.refetch()
    await pageQuery.refetch()
    await issuesQuery.refetch()
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '保存失败')
  } finally {
    saving.value = false
  }
}

async function onExtract() {
  const script = selectedScript.value
  if (!script || !episode.value) return
  extracting.value = true
  try {
    await extractFacts(episode.value.id, script.id)
    message.success('剧情事实已抽取，请核对后确认')
    await scriptsQuery.refetch()
    await issuesQuery.refetch()
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '事实抽取失败')
  } finally {
    extracting.value = false
  }
}

async function onUpdateFacts(events: Array<Record<string, unknown>>) {
  const script = selectedScript.value
  if (!script || !episode.value) return
  try {
    await updateFacts(episode.value.id, script.id, { events })
    message.success('事实已保存')
    await scriptsQuery.refetch()
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '保存事实失败')
  }
}

async function onCheck() {
  if (!episode.value) return
  checking.value = true
  try {
    await checkContinuity(episode.value.id)
    await issuesQuery.refetch()
    await pageQuery.refetch()
  } catch (err) {
    message.error(err instanceof Error ? err.message : '连续性检查失败')
  } finally {
    checking.value = false
  }
}

async function onConfirm(payload: { allowEmptyFacts: boolean; riskOverrideReason: string | null }) {
  const script = selectedScript.value
  const series = seriesQuery.data.value
  if (!script || !episode.value) return
  if (!series) {
    message.warning('系列状态版本未知，请刷新页面后重试')
    return
  }
  confirming.value = true
  try {
    await confirmScript(episode.value.id, script.id, {
      expected_series_state_version: series.state_version,
      allow_empty_facts: payload.allowEmptyFacts,
      risk_override: payload.riskOverrideReason ? { reason: payload.riskOverrideReason } : null,
      acknowledge_impact: false,
    })
    message.success('剧本已确认，剧情事实已入账')
    await refreshAll()
    await router.replace({
      name: 'series-episode',
      params: { id: seriesId.value, number: String(episode.value.episode_number) },
    })
  } catch (err) {
    const apiError = err as ApiError
    if (apiError.code === 'series_state_version_conflict') {
      await seriesQuery.refetch()
      message.error('剧情状态已变化，已刷新最新状态，请重新确认')
    } else if (apiError.code === 'RISK_OVERRIDE_REQUIRED') {
      message.error('存在阻断级问题，请在确认弹窗中选择「了解风险，仍确认」')
      await issuesQuery.refetch()
    } else if (apiError.code === 'IMPACT_REVIEW_REQUIRED') {
      message.error('本集后面还有已确认剧集，请先完成影响分析')
    } else if (businessError.handle(err)) {
      /* 已弹「去处理」 */
    } else {
      message.error(apiError.message || '确认失败')
    }
  } finally {
    confirming.value = false
  }
}

async function onExpand() {
  const script = selectedScript.value
  if (!script || !episode.value) return
  regenerating.value = true
  try {
    await expandOutline(episode.value.id, script.id)
    message.success('已按大纲生成完整剧本')
    await scriptsQuery.refetch()
    await pageQuery.refetch()
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '展开大纲失败')
  } finally {
    regenerating.value = false
  }
}

async function onRegenerate(idea: string) {
  if (!episode.value) return
  regenerating.value = true
  try {
    const res = await regenerateEpisode(episode.value.id, { idea: idea || null })
    startPolling(res.task_id)
    await pageQuery.refetch()
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '重新生成失败')
  } finally {
    regenerating.value = false
  }
}

// ---------------- 已确认 / 续写 ----------------
const planning = ref(false)

async function onContinue(payload: { directionId: string | null; idea: string }) {
  if (!page.value) return
  planning.value = true
  try {
    const res = await createNextEpisode(seriesId.value, {
      idea: payload.idea || null,
      direction_id: payload.directionId,
      idempotency_key: `${seriesId.value}-${payload.directionId ?? 'free'}-${Date.now()}`,
    })
    message.success(`已开始创作第 ${res.episode_number} 集`)
    await router.push({
      name: 'series-episode',
      params: { id: seriesId.value, number: String(res.episode_number) },
    })
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '创建下一集失败')
  } finally {
    planning.value = false
  }
}

function goProduce() {
  const projectId = episode.value?.project_id
  if (!projectId) {
    message.warning('生产项目还没创建，请确认剧本后再试')
    return
  }
  void router.push({ name: 'script', params: { id: projectId } })
}

// ---------------- 修订 / 复核 ----------------
const showImpact = ref(false)
const impactData = ref<Record<string, unknown> | null>(null)
const revising = ref(false)
const reviewing = ref(false)

async function startRevise() {
  if (!episode.value) return
  revising.value = true
  try {
    const res = await createRevision(episode.value.id, { acknowledge_impact: false })
    impactData.value = (res.impact as Record<string, unknown>) ?? {}
    showImpact.value = true
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '影响分析失败')
  } finally {
    revising.value = false
  }
}

async function confirmRevise() {
  if (!episode.value) return
  revising.value = true
  try {
    await createRevision(episode.value.id, { acknowledge_impact: true })
    showImpact.value = false
    message.success('已生成修订草稿，修改后请重新抽取事实并确认')
    await refreshAll()
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '生成修订草稿失败')
  } finally {
    revising.value = false
  }
}

async function acceptReview() {
  if (!episode.value) return
  reviewing.value = true
  try {
    await acceptImpactReview(episode.value.id)
    message.success('已通过复核，本集剧本保持不变')
    await refreshAll()
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '复核失败')
  } finally {
    reviewing.value = false
  }
}

watch(
  () => [route.query.revise, stage.value],
  () => {
    if (route.query.revise === '1' && stage.value === 'confirmed') {
      void startRevise()
      void router.replace({ name: 'series-episode', params: route.params })
    }
  },
  { immediate: true },
)

const impactEpisodes = computed(() => {
  const list = (impactData.value?.affected_episodes as Array<Record<string, unknown>> | undefined) ?? []
  return list
})

const stageItems = computed(() => {
  const index =
    stage.value === 'confirmed' ? 3 : stage.value === 'review' || stage.value === 'needs_review' ? 2 : stage.value === 'generating' ? 1 : 0
  return [
    { key: 'idea', label: '构思' },
    { key: 'generating', label: '生成' },
    { key: 'review', label: '审核' },
    { key: 'confirmed', label: '已确认' },
  ].map((item, i) => ({ ...item, active: i <= index, current: i === index }))
})

function goDetail() {
  void router.push({ name: 'series-detail', params: { id: seriesId.value } })
}

function goExpected() {
  const number = errorPayload.value?.expected || 1
  void router.push({ name: 'series-episode', params: { id: seriesId.value, number: String(number) } })
}

onBeforeUnmount(stopPolling)
</script>

<template>
  <div class="episode-page">
    <header class="page-head">
      <div class="head-main">
        <n-button text size="tiny" class="back-link" @click="goDetail">← 返回系列</n-button>
        <h1>{{ title }}</h1>
        <div v-if="page" class="meta">
          <n-tag v-if="episode" size="small">
            {{ episode.script_status === 'needs_review' ? '需复核' : episode.script_status === 'confirmed' ? '剧本已确认' : episode.script_status === 'analyzing' ? '生成中' : '剧本草稿' }}
          </n-tag>
          <n-tag v-if="page.setup_status !== 'ready'" size="small" type="warning">设定未确认</n-tag>
          <span class="hint">设定 v{{ page.bible_version }} · 剧情状态 v{{ page.series_state_version }}</span>
        </div>
      </div>
      <div class="stage-bar">
        <span
          v-for="item in stageItems"
          :key="item.key"
          class="stage-item"
          :class="{ active: item.active, current: item.current }"
        >{{ item.label }}</span>
      </div>
    </header>

    <div v-if="pageQuery.isPending.value" class="state-box">
      <n-spin size="small" />
      <span>加载剧集…</span>
    </div>

    <div v-else-if="errorPayload" class="state-box error">
      <p>{{ errorPayload.message }}</p>
      <n-button v-if="errorPayload.code === 'EPISODE_SEQUENCE_INVALID'" size="small" @click="goExpected">
        去第 {{ errorPayload.expected }} 集
      </n-button>
      <n-button size="small" @click="goDetail">返回系列</n-button>
    </div>

    <template v-else-if="page">
      <!-- 生成中 -->
      <n-card v-if="stage === 'generating'" size="small" class="progress-card" title="正在生成剧本">
        <div class="progress-row">
          <span class="hint">{{ taskStep || '生成中' }}</span>
          <div class="progress-track"><div class="progress-bar" :style="{ width: (taskProgress || 0) + '%' }"></div></div>
          <span class="hint">{{ taskProgress || 0 }}%</span>
        </div>
        <p class="hint">{{ taskMessage || '完成后会自动进入审核，不需要手动刷新。' }}</p>
        <n-button size="small" @click="refreshAll">刷新</n-button>
      </n-card>

      <!-- 需复核 -->
      <template v-else-if="stage === 'needs_review'">
        <n-alert type="warning" :bordered="false" class="review-alert">
          <p class="alert-title">上游剧集已修订，本集可能需要复核</p>
          <p class="hint">
            {{ (episode?.review_reason as any)?.message || '确认剧本的连续性快照已按最新上游重算。' }}
          </p>
          <div class="alert-actions">
            <n-button size="small" type="primary" :loading="reviewing" @click="acceptReview">
              保持本集不变，通过复核
            </n-button>
            <n-button size="small" :loading="revising" @click="startRevise">修订本集</n-button>
          </div>
        </n-alert>
      </template>

      <!-- 构思 -->
      <template v-else-if="stage === 'idea'">
        <n-alert v-if="page.setup_status !== 'ready'" type="warning" :bordered="false">
          故事设定还没确认，先完成设定再创作。
          <n-button text type="primary" size="small" @click="router.push({ name: 'series-setup', params: { id: seriesId } })">
            去完善设定
          </n-button>
        </n-alert>
        <EpisodeIdeaPanel
          v-if="page.setup_status === 'ready'"
          :mode="page.mode"
          :prev-summary="page.prev_summary"
          :directions="page.directions"
          :open-threads="page.open_threads"
          :risks="page.next_action.risks.map((r) => r.message)"
          :creating="creating"
          :default-idea="defaultIdea"
          :default-direction-id="defaultDirectionId"
          @submit="onCreate"
        />
      </template>

      <!-- 审核 -->
      <template v-else-if="stage === 'review'">
        <EpisodeReviewPanel
          v-if="selectedScript"
          :script="selectedScript"
          :scripts="scripts"
          :episode-number="episode?.episode_number ?? episodeNumber"
          :issues="issues"
          :issues-status="issuesStatus"
          :state-version="page.series_state_version"
          :saving="saving"
          :extracting="extracting"
          :confirming="confirming"
          :checking="checking"
          :regenerating="regenerating"
          @select-version="(id) => (selectedScriptId = id)"
          @save="onSave"
          @regenerate="onRegenerate"
          @extract="onExtract"
          @update-facts="onUpdateFacts"
          @confirm="onConfirm"
          @expand="onExpand"
          @check="onCheck"
        />
        <div v-else class="state-box"><n-spin size="small" /><span>加载剧本版本…</span></div>
      </template>

      <!-- 已确认 -->
      <template v-else-if="stage === 'confirmed' && episode">
        <EpisodeConfirmedPanel
          :episode="episode"
          :summary="summaryQuery.data.value ?? null"
          :loading-summary="summaryQuery.isFetching.value"
          :planning="planning"
          @continue="onContinue"
          @produce="goProduce"
          @revise="startRevise"
        />
      </template>
    </template>

    <n-modal v-model:show="showImpact" preset="card" title="修订本集的影响分析" style="width: 600px">
      <p class="impact-intro">
        已确认的剧本不会被原地覆盖，修订会生成新草稿；重新确认后，后续已确认集会标记为需复核。
      </p>
      <div v-if="impactEpisodes.length" class="impact-list">
        <div v-for="item in impactEpisodes" :key="String(item.id)" class="impact-item">
          <span>第 {{ item.episode_number }} 集</span>
          <span class="hint">已确认事件 {{ item.confirmed_event_count ?? 0 }} 条</span>
        </div>
      </div>
      <p v-else class="hint">后续没有已确认剧集，本次修订不会影响其他集。</p>
      <template #footer>
        <div class="modal-footer">
          <n-button @click="showImpact = false">取消</n-button>
          <n-button type="primary" :loading="revising" @click="confirmRevise">
            确认影响，生成修订草稿
          </n-button>
        </div>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.episode-page {
  max-width: var(--page-max);
  margin: 0 auto;
  padding: var(--sp-6) var(--sp-8) var(--sp-16);
}
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: var(--sp-5);
  flex-wrap: wrap;
  padding-bottom: var(--sp-4);
  margin-bottom: var(--sp-4);
  border-bottom: 1px solid var(--border-subtle);
}
.back-link {
  color: var(--text-tertiary);
}
.back-link:hover {
  color: var(--brand-hover);
}
.page-head h1 {
  margin: 2px 0 0;
  font-family: var(--font-display);
  font-size: 28px;
  font-weight: 600;
  line-height: 1.25;
  color: var(--text-primary);
}
.meta {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-2);
}
.hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.stage-bar {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.stage-item {
  padding: 4px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  font-size: 12px;
  color: var(--text-tertiary);
  background: var(--bg-panel);
}
.stage-item.active {
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.stage-item.current {
  border-color: var(--brand-primary);
  color: var(--brand-hover);
}
.progress-card {
  margin-bottom: var(--sp-3);
}
.progress-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin-bottom: 6px;
}
.progress-track {
  flex: 1;
  height: 4px;
  overflow: hidden;
  border-radius: 2px;
  background: var(--bg-sunken);
}
.progress-bar {
  height: 100%;
  background: var(--brand-primary);
  transition: width var(--transition-base);
}
.review-alert {
  margin-bottom: var(--sp-3);
}
.alert-title {
  margin: 0 0 4px;
  font-size: 13px;
  font-weight: 600;
}
.alert-actions {
  display: flex;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.state-box {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--sp-2);
  padding: var(--sp-12);
  color: var(--text-secondary);
  font-size: 13px;
}
.state-box.error {
  flex-direction: column;
  color: var(--danger);
}
.impact-intro {
  margin: 0 0 var(--sp-3);
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.impact-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.impact-item {
  display: flex;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--accent-amber);
  border-radius: var(--radius);
  font-size: 13px;
  color: var(--text-primary);
}
.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}
@media (max-width: 768px) {
  .episode-page {
    padding: var(--sp-4) var(--sp-4) var(--sp-12);
  }
  .page-head h1 {
    font-size: 23px;
  }
}
</style>
