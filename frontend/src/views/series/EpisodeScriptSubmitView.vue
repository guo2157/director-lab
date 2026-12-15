<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NInput, NInputNumber, NModal, NSpin, useMessage } from 'naive-ui'
import { createEpisode, getSeries } from '@/api/series'
import {
  precheckScript,
  splitSubmitScript,
  startAnalysis,
  submitUserScript,
} from '@/api/seriesV3'
import type { ScriptPrecheckResult } from '@/types/seriesV3'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 提交本集剧本：必填只有「剧本正文」。
 * 集号自动取下一集（放在「更多设置」才可手改），标题选填。
 * 不显示续写方向 / 创作约束 / AI 生成要求 —— 剧本由用户创作，AI 只分析。
 *
 * 超预算处理：保存前先调只读预检；正文超出当前模型输入预算时弹窗让用户选择
 * 「预览并拆分保存 / 返回修改 / 仅保存不分析」，绝不静默截断或静默失败。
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
const productionNote = ref('')
const episodeNumber = ref<number | null>(null)
const showMore = ref(false)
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
const displayNumber = computed(
  () => episodeNumber.value ?? presetNumber.value ?? nextNumber.value,
)
const charCount = computed(() => content.value.length)
const MAX_CHARS = 50000
const canSubmit = computed(
  () => content.value.trim().length > 0 && charCount.value <= MAX_CHARS && !submitting.value,
)

/** 本次提交的目标集号：已存在剧集用它自己的集号，新集用表单值 */
const targetNumber = computed(() =>
  episodeId.value ? displayNumber.value : (episodeNumber.value ?? nextNumber.value),
)

/** 幂等键：同一次页面提交只生成一次，重试复用，避免重复建版本 */
const clientRequestId = ref(`web-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`)

function extractTitleSuggestion(text: string): string {
  const first = text.trim().split('\n')[0]?.trim() ?? ''
  if (!first || first.length > 40) return ''
  // 只从开场行里取「第 N 集 xxx」这类明确标题，不臆造
  const m = first.match(/^第\s*[0-9一二三四五六七八九十百]+\s*集[\s：:·\-]*(.+)$/)
  return m ? m[1].trim().slice(0, 60) : ''
}

function errText(err: any, fallback: string): string {
  return err?.response?.data?.message ?? err?.message ?? fallback
}

/** 保存本集并（可选）启动分析；分析启动失败要如实告知，不能假装已在分析 */
async function saveEpisode(options: { analyze: boolean }) {
  let targetEpisodeId = episodeId.value
  if (!targetEpisodeId) {
    const ep = await createEpisode(seriesId.value, {
      episode_number: targetNumber.value,
      title: title.value.trim() || null,
    })
    targetEpisodeId = ep.id
  }
  const result = await submitUserScript(seriesId.value, targetEpisodeId, {
    content: content.value,
    title: title.value.trim() || null,
    production_note: productionNote.value.trim() || null,
    client_request_id: clientRequestId.value,
  })

  let analysisError = ''
  if (options.analyze) {
    try {
      await startAnalysis(targetEpisodeId)
    } catch (err: any) {
      analysisError = errText(err, '分析启动失败')
    }
  }

  if (analysisError) {
    message.warning(
      `第 ${result.episode_number} 集剧本已保存，但分析未能启动：${analysisError}`,
      { duration: 8000 },
    )
  } else if (options.analyze) {
    message.success(`第 ${result.episode_number} 集剧本已保存，正在分析本集…`)
  } else {
    message.success(
      `第 ${result.episode_number} 集剧本已保存（版本 v${result.series_script_version}），未启动分析`,
    )
  }

  void queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
  void queryClient.invalidateQueries({ queryKey: ['series-episodes'] })
  void queryClient.invalidateQueries({ queryKey: ['episode-analysis'] })
  void router.push({
    name: 'series-episode',
    params: { id: seriesId.value, episodeId: targetEpisodeId },
    query: { tab: 'analysis' },
  })
}

async function onSubmit() {
  if (!canSubmit.value) return
  errorText.value = ''
  submitting.value = true
  try {
    // 先只读预检：超预算不写任何数据，交由用户决定
    const plan = await precheckScript(seriesId.value, {
      content: content.value,
      episode_number: targetNumber.value,
      episode_id: episodeId.value || null,
    })
    budgetPlan.value = plan
    // 超预算（needs_split）或方案不可行（!ok）都必须由用户决定，不能直接保存后分析
    if (plan.needs_split || !plan.ok) {
      splitCount.value = plan.segment_count > 1 ? plan.segment_count : null
      showBudgetModal.value = true
      return
    }
    await saveEpisode({ analyze: true })
  } catch (err: any) {
    errorText.value = errText(err, '保存失败')
  } finally {
    submitting.value = false
  }
}

/** 仅保存原文，不启动分析（正文超预算时的保守选项） */
async function onSaveWithoutAnalysis() {
  showBudgetModal.value = false
  submitting.value = true
  errorText.value = ''
  try {
    await saveEpisode({ analyze: false })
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

/** 按预览方案拆分保存，并只对第一集启动分析 */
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
      title: title.value.trim() || null,
      production_note: productionNote.value.trim() || null,
      client_request_id: clientRequestId.value,
    })
    let analysisError = ''
    try {
      await startAnalysis(result.first_episode_id)
    } catch (err: any) {
      analysisError = errText(err, '分析启动失败')
    }
    if (analysisError) {
      message.warning(
        `已拆成 ${result.segment_count} 集并保存，但第 ${result.start_episode_number} 集分析未能启动：${analysisError}`,
        { duration: 8000 },
      )
    } else {
      message.success(
        `已拆成 ${result.segment_count} 集（第 ${result.start_episode_number}–${result.end_episode_number} 集）并保存，正在分析第 ${result.start_episode_number} 集`,
        { duration: 6000 },
      )
    }
    void queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
    void queryClient.invalidateQueries({ queryKey: ['series-episodes'] })
    void queryClient.invalidateQueries({ queryKey: ['episode-analysis'] })
    void router.push({
      name: 'series-episode',
      params: { id: seriesId.value, episodeId: result.first_episode_id },
      query: { tab: 'analysis' },
    })
  } catch (err: any) {
    errorText.value = errText(err, '拆分保存失败')
  } finally {
    submitting.value = false
  }
}

function applyTitleSuggestion() {
  if (title.value.trim()) return
  const guess = extractTitleSuggestion(content.value)
  if (guess) title.value = guess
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
          原始剧本将作为本集依据保存。AI 只分析和整理制作资料，不会自动改写剧本。
        </p>
      </div>
      <div class="head-actions">
        <n-button @click="router.push({ name: 'series-detail', params: { id: seriesId } })">
          取消
        </n-button>
        <n-button type="primary" :disabled="!canSubmit" :loading="submitting" @click="onSubmit">
          保存剧本
        </n-button>
      </div>
    </header>

    <n-spin :show="seriesQuery.isFetching.value">
      <div class="submit-grid">
        <div class="submit-main">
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
          @blur="applyTitleSuggestion"
        />
        <p class="field-hint">
          正文只读保存为不可变版本；如需修改，提交新版本后旧版本仍可查。
        </p>
      </div>

      <div class="more">
        <button type="button" class="more-toggle" @click="showMore = !showMore">
          {{ showMore ? '收起更多设置' : '更多设置（集标题 / 集号 / 制作备注）' }}
        </button>
        <div v-if="showMore" class="more-body">
          <label class="field">
            <span class="field-label">集标题（选填）</span>
            <n-input v-model:value="title" placeholder="留空则显示「第 N 集」" maxlength="200" />
          </label>
          <label class="field">
            <span class="field-label">集号（默认 {{ nextNumber }}）</span>
            <n-input
              :value="String(episodeNumber ?? nextNumber)"
              @update:value="episodeNumber = Number($event) || null"
              placeholder="仅在特殊情况下手动调整"
            />
          </label>
          <label class="field">
            <span class="field-label">制作备注（选填）</span>
            <n-input
              v-model:value="productionNote"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 4 }"
              placeholder="只用于制作约束，不参与改写原始剧本"
              maxlength="4000"
            />
          </label>
        </div>
      </div>

      <p v-if="errorText" class="error-text">{{ errorText }}</p>
        </div>

        <aside class="submit-side">
          <section class="side-block">
            <h3 class="side-title">提交后会发生什么</h3>
            <ol class="side-steps">
              <li><b>原文只读保存</b>：生成一个不可变版本，旧版本始终可查。</li>
              <li><b>自动开始分析</b>：制作解析、剧情事实、世界观人物、资产匹配四路并行。</li>
              <li><b>你确认后才生效</b>：分析结果进入待审，不会自动写进正式剧情或资料。</li>
            </ol>
          </section>
          <section class="side-block">
            <h3 class="side-title">写作提示</h3>
            <p class="side-text">
              每集独立提交，不需要一次写完。前一集还在制作，也可以先提交下一集剧本。
              集号默认自动取下一集，标题可从开场「第 N 集 xxx」自动识别。
            </p>
          </section>
        </aside>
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
            仅保存不分析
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
.submit-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 280px;
  gap: var(--sp-6);
  align-items: start;
}
.submit-main {
  min-width: 0;
}
.submit-side {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.side-block {
  padding: var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.side-title {
  margin: 0 0 var(--sp-2);
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.side-steps {
  margin: 0;
  padding-left: var(--sp-4);
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.side-steps b {
  color: var(--text-primary);
  font-weight: 600;
}
.side-text {
  margin: 0;
  font-size: 12px;
  line-height: 1.65;
  color: var(--text-secondary);
}
.sub {
  margin: var(--sp-2) 0 var(--sp-5);
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-secondary);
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
.field-hint {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.more {
  margin-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
  padding-top: var(--sp-3);
}
.more-toggle {
  padding: 0;
  border: none;
  background: none;
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
}
.more-toggle:hover {
  color: var(--brand-hover);
}
.more-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  margin-top: var(--sp-3);
}
.field {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.error-text {
  margin: var(--sp-3) 0 0;
  font-size: 12px;
  color: var(--danger-text);
}
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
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

@media (max-width: 1100px) {
  .submit-grid {
    grid-template-columns: 1fr;
  }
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
