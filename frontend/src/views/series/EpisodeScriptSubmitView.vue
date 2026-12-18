<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NInput, NInputNumber, NModal, NSpin, useMessage } from 'naive-ui'
import { createEpisode, getSeries } from '@/api/series'
import { confirmParseVersion, getProject } from '@/api/projects'
import type { ScriptNormalizeResult } from '@/api/projects'
import {
  getWorkspaceSummary,
  normalizeSeriesScript,
  precheckScript,
  splitSubmitScript,
  startAnalysis,
  submitUserScript,
} from '@/api/seriesV3'
import type { ScriptPrecheckResult } from '@/types/seriesV3'
import ScriptCompareModal from '@/components/script/ScriptCompareModal.vue'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 提交本集剧本：必填「剧本标题」和「剧本正文」。
 * 流程：校验优化剧本（可选）→ 保存剧本 → 解析制作数据 → 确认解析 → 进入项目资产页。
 * 集号自动取下一集。
 *
 * 超预算处理：保存前先调只读预检；正文超出当前模型输入预算时弹窗让用户选择
 * 「预览并拆分保存 / 返回修改 / 仅保存剧本」，绝不静默截断或静默失败。
 */
const route = useRoute()
const router = useRouter()
const message = useMessage()
const queryClient = useQueryClient()

const seriesId = computed(() => String(route.params.id ?? ''))
/** 已存在的空剧集：从剧集页/工作区带 ?episodeId=xxx 进来，直接补剧本，不再新建一集 */
const episodeId = computed(() =>
  route.params.episodeId
    ? String(route.params.episodeId)
    : String(route.query.episodeId ?? ''),
)
const presetNumber = computed(() => {
  const raw = Number(route.query.number ?? 0)
  return Number.isFinite(raw) && raw > 0 ? raw : null
})

const content = ref('')
const title = ref('')
const titleError = ref('')
const submitting = ref(false)
const errorText = ref('')

/** 预算预检结果与拆分弹窗状态 */
const budgetPlan = ref<ScriptPrecheckResult | null>(null)
const showBudgetModal = ref(false)
const splitCount = ref<number | null>(null)
const splitChecking = ref(false)

const seriesQuery = useQuery({
  queryKey: ['series-detail', seriesId],
  queryFn: () => getSeries(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const nextNumber = computed(() => (seriesQuery.data.value?.episode_count ?? 0) + 1)
/** 标题/集号展示：已存在剧集优先用它自己的集号 */
const displayNumber = computed(() => presetNumber.value ?? nextNumber.value)
const charCount = computed(() => content.value.length)
const MAX_CHARS = 50000
const canSubmit = computed(
  () => content.value.trim().length > 0 && charCount.value <= MAX_CHARS && !submitting.value,
)

/** 本次提交的目标集号：已存在剧集用它自己的集号，新集取下一集 */
const targetNumber = computed(() =>
  episodeId.value ? displayNumber.value : nextNumber.value,
)

/** 幂等键：同一次页面提交只生成一次，重试复用，避免重复建版本 */
const clientRequestId = ref(`web-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`)

function errText(err: any, fallback: string): string {
  return err?.response?.data?.message ?? err?.message ?? fallback
}

/** 保存前校验标题必填 */
function validateTitle(): boolean {
  if (title.value.trim()) {
    titleError.value = ''
    return true
  }
  titleError.value = '请填写剧本标题'
  return false
}

/* ---------------- 校验优化剧本（只读，采用后仍由用户确认保存） ---------------- */
const normalizing = ref(false)
const normalizeResult = ref<ScriptNormalizeResult | null>(null)
const compareVisible = ref(false)

async function onNormalize() {
  if (!content.value.trim()) {
    message.warning('请先填写剧本正文')
    return
  }
  // 已经校验过：直接回看结果，不重复调用模型
  if (normalizeResult.value) {
    compareVisible.value = true
    return
  }
  normalizing.value = true
  try {
    normalizeResult.value = await normalizeSeriesScript(seriesId.value, content.value)
    compareVisible.value = true
  } catch (err: any) {
    message.error(errText(err, '剧本校验失败'))
  } finally {
    normalizing.value = false
  }
}

function adoptNormalized() {
  if (!normalizeResult.value) return
  content.value = normalizeResult.value.normalized_text
  compareVisible.value = false
  message.success('已采用优化稿，可继续编辑或保存并解析')
}

function keepOriginal() {
  compareVisible.value = false
  normalizeResult.value = null
}

function forceAdoptNormalized() {
  adoptNormalized()
  message.warning('已强制采用优化稿，请核对内容差异')
}

// 采用优化稿后再次手动编辑正文：旧校验结果不再对应当前正文，自动作废
watch(content, (value) => {
  if (normalizeResult.value && value !== normalizeResult.value.normalized_text) {
    normalizeResult.value = null
    compareVisible.value = false
  }
})

/* ---------------- 保存 → 解析 → 确认解析 → 进入资产 ---------------- */
type FlowState = 'idle' | 'saving' | 'parsing' | 'confirming' | 'done' | 'failed'
const flowState = ref<FlowState>('idle')
const flowError = ref('')
const flowEpisodeId = ref('')
const flowProjectId = ref('')
let disposed = false

onBeforeUnmount(() => {
  disposed = true
})

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

/** 保存本集剧本，返回提交结果 */
async function saveEpisode() {
  let targetEpisodeId = episodeId.value
  if (!targetEpisodeId) {
    const ep = await createEpisode(seriesId.value, {
      episode_number: targetNumber.value,
      title: title.value.trim(),
    })
    targetEpisodeId = ep.id
  }
  return submitUserScript(seriesId.value, targetEpisodeId, {
    content: content.value,
    title: title.value.trim(),
    client_request_id: clientRequestId.value,
  })
}

/** 在剧集页完成制作解析与解析确认，随后进入项目资产页 */
async function runParse(episode: string, project: string) {
  flowState.value = 'parsing'
  try {
    await startAnalysis(episode)
  } catch (err: any) {
    // 已有在途任务：继续等待下一次状态即可
    if (err?.code !== 'series_analysis_in_progress') throw err
  }

  const started = Date.now()
  while (!disposed && Date.now() - started < 15 * 60 * 1000) {
    const summary = await getWorkspaceSummary(seriesId.value)
    const ep = summary.episodes.find((item) => item.episode_id === episode)
    if (!ep) throw new Error('找不到本集状态')
    if (ep.project_parse_status === 'confirmed') return
    if (ep.project_parse_status === 'failed') {
      throw new Error('制作解析失败，请到项目解析页查看原因后重试')
    }
    if (ep.project_parse_status === 'review') {
      flowState.value = 'confirming'
      if (!ep.project_parse_version_id) throw new Error('解析版本缺失，无法确认')
      const projectDetail = await getProject(project)
      await confirmParseVersion(
        project,
        ep.project_parse_version_id,
        projectDetail.current_parse_version_id,
      )
      return
    }
    await sleep(2500)
  }
  throw new Error('解析等待超时，请到项目解析页查看进度')
}

async function onSubmit() {
  if (!canSubmit.value) return
  if (!validateTitle()) return
  errorText.value = ''
  flowError.value = ''
  flowState.value = 'saving'
  submitting.value = true
  try {
    // 先只读预检：超预算不写任何数据，交由用户决定
    const plan = await precheckScript(seriesId.value, {
      content: content.value,
      episode_number: targetNumber.value,
      episode_id: episodeId.value || null,
    })
    budgetPlan.value = plan
    // 超预算（needs_split）或方案不可行（!ok）都必须由用户决定，不能直接保存后解析
    if (plan.needs_split || !plan.ok) {
      splitCount.value = plan.segment_count > 1 ? plan.segment_count : null
      showBudgetModal.value = true
      flowState.value = 'idle'
      return
    }

    const result = await saveEpisode()
    flowEpisodeId.value = result.episode_id
    if (!result.project_id) throw new Error('本集尚未建立生产项目，无法解析')
    flowProjectId.value = result.project_id

    try {
      await runParse(result.episode_id, result.project_id)
    } catch (parseErr: any) {
      if (parseErr?.code === 'series_assets_not_ready') {
        // 剧集剧本已保存；公共资产出图 → 存入公共资产库是解析前的必须环节，引导先去完成
        message.warning(`${parseErr.message}。本集剧本已保存，请先完成公共资产出图与入库。`, {
          duration: 6000,
        })
        void queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
        void queryClient.invalidateQueries({ queryKey: ['series-episodes'] })
        if (!disposed) {
          void router.push({ name: 'series-assets', params: { id: seriesId.value } })
        }
        return
      }
      throw parseErr
    }
    flowState.value = 'done'
    message.success(
      `第 ${result.episode_number} 集已保存并解析完成，进入项目资产页（同名公共素材已自动引用）`,
      { duration: 5000 },
    )
    void queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
    void queryClient.invalidateQueries({ queryKey: ['series-episodes'] })
    void queryClient.invalidateQueries({ queryKey: ['episode-analysis'] })
    if (!disposed) {
      void router.push(`/project/${result.project_id}/assets`)
    }
  } catch (err: any) {
    const msg = errText(err, '保存或解析失败')
    flowState.value = 'failed'
    flowError.value = msg
    errorText.value = msg
  } finally {
    submitting.value = false
  }
}

function goProjectParse() {
  if (!flowProjectId.value) return
  void router.push(`/project/${flowProjectId.value}/parse`)
}

const FLOW_STEPS = [
  { key: 'saving', label: '保存剧本' },
  { key: 'parsing', label: '解析制作数据' },
  { key: 'confirming', label: '确认解析' },
  { key: 'done', label: '进入项目资产' },
] as const

const flowStepIndex = computed(() => {
  const idx = FLOW_STEPS.findIndex((s) => s.key === flowState.value)
  return idx
})

function flowStepClass(index: number): string {
  if (flowState.value === 'failed') return index === 0 ? 'is-done' : 'is-failed'
  if (flowState.value === 'done') return 'is-done'
  if (index < flowStepIndex.value) return 'is-done'
  if (index === flowStepIndex.value) return 'is-current'
  return ''
}

/** 仅保存原文（正文超预算、无法自动拆分时的保守选项） */
async function onSaveWithoutAnalysis() {
  showBudgetModal.value = false
  submitting.value = true
  errorText.value = ''
  try {
    const result = await saveEpisode()
    message.success(`第 ${result.episode_number} 集剧本已保存（版本 v${result.series_script_version}）`)
    void queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
    void queryClient.invalidateQueries({ queryKey: ['series-episodes'] })
    if (result.project_id) {
      void router.push(`/project/${result.project_id}/parse`)
    } else {
      void router.push({ name: 'series-episodes', params: { id: seriesId.value } })
    }
  } catch (err: any) {
    errorText.value = errText(err, '保存失败')
  } finally {
    submitting.value = false
  }
}

/** 调整拆分集数后重新预检：仍超预算就不允许提交 */
async function onSplitCountChange(value: number | null) {
  splitCount.value = value
  if (!value) return
  splitChecking.value = true
  try {
    budgetPlan.value = await precheckScript(seriesId.value, {
      content: content.value,
      episode_number: targetNumber.value,
      episode_id: episodeId.value || null,
      segment_count: value,
    })
  } catch (err: any) {
    errorText.value = errText(err, '预检失败')
  } finally {
    splitChecking.value = false
  }
}

/** 按预览方案拆分保存，进入第一集项目解析页 */
async function onConfirmSplit() {
  const plan = budgetPlan.value
  if (!plan || !plan.ok || !plan.can_auto_split) return
  showBudgetModal.value = false
  submitting.value = true
  errorText.value = ''
  try {
    const result = await splitSubmitScript(seriesId.value, {
      content: content.value,
      episode_number: plan.start_episode_number,
      episode_id: episodeId.value || null,
      segment_count: splitCount.value,
      title: title.value.trim(),
      client_request_id: clientRequestId.value,
    })
    message.success(
      `已拆成 ${result.segment_count} 集（第 ${result.start_episode_number}–${result.end_episode_number} 集）并保存，进入第 ${result.start_episode_number} 集项目解析页`,
      { duration: 6000 },
    )
    void queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
    void queryClient.invalidateQueries({ queryKey: ['series-episodes'] })
    void queryClient.invalidateQueries({ queryKey: ['episode-analysis'] })
    const firstProjectId = result.episodes?.[0]?.project_id
    if (firstProjectId) {
      void router.push(`/project/${firstProjectId}/parse`)
    } else {
      void router.push({ name: 'series-episodes', params: { id: seriesId.value } })
    }
  } catch (err: any) {
    errorText.value = errText(err, '拆分保存失败')
  } finally {
    submitting.value = false
  }
}

onMounted(() => {
  void seriesQuery.refetch()
})
</script>

<template>
  <SeriesShell :series-id="seriesId" active="episodes">
    <header class="page-head">
      <div class="head-text">
        <h2 class="page-title">提交第 {{ displayNumber }} 集剧本</h2>
        <p class="sub">
          先校验优化剧本，再保存并解析；解析完成自动确认并进入本集项目资产页，同名公共素材会直接引用。
        </p>
      </div>
      <div class="head-actions">
        <n-button @click="router.push({ name: 'series-detail', params: { id: seriesId } })">
          取消
        </n-button>
        <n-button
          secondary
          :loading="normalizing"
          :disabled="!content.trim() || submitting"
          @click="onNormalize"
        >
          {{ normalizing ? '校验中…' : normalizeResult ? '查看校验结果' : '校验优化剧本' }}
        </n-button>
        <n-button type="primary" :disabled="!canSubmit" :loading="submitting" @click="onSubmit">
          保存并解析
        </n-button>
      </div>
    </header>

    <section v-if="flowState !== 'idle'" class="flow-card" :class="`is-${flowState}`">
      <ol class="flow-steps">
        <li
          v-for="(step, i) in FLOW_STEPS"
          :key="step.key"
          class="flow-step"
          :class="flowStepClass(i)"
        >
          <span class="step-dot">{{ i + 1 }}</span>
          <span class="step-label">{{ step.label }}</span>
        </li>
      </ol>
      <p v-if="flowState === 'failed'" class="flow-error">
        {{ flowError }}
        <button type="button" class="flow-link" @click="goProjectParse">去项目解析页</button>
      </p>
      <p v-else-if="flowState === 'done'" class="flow-ok">已完成，正在进入项目资产页…</p>
      <p v-else class="flow-hint">解析在后台执行，页面会自动刷新状态，请勿关闭。</p>
    </section>

    <n-spin :show="seriesQuery.isFetching.value">
      <div class="submit-main">
        <div class="field title-field">
          <label class="field-label" for="episode-title">剧本标题 <em>*</em></label>
          <n-input
            id="episode-title"
            v-model:value="title"
            placeholder="给本集剧本起个标题"
            maxlength="200"
            :status="titleError ? 'error' : undefined"
            @update:value="titleError = ''"
          />
          <p v-if="titleError" class="error-text">{{ titleError }}</p>
        </div>

        <div class="editor">
          <div class="editor-head">
            <label class="field-label" for="script-content">剧本正文 <em>*</em></label>
            <span class="counter" :class="{ over: charCount > MAX_CHARS }">
              {{ charCount }} / {{ MAX_CHARS }}
            </span>
          </div>
          <n-input
            id="script-content"
            v-model:value="content"
            type="textarea"
            placeholder="粘贴你写好的本集剧本。场景、对白、动作描写照原样贴入即可。"
            :autosize="{ minRows: 18, maxRows: 40 }"
            :maxlength="MAX_CHARS + 2000"
          />
        </div>

        <p v-if="errorText" class="error-text">{{ errorText }}</p>
      </div>
    </n-spin>

    <n-modal
      v-model:show="showBudgetModal"
      preset="card"
      title="本集正文超出模型输入预算"
      class="budget-modal"
      :style="{ maxWidth: '760px' }"
      :mask-closable="false"
    >
      <div v-if="budgetPlan" class="budget-body">
        <p class="budget-lead">
          正文约 <b>{{ budgetPlan.chars }}</b> 字，估算
          <b>{{ budgetPlan.estimated_tokens }}</b> token，超过当前模型输入预算
          <b>{{ budgetPlan.budget }}</b> token。整集直接分析会被模型拒绝，需要先拆分。
        </p>
        <p v-if="budgetPlan.message" class="budget-warn">{{ budgetPlan.message }}</p>
        <p v-for="b in budgetPlan.blockers" :key="b" class="budget-warn">{{ b }}</p>

        <div v-if="budgetPlan.segment_count > 1" class="budget-plan">
          <div class="budget-plan-head">
            <span class="budget-plan-title">
              拆分预览：第 {{ budgetPlan.start_episode_number }}–{{
                budgetPlan.end_episode_number
              }}
              集，共 {{ budgetPlan.segment_count }} 集
            </span>
            <label class="budget-count">
              <span>拆成</span>
              <n-input-number
                :value="splitCount ?? budgetPlan.segment_count"
                :min="2"
                :max="30"
                size="small"
                :loading="splitChecking"
                @update:value="onSplitCountChange"
              />
              <span>集</span>
            </label>
          </div>
          <ul class="budget-segments">
            <li v-for="seg in budgetPlan.segments" :key="seg.index">
              <span class="seg-no">{{ budgetPlan.start_episode_number + seg.index - 1 }}</span>
              <span class="seg-meta">
                {{ seg.chars }} 字 · {{ seg.estimated_tokens }} token
                <em v-if="seg.title_hint">「{{ seg.title_hint }}」</em>
              </span>
              <span class="seg-preview">{{ seg.preview }}…</span>
            </li>
          </ul>
          <p class="budget-hint">
            拆分只按段落/场次边界切开原文，不改写一个字；保存后仅第
            {{ budgetPlan.start_episode_number }} 集开始分析，其余集等前序确认后再分析。
          </p>
        </div>

        <p v-else class="budget-hint">
          当前正文无法自动拆分（没有可用的段落边界，或拆分后仍超预算）。请返回手动按剧情分集。
        </p>
      </div>

      <template #footer>
        <div class="budget-actions">
          <n-button @click="showBudgetModal = false">返回修改</n-button>
          <n-button :loading="submitting" @click="onSaveWithoutAnalysis">
            仅保存剧本
          </n-button>
          <n-button
            type="primary"
            :disabled="!budgetPlan?.can_auto_split || splitChecking"
            :loading="submitting"
            @click="onConfirmSplit"
          >
            拆分并保存
          </n-button>
        </div>
      </template>
    </n-modal>

    <ScriptCompareModal
      :show="compareVisible"
      :original-text="content"
      :result="normalizeResult"
      @update:show="(v: boolean) => (compareVisible = v)"
      @adopt="adoptNormalized"
      @keep="keepOriginal"
      @force="forceAdoptNormalized"
    />
  </SeriesShell>
</template>

<style scoped>
.page-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 22px;
  font-weight: 600;
  color: var(--text-primary);
}
.submit-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}
.flow-card {
  margin-bottom: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.flow-card.is-failed {
  border-color: var(--danger-line, var(--border-strong));
}
.flow-steps {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin: 0;
  padding: 0;
  list-style: none;
}
.flow-step {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 12px;
  color: var(--text-tertiary);
}
.step-dot {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border: 1px solid var(--border-subtle);
  border-radius: 50%;
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--text-tertiary);
}
.flow-step.is-done {
  color: var(--text-secondary);
}
.flow-step.is-done .step-dot {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}
.flow-step.is-current {
  color: var(--text-primary);
}
.flow-step.is-current .step-dot {
  border-color: var(--brand-primary);
  color: var(--brand-hover);
}
.flow-step.is-failed .step-dot {
  border-color: var(--state-danger, #e8463a);
  color: var(--state-danger, #e8463a);
}
.flow-hint,
.flow-ok,
.flow-error {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.6;
}
.flow-hint {
  color: var(--text-tertiary);
}
.flow-ok {
  color: var(--brand-hover);
}
.flow-error {
  color: var(--danger-text);
}
.flow-link {
  margin-left: var(--sp-2);
  padding: 0;
  border: none;
  background: none;
  font-size: 12px;
  color: var(--brand-hover);
  cursor: pointer;
  text-decoration: underline;
}
.title-field {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.editor-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-2);
}
.field-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.field-label em {
  font-style: normal;
  color: var(--danger-text);
}
.counter {
  font-family: var(--font-mono);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
}
.counter.over {
  color: var(--danger-text);
}
.error-text {
  margin: 0;
  font-size: 12px;
  color: var(--danger-text);
}
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin-bottom: var(--sp-5);
}
/* ---------------- 超预算拆分弹窗 ---------------- */
.budget-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.budget-lead {
  margin: 0;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.budget-lead b {
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}
.budget-warn {
  margin: 0;
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-md);
  background: var(--warning-bg, rgba(255, 170, 0, 0.12));
  font-size: 12px;
  line-height: 1.6;
  color: var(--warning-text, #b8741a);
}
.budget-plan {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.budget-plan-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.budget-plan-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.budget-count {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 12px;
  color: var(--text-secondary);
}
.budget-count :deep(.n-input-number) {
  width: 96px;
}
.budget-segments {
  margin: 0;
  padding: 0;
  list-style: none;
  max-height: 280px;
  overflow-y: auto;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
}
.budget-segments li {
  display: grid;
  grid-template-columns: 44px minmax(0, 1fr);
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  border-bottom: 1px solid var(--border-subtle);
}
.budget-segments li:last-child {
  border-bottom: none;
}
.seg-no {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--brand-hover);
}
.seg-meta {
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}
.seg-meta em {
  font-style: normal;
  color: var(--text-primary);
}
.seg-preview {
  grid-column: 2;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-tertiary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.budget-hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.budget-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.head-text {
  min-width: 0;
}
/* 正文编辑区很高（18 行起），主按钮固定在页头，长剧本粘贴后不必滚到底再保存 */
.head-actions {
  display: flex;
  gap: var(--sp-3);
  flex-shrink: 0;
}

@media (max-width: 768px) {
  .head-actions {
    width: 100%;
  }
  .head-actions :deep(.n-button) {
    flex: 1;
  }
}
</style>
