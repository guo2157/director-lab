<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NInput, NSpin, useMessage } from 'naive-ui'
import { createEpisode, getSeries } from '@/api/series'
import { submitUserScript, startAnalysis } from '@/api/seriesV3'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 提交本集剧本：必填只有「剧本正文」。
 * 集号自动取下一集（放在「更多设置」才可手改），标题选填。
 * 不显示续写方向 / 创作约束 / AI 生成要求 —— 剧本由用户创作，AI 只分析。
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

/** 幂等键：同一次页面提交只生成一次，重试复用，避免重复建版本 */
const clientRequestId = ref(`web-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`)

function extractTitleSuggestion(text: string): string {
  const first = text.trim().split('\n')[0]?.trim() ?? ''
  if (!first || first.length > 40) return ''
  // 只从开场行里取「第 N 集 xxx」这类明确标题，不臆造
  const m = first.match(/^第\s*[0-9一二三四五六七八九十百]+\s*集[\s：:·\-]*(.+)$/)
  return m ? m[1].trim().slice(0, 60) : ''
}

async function onSubmit() {
  if (!canSubmit.value) return
  errorText.value = ''
  submitting.value = true
  try {
    let targetEpisodeId = episodeId.value
    if (!targetEpisodeId) {
      const ep = await createEpisode(seriesId.value, {
        episode_number: episodeNumber.value ?? nextNumber.value,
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
    // 保存成功后直接启动本集分析：用户粘贴剧本的下一步就是等结果，不再多一次点击
    let analysisStarted = false
    try {
      await startAnalysis(targetEpisodeId)
      analysisStarted = true
    } catch {
      // 分析启动失败不阻断跳转，工作台会展示「分析本集 / 重试」入口
    }
    message.success(
      analysisStarted
        ? `第 ${result.episode_number} 集剧本已保存，正在分析本集…`
        : `第 ${result.episode_number} 集剧本已保存（版本 v${result.series_script_version}）`,
    )
    void queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
    void queryClient.invalidateQueries({ queryKey: ['series-episodes'] })
    void queryClient.invalidateQueries({ queryKey: ['episode-analysis'] })
    void router.push({
      name: 'series-episode',
      params: { id: seriesId.value, episodeId: targetEpisodeId },
      query: { tab: 'analysis' },
    })
  } catch (err: any) {
    errorText.value = err?.message ?? '保存失败'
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
