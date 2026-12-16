<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NInputNumber, NModal, useMessage } from 'naive-ui'
import { getSeries } from '@/api/series'
import { updateSeriesTargets } from '@/api/seriesV3'
import type { SeriesTargetsPayload } from '@/types/seriesV3'

const props = defineProps<{ show: boolean; seriesId: string }>()
const emit = defineEmits<{ (e: 'update:show', value: boolean): void }>()

const message = useMessage()
const queryClient = useQueryClient()
const visible = computed({
  get: () => props.show,
  set: (value: boolean) => emit('update:show', value),
})

const seriesQuery = useQuery({
  queryKey: ['series-targets', computed(() => props.seriesId)],
  queryFn: () => getSeries(props.seriesId),
  enabled: computed(() => props.show && Boolean(props.seriesId)),
})

const targetSeconds = ref(120)
const targetShotsMin = ref(20)
const targetShotsMax = ref(30)
const targetConcurrency = ref<number | null>(null)
const savingTargets = ref(false)

watch(
  [() => props.show, () => seriesQuery.data.value],
  ([show, s]) => {
    if (!show || !s) return
    targetSeconds.value = s.target_episode_seconds ?? 120
    targetShotsMin.value = s.target_shots_min ?? 20
    targetShotsMax.value = s.target_shots_max ?? 30
    targetConcurrency.value = s.gen_concurrency ?? null
  },
  { immediate: true },
)

async function saveTargets() {
  if (targetShotsMin.value > targetShotsMax.value) {
    message.warning('最少镜头数不能大于最多镜头数')
    return
  }
  savingTargets.value = true
  try {
    const payload: SeriesTargetsPayload = {
      target_episode_seconds: targetSeconds.value,
      target_shots_min: targetShotsMin.value,
      target_shots_max: targetShotsMax.value,
    }
    if (targetConcurrency.value != null) payload.gen_concurrency = targetConcurrency.value
    await updateSeriesTargets(props.seriesId, payload)
    message.success('系列目标值已保存')
    await queryClient.invalidateQueries({ queryKey: ['series-targets', props.seriesId] })
    visible.value = false
  } catch (e) {
    message.error(e instanceof Error ? e.message : '保存失败')
  } finally {
    savingTargets.value = false
  }
}
</script>

<template>
  <n-modal
    v-model:show="visible"
    preset="card"
    title="系列目标值"
    :style="{ width: '520px', maxWidth: 'calc(100vw - 32px)' }"
  >
    <p class="muted">
      用于预估时长/镜头数检查与生成提示词；默认每集约 120 秒、20–30 个镜头。
    </p>
    <div class="targets-grid">
      <label class="field-label" for="target-seconds">每集目标时长（秒）</label>
      <n-input-number id="target-seconds" v-model:value="targetSeconds" :min="15" :max="1200" />
      <label class="field-label" for="target-min">最少镜头数</label>
      <n-input-number id="target-min" v-model:value="targetShotsMin" :min="1" :max="500" />
      <label class="field-label" for="target-max">最多镜头数</label>
      <n-input-number id="target-max" v-model:value="targetShotsMax" :min="1" :max="500" />
      <label class="field-label" for="target-conc">文本任务并发（留空用全局）</label>
      <n-input-number id="target-conc" v-model:value="targetConcurrency" :min="1" :max="10" clearable />
    </div>
    <template #footer>
      <div class="modal-actions">
        <n-button @click="visible = false">取消</n-button>
        <n-button type="primary" :loading="savingTargets" @click="saveTargets">
          保存目标值
        </n-button>
      </div>
    </template>
  </n-modal>
</template>

<style scoped>
.muted {
  margin: 0 0 var(--sp-3);
  font-size: 12px;
  color: var(--text-tertiary);
}
.targets-grid {
  display: grid;
  grid-template-columns: 180px minmax(0, 1fr);
  gap: var(--sp-2) var(--sp-3);
  align-items: center;
}
.field-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}
@media (max-width: 768px) {
  .targets-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
