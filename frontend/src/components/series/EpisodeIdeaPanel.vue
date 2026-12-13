<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  NAlert,
  NButton,
  NEmpty,
  NInput,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
} from 'naive-ui'
import DirectionCards from '@/components/series/DirectionCards.vue'
import type { DirectionCard } from '@/types/series'

const props = defineProps<{
  mode: 'first' | 'next'
  prevSummary: {
    episode_number: number
    title: string | null
    synopsis: string | null
    summary: string
    open_threads: string[]
  } | null
  directions: DirectionCard[]
  openThreads: Array<{ id: string; title: string; status: string }>
  risks: string[]
  creating: boolean
  defaultIdea?: string
  defaultDirectionId?: string
}>()

const emit = defineEmits<{
  submit: [
    payload: {
      mode: 'ai' | 'manual'
      idea: string
      content: string
      title: string
      outlineFirst: boolean
      directionId: string | null
    },
  ]
}>()

const tab = ref<'ai' | 'manual'>('ai')
const idea = ref(props.defaultIdea ?? '')
const manualContent = ref('')
const title = ref('')
const outlineFirst = ref(false)
const directionId = ref<string | null>(props.defaultDirectionId ?? '')

watch(
  () => props.defaultIdea,
  (value) => {
    if (value && !idea.value) idea.value = value
  },
)

const isFirst = computed(() => props.mode === 'first')

function pickDirection(direction: DirectionCard) {
  directionId.value = direction.id
  const bits = [direction.logline, direction.core_conflict ? `核心冲突：${direction.core_conflict}` : '']
  idea.value = bits.filter(Boolean).join('\n')
}

function submit() {
  emit('submit', {
    mode: tab.value,
    idea: idea.value.trim(),
    content: manualContent.value,
    title: title.value.trim(),
    outlineFirst: outlineFirst.value,
    directionId: directionId.value || null,
  })
}

const canSubmit = computed(() => {
  if (tab.value === 'manual') return manualContent.value.trim().length > 0
  return true
})

const buttonLabel = computed(() => {
  if (tab.value === 'manual') return '保存并抽取事实'
  return outlineFirst.value ? '生成大纲' : '生成剧本'
})
</script>

<template>
  <div class="idea-panel">
    <section v-if="!isFirst && props.prevSummary" class="prev-block">
      <div class="prev-head">
        <span class="block-label">上一集结尾</span>
        <n-tag size="tiny">第 {{ props.prevSummary.episode_number }} 集</n-tag>
      </div>
      <p class="prev-summary">{{ props.prevSummary.summary || props.prevSummary.synopsis || '上一集没有留下总结' }}</p>
      <div v-if="props.prevSummary.open_threads?.length" class="thread-tags">
        <span class="block-label">留待回收</span>
        <n-tag v-for="thread in props.prevSummary.open_threads" :key="thread" size="tiny">{{ thread }}</n-tag>
      </div>
      <div v-else-if="props.openThreads.length" class="thread-tags">
        <span class="block-label">未回收伏笔</span>
        <n-tag v-for="thread in props.openThreads" :key="thread.id" size="tiny">{{ thread.title }}</n-tag>
      </div>
    </section>

    <section v-if="!isFirst" class="direction-block">
      <div class="block-head">
        <span class="block-label">上一集给出的方向</span>
        <span class="block-hint">点一下填进想法，可以改，也可以不用</span>
      </div>
      <DirectionCards
        v-if="props.directions.length"
        :directions="props.directions"
        action-label="用这个"
        @pick="pickDirection"
      />
      <n-empty v-else description="上一集还没有生成方向卡，可以直接写本集想法" />
    </section>

    <n-alert v-if="props.risks.length" type="warning" :bordered="false" class="risk-alert">
      <p v-for="risk in props.risks" :key="risk" class="risk-line">{{ risk }}</p>
    </n-alert>

    <n-tabs v-if="isFirst" v-model:value="tab" type="segment" animated>
      <n-tab-pane name="ai" tab="AI 起草" />
      <n-tab-pane name="manual" tab="自己写 / 粘贴" />
    </n-tabs>

    <template v-if="tab === 'ai'">
      <div class="field">
        <span class="field-label">本集想法（可留空）</span>
        <n-input
          v-model:value="idea"
          type="textarea"
          :autosize="{ minRows: 4, maxRows: 10 }"
          placeholder="这一集想发生什么？不写也可以，AI 会按设定和上一集结尾推进"
        />
      </div>
      <div class="field">
        <span class="field-label">本集标题（可选）</span>
        <n-input v-model:value="title" placeholder="留空则由 AI 生成" maxlength="200" />
      </div>
      <div class="switch-row">
        <div>
          <span class="field-label">先看大纲</span>
          <p class="block-hint">打开后先出大纲，你改完确认，再生成完整剧本</p>
        </div>
        <n-switch v-model:value="outlineFirst" />
      </div>
    </template>

    <template v-else>
      <div class="field">
        <span class="field-label">剧本正文</span>
        <n-input
          v-model:value="manualContent"
          type="textarea"
          :autosize="{ minRows: 12, maxRows: 24 }"
          placeholder="直接粘贴或手写本集剧本。保存后会抽取剧情事实，核对后才能确认。"
        />
      </div>
    </template>

    <n-button type="primary" size="large" block :loading="props.creating" :disabled="!canSubmit" @click="submit">
      {{ buttonLabel }}
    </n-button>
  </div>
</template>

<style scoped>
.idea-panel {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}
.prev-block,
.direction-block {
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--border-strong);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.prev-head,
.block-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}
.block-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.block-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.prev-summary {
  margin: 0 0 var(--sp-2);
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-primary);
  white-space: pre-wrap;
}
.thread-tags {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.risk-line {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.field-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-panel);
}
.switch-row p {
  margin: 2px 0 0;
}
.risk-alert {
  margin: 0;
}
</style>
