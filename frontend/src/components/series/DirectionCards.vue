<script setup lang="ts">
import { NButton, NTag } from 'naive-ui'
import type { DirectionCard } from '@/types/series'

const props = withDefaults(
  defineProps<{
    directions: DirectionCard[]
    actionLabel?: string
    disabled?: boolean
  }>(),
  { actionLabel: '选这个', disabled: false },
)

const emit = defineEmits<{ pick: [direction: DirectionCard] }>()
</script>

<template>
  <div v-if="props.directions.length" class="direction-grid">
    <article v-for="direction in props.directions" :key="direction.id" class="direction-card">
      <div class="direction-head">
        <span class="direction-id">{{ direction.id }}</span>
        <n-tag v-if="direction.risk" size="tiny" type="warning">有风险</n-tag>
      </div>
      <p class="direction-logline">{{ direction.logline || direction.title || '未命名方向' }}</p>
      <p v-if="direction.core_conflict" class="direction-meta">冲突：{{ direction.core_conflict }}</p>
      <p v-if="direction.pitch" class="direction-meta">{{ direction.pitch }}</p>
      <p v-if="direction.protagonist?.name" class="direction-meta">
        主角：{{ direction.protagonist.name }}<span v-if="direction.protagonist.identity"> · {{ direction.protagonist.identity }}</span>
      </p>
      <div v-if="direction.tone_tags?.length" class="direction-tags">
        <n-tag v-for="tag in direction.tone_tags" :key="tag" size="tiny">{{ tag }}</n-tag>
      </div>
      <p v-if="direction.risk" class="direction-risk">{{ direction.risk }}</p>
      <n-button size="small" secondary :disabled="props.disabled" @click="emit('pick', direction)">
        {{ props.actionLabel }}
      </n-button>
    </article>
  </div>
</template>

<style scoped>
.direction-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: var(--sp-2);
}
.direction-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--accent-amber);
  border-radius: var(--radius);
  background: var(--bg-panel);
}
.direction-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
}
.direction-id {
  font-family: var(--font-mono);
  font-size: 10px;
  color: var(--text-tertiary);
}
.direction-logline {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  line-height: 1.55;
  color: var(--text-primary);
}
.direction-meta {
  margin: 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
}
.direction-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.direction-risk {
  margin: 0;
  font-size: 12px;
  color: var(--accent-amber);
}
</style>
