<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { NAlert, NButton, NInput, NSpin } from 'naive-ui'
import { listVoiceLibrary, voiceGenderLabel, voiceSourceLabel, type VoiceLibraryItem } from '@/api/voiceLibrary'
import VoicePreviewControls from './VoicePreviewControls.vue'

const props = withDefaults(defineProps<{
  modelValue: string | null
  voiceCode?: string | null
  h3Hint?: boolean
  compact?: boolean
}>(), {
  voiceCode: null,
  h3Hint: false,
  compact: false,
})

const emit = defineEmits<{
  'update:modelValue': [value: string | null]
  'update:voiceCode': [value: string | null]
  change: [voice: VoiceLibraryItem | null]
}>()

const router = useRouter()
const keyword = ref('')
const query = useQuery({ queryKey: ['voice-library'], queryFn: listVoiceLibrary })
const items = computed(() => {
  const text = keyword.value.trim().toLowerCase()
  return (query.data.value?.items ?? []).filter((voice) => {
    if (voice.enabled === false || voice.status === 'disabled') return false
    if (voice.available === false && voice.id !== props.modelValue) return false
    return !text || `${voice.name} ${voice.language ?? ''} ${voice.style ?? ''}`.toLowerCase().includes(text)
  })
})

function select(voice: VoiceLibraryItem) {
  if (voice.available === false) return
  emit('update:modelValue', voice.id)
  emit('update:voiceCode', voice.voice_code ?? voice.speaker_id ?? null)
  emit('change', voice)
}
</script>

<template>
  <div class="voice-picker" :class="{ 'is-compact': compact }">
    <p v-if="h3Hint" class="h3-note">音色偏好，实际使用 H3 原生音轨</p>
    <div class="picker-tools">
      <NInput v-model:value="keyword" size="small" clearable placeholder="搜索名称、语言或风格" />
      <NButton size="small" quaternary @click="router.push('/voices')">管理音色库</NButton>
    </div>
    <NSpin :show="query.isLoading.value">
      <NAlert v-if="query.isError.value" type="error" :show-icon="false">
        {{ query.error.value?.message || '音色库加载失败' }}
        <NButton size="tiny" text @click="query.refetch()">重试</NButton>
      </NAlert>
      <div v-else-if="items.length" class="voice-options">
        <div
          v-for="voice in items"
          :key="voice.id"
          class="voice-option"
          :class="{ active: modelValue === voice.id, unavailable: voice.available === false }"
          role="button"
          tabindex="0"
          @click="select(voice)"
          @keydown.enter.prevent="select(voice)"
          @keydown.space.prevent="select(voice)"
        >
          <div class="voice-option-main">
            <div class="voice-option-title">
              <strong>{{ voice.name }}</strong>
              <span>{{ voiceSourceLabel(voice.source) }}</span>
            </div>
            <p>{{ voiceGenderLabel(voice) }} · {{ voice.language || '未标注语言' }}<template v-if="voice.style"> · {{ voice.style }}</template></p>
          </div>
          <div class="voice-option-preview" @click.stop @keydown.stop>
            <VoicePreviewControls :voice="voice" :disabled="voice.available === false" />
          </div>
        </div>
      </div>
      <div v-else class="picker-empty">
        {{ keyword ? '没有匹配的已启用音色' : '暂无已启用音色，请先前往音色库创建' }}
      </div>
    </NSpin>
  </div>
</template>

<style scoped>
.voice-picker { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.h3-note { margin: 0; font-size: 12px; line-height: 1.5; color: var(--text-tertiary); }
.picker-tools { display: flex; align-items: center; gap: 8px; }
.picker-tools :deep(.n-input) { flex: 1; }
.voice-options { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; max-height: 410px; overflow-y: auto; padding: 1px; }
.voice-option { min-width: 0; padding: 10px; border: 1px solid var(--border-subtle); border-radius: var(--radius-md); background: var(--bg-panel); cursor: pointer; }
.voice-option:hover { border-color: var(--brand-line); }
.voice-option.active { border-color: var(--brand-primary); background: var(--brand-soft); box-shadow: 0 0 0 1px var(--brand-primary); }
.voice-option.unavailable { opacity: .55; cursor: not-allowed; }
.voice-option:focus-visible { outline: none; box-shadow: var(--focus-ring); }
.voice-option-title { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.voice-option-title strong { overflow: hidden; font-size: 13px; text-overflow: ellipsis; white-space: nowrap; }
.voice-option-title span { flex: none; font-size: 10px; color: var(--brand-primary); }
.voice-option-main p { margin: 4px 0 0; overflow: hidden; font-size: 11px; color: var(--text-tertiary); text-overflow: ellipsis; white-space: nowrap; }
.voice-option-preview { margin-top: 8px; }
.is-compact .voice-options { grid-template-columns: 1fr; max-height: 280px; }
.picker-empty { padding: 28px 12px; border: 1px dashed var(--border-subtle); border-radius: var(--radius-md); font-size: 12px; text-align: center; color: var(--text-tertiary); }
@media (max-width: 560px) { .voice-options { grid-template-columns: 1fr; } }
</style>
