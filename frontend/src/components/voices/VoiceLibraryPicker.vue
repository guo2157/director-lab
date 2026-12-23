<script setup lang="ts">
/**
 * 系统音色库选择器（GET /api/voices/system）。
 *
 * v-model          → VoiceLibrary.id（提交 voice_library_id）
 * v-model:voice-code → VoiceLibrary.voice_code（提交 speaker）
 *
 * 数字人口播 / 口播音频生成要求两个值都拿到（见 backend/app/mv/api.py
 * `_generate_digital_audio`）；只给了 voice_code 时按它回填 id，避免
 * 「有 speaker 没 id」导致生成按钮永远禁用。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { NSelect } from 'naive-ui'
import { listSystemVoices } from '@/api/audio'
import type { SystemVoice } from '@/types/audio'

const props = withDefaults(defineProps<{
  modelValue: string | null
  voiceCode?: string | null
  compact?: boolean
  disabled?: boolean
  placeholder?: string
}>(), {
  voiceCode: null,
  compact: false,
  disabled: false,
  placeholder: '选择音色',
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: string | null): void
  (e: 'update:voiceCode', value: string | null): void
}>()

const voices = ref<SystemVoice[]>([])
const loading = ref(false)
const loadError = ref('')

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const res = await listSystemVoices({ enabled: true })
    voices.value = res.items ?? []
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : '音色库加载失败'
  } finally {
    loading.value = false
  }
}

const options = computed(() =>
  voices.value.map((v) => ({
    label: `${v.name}（${v.gender_presentation === 'male' ? '男' : '女'}）`,
    value: v.id,
  })),
)

function onSelect(id: string | null): void {
  emit('update:modelValue', id)
  const picked = voices.value.find((v) => v.id === id)
  emit('update:voiceCode', picked ? picked.voice_code : null)
}

watch([voices, () => props.voiceCode, () => props.modelValue], () => {
  if (props.modelValue || !props.voiceCode || !voices.value.length) return
  const hit = voices.value.find((v) => v.voice_code === props.voiceCode)
  if (hit) {
    emit('update:modelValue', hit.id)
    emit('update:voiceCode', hit.voice_code)
  }
})

onMounted(() => void load())
</script>

<template>
  <div class="voice-library-picker" :class="{ compact }">
    <NSelect
      :value="modelValue"
      :options="options"
      :loading="loading"
      :disabled="disabled"
      :size="compact ? 'small' : 'medium'"
      :placeholder="loadError || placeholder"
      filterable
      clearable
      aria-label="选择音色"
      @update:value="onSelect"
    />
  </div>
</template>

<style scoped>
.voice-library-picker {
  width: 100%;
}
</style>
