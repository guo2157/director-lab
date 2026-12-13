<script setup lang="ts">
import { computed, ref } from 'vue'
import { NButton, NCard, NInput, NSkeleton, NTag } from 'naive-ui'
import DirectionCards from '@/components/series/DirectionCards.vue'
import type { DirectorSummary, DirectionCard, SeriesEpisode } from '@/types/series'

const props = defineProps<{
  episode: SeriesEpisode
  summary: DirectorSummary | null
  loadingSummary: boolean
  planning: boolean
}>()

const emit = defineEmits<{
  continue: [payload: { directionId: string | null; idea: string }]
  produce: []
  revise: []
}>()

const idea = ref('')
const selectedDirectionId = ref<string | null>(null)

const directions = computed(() => props.summary?.directions ?? [])
const nextNumber = computed(() => props.episode.episode_number + 1)
const summaryReady = computed(() => props.summary?.status === 'ready')
const summaryFailed = computed(() => props.summary?.status === 'failed')

function pickDirection(direction: DirectionCard) {
  selectedDirectionId.value = direction.id
  const bits = [direction.title, direction.pitch].filter(Boolean)
  idea.value = bits.join('：')
}

function submitContinue() {
  emit('continue', {
    directionId: selectedDirectionId.value,
    idea: idea.value.trim(),
  })
}
</script>

<template>
  <div class="confirmed-panel">
    <n-card size="small" title="导演总结" class="summary-card">
      <div v-if="props.loadingSummary || props.summary?.status === 'pending'" class="skeleton-block">
        <n-skeleton text :repeat="3" />
        <n-skeleton text style="width: 60%" />
      </div>
      <template v-else>
        <p v-if="summaryFailed" class="failed-hint">
          总结生成失败（{{ props.summary?.error_code || '未知原因' }}），不影响已经确认的剧本。
        </p>
        <p class="summary-text">{{ props.summary?.summary || '暂无总结' }}</p>
        <div v-if="props.summary?.character_changes?.length" class="sub-block">
          <span class="block-label">人物变化</span>
          <ul class="plain-list">
            <li v-for="item in props.summary.character_changes" :key="item">{{ item }}</li>
          </ul>
        </div>
        <div v-if="props.summary?.open_threads?.length" class="sub-block">
          <span class="block-label">留下的悬念</span>
          <ul class="plain-list">
            <li v-for="item in props.summary.open_threads" :key="item">{{ item }}</li>
          </ul>
        </div>
      </template>
    </n-card>

    <section class="next-block">
      <div class="block-head">
        <span class="block-label">下一集方向</span>
        <span class="block-hint">选一个方向，或自己写；不会自动生成下一集</span>
      </div>
      <DirectionCards
        v-if="directions.length"
        :directions="directions"
        action-label="用这个"
        :disabled="props.planning"
        @pick="pickDirection"
      />
      <p v-else-if="!props.loadingSummary" class="hint">暂无方向卡，可以直接写下一集的想法。</p>
      <n-input
        v-model:value="idea"
        type="textarea"
        :autosize="{ minRows: 3, maxRows: 7 }"
        placeholder="下一集想写什么？可以留空，由 AI 按未解悬念推进"
      />
      <div class="actions">
        <n-button type="primary" size="large" :loading="props.planning" @click="submitContinue">
          续写第 {{ nextNumber }} 集
        </n-button>
        <n-button size="large" :disabled="!props.episode.project_id" @click="emit('produce')">
          进入第 {{ props.episode.episode_number }} 集制作
        </n-button>
        <n-button size="large" quaternary @click="emit('revise')">修订本集</n-button>
      </div>
      <p v-if="!props.episode.project_id" class="hint">
        生产项目会在剧本确认后自动创建；如果还没绑定，点上方「续写」或刷新页面后重试。
      </p>
    </section>
  </div>
</template>

<style scoped>
.confirmed-panel {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}
.summary-text {
  margin: 0 0 var(--sp-2);
  font-size: 13px;
  line-height: 1.75;
  color: var(--text-primary);
  white-space: pre-wrap;
}
.skeleton-block {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.failed-hint {
  margin: 0 0 var(--sp-2);
  font-size: 12px;
  color: var(--accent-amber);
}
.sub-block {
  margin-top: var(--sp-2);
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
.plain-list {
  margin: 4px 0 0;
  padding-left: 18px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.next-block {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  padding: var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--brand-primary);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.block-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
}
.actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
</style>
