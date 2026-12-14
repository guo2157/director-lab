<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NInput, NSpin, useMessage } from 'naive-ui'
import { createEpisode, getSeries } from '@/api/series'
import { submitUserScript } from '@/api/seriesV3'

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
const episodeId = computed(() => (route.params.episodeId ? String(route.params.episodeId) : ''))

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
    message.success(`第 ${result.episode_number} 集剧本已保存（版本 v${result.series_script_version}）`)
    void queryClient.invalidateQueries({ queryKey: ['series-workspace'] })
    void queryClient.invalidateQueries({ queryKey: ['series-episodes'] })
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
  <div class="submit-page">
    <header class="page-head">
      <n-button text size="tiny" class="back-link" @click="router.push({ name: 'series-detail', params: { id: seriesId } })">
        ← 返回系列
      </n-button>
      <h1>提交第 {{ episodeNumber ?? nextNumber }} 集剧本</h1>
      <p class="sub">
        {{ seriesQuery.data.value?.name ?? '' }} ·
        原始剧本将作为本集依据保存。AI 只分析和整理制作资料，不会自动改写剧本。
      </p>
    </header>

    <n-spin :show="seriesQuery.isFetching.value">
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

      <div class="actions">
        <n-button @click="router.push({ name: 'series-detail', params: { id: seriesId } })">
          取消
        </n-button>
        <n-button type="primary" :disabled="!canSubmit" :loading="submitting" @click="onSubmit">
          保存剧本
        </n-button>
      </div>
    </n-spin>
  </div>
</template>

<style scoped>
.submit-page {
  max-width: 900px;
  margin: 0 auto;
  padding: var(--sp-6) var(--sp-8) var(--sp-16);
}
.back-link {
  margin-bottom: var(--sp-2);
  color: var(--text-tertiary);
}
.back-link:hover {
  color: var(--brand-hover);
}
.page-head h1 {
  margin: 0;
  font-family: var(--font-display);
  font-size: 26px;
  font-weight: 600;
  color: var(--text-primary);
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
.actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-3);
  margin-top: var(--sp-5);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}

@media (max-width: 768px) {
  .submit-page {
    padding: var(--sp-4) var(--sp-4) var(--sp-12);
  }
  .actions {
    flex-direction: column-reverse;
  }
  .actions :deep(.n-button) {
    width: 100%;
  }
}
</style>
