<script setup lang="ts">
import { computed, ref, watch, onBeforeUnmount } from 'vue'
import { useQuery, useMutation, useQueryClient } from '@tanstack/vue-query'
import { NButton, NDrawer, NDrawerContent, NInput, NSelect, NSpin, NTag, useMessage } from 'naive-ui'
import { createCharacterVoice, listCharacterVoices } from '@/api/audio'
import { listVoiceLibrary, voiceGenderLabel, voiceSourceLabel, type VoiceLibraryItem } from '@/api/voiceLibrary'
import type { VoiceProfile } from '@/types/audio'
import VoiceLibraryPicker from '@/components/voices/VoiceLibraryPicker.vue'
import VoicePreviewControls from '@/components/voices/VoicePreviewControls.vue'

const props = defineProps<{
  show: boolean
  characterId: string | null
  characterName?: string
}>()
const emit = defineEmits<{ (e: 'update:show', v: boolean): void }>()
const message = useMessage()
const queryClient = useQueryClient()
const visible = computed({ get: () => props.show, set: (value: boolean) => emit('update:show', value) })
const voicesQuery = useQuery({
  queryKey: computed(() => ['character-voices', props.characterId]),
  queryFn: () => listCharacterVoices(props.characterId as string),
  enabled: computed(() => visible.value && !!props.characterId),
})
const libraryQuery = useQuery({
  queryKey: ['voice-library'],
  queryFn: listVoiceLibrary,
  enabled: computed(() => visible.value),
})
const current = computed<VoiceProfile | null>(() => (voicesQuery.data.value?.voices ?? [])[0] ?? null)
const hasVoice = computed(() => !!current.value)
const libraryItems = computed(() => libraryQuery.data.value?.items ?? [])
const currentLibraryVoice = computed(() => {
  const profile = current.value as (VoiceProfile & { voice_library_id?: string }) | null
  if (!profile) return null
  return libraryItems.value.find((item) => item.id === profile.voice_library_id)
    ?? libraryItems.value.find((item) => item.voice_code === profile.voice_id || item.speaker_id === profile.voice_id)
    ?? null
})
const currentVoiceName = computed(() => currentLibraryVoice.value?.name || current.value?.voice_name || current.value?.voice_id || '')
const heroInitial = computed(() => (props.characterName || currentVoiceName.value || '音').trim().slice(0, 1))
const formLibraryId = ref<string | null>(null)
const formSpeaker = ref<string | null>(null)
const formInstruct = ref('')
const formLanguage = ref('Chinese')
const LANGUAGE_OPTIONS = [
  { label: '中文', value: 'Chinese' },
  { label: '英文', value: 'English' },
]
function languageLabel(value?: string | null) {
  const raw = (value ?? '').trim()
  if (!raw) return '未设置语言'
  // 带口音修饰的原文（中文（京腔）等）直接展示；纯枚举码/中文别名统一成中文标签
  if (raw.includes('（') || raw.includes('(')) return raw
  const aliases: Record<string, string> = {
    Chinese: '中文', 中文: '中文', English: '英文', 英文: '英文',
    Japanese: '日语', 日语: '日语', Korean: '韩语', 韩语: '韩语',
  }
  return aliases[raw] ?? raw
}

watch([current, libraryItems], () => {
  const selected = currentLibraryVoice.value
  formLibraryId.value = selected?.id ?? null
  formSpeaker.value = selected?.voice_code ?? selected?.speaker_id ?? (current.value?.mode === 'voice_design' ? null : current.value?.voice_id ?? null)
  formInstruct.value = current.value?.default_instruct ?? ''
  formLanguage.value = current.value?.language === 'English' ? 'English' : 'Chinese'
}, { immediate: true })

function selectVoice(voice: VoiceLibraryItem | null) {
  formLibraryId.value = voice?.id ?? null
  formSpeaker.value = voice?.voice_code ?? voice?.speaker_id ?? null
}
const saveMutation = useMutation({
  mutationFn: () => createCharacterVoice(props.characterId as string, {
    voice_id: formSpeaker.value as string,
    voice_library_id: formLibraryId.value as string,
    voice_code: formSpeaker.value as string,
    default_instruct: formInstruct.value,
    language: formLanguage.value,
  }),
  onSuccess: () => {
    message.success(hasVoice.value ? '音色已更新（覆盖原配置）' : '音色已设置')
    queryClient.invalidateQueries({ queryKey: ['character-voices', props.characterId] })
  },
  onError: (error: Error) => message.error(`保存失败：${error.message}`),
})

// BGM 提示词（沿用角色配置接口）
const bgmPrompt = ref('')
const bgmInstruct = ref('')
const bgmSeed = ref<number | null>(null)
const bgmSize = ref(100)
const bgmSaving = ref(false)
watch(current, (voice) => {
  bgmPrompt.value = voice?.bgm_prompt ?? ''
  bgmInstruct.value = voice?.bgm_instruct ?? ''
  bgmSeed.value = voice?.bgm_seed ?? null
  bgmSize.value = voice?.bgm_size ?? 100
}, { immediate: true })
async function saveBgm() {
  if (!props.characterId) return
  bgmSaving.value = true
  try {
    await createCharacterVoice(props.characterId, {
      voice_id: formSpeaker.value || current.value?.voice_id || '',
      voice_library_id: formLibraryId.value || undefined,
      voice_code: formSpeaker.value || undefined,
      default_instruct: formInstruct.value,
      language: formLanguage.value,
      bgm_prompt: bgmPrompt.value.trim() || undefined,
      bgm_instruct: bgmInstruct.value.trim() || undefined,
      bgm_seed: bgmSeed.value,
      bgm_size: bgmSize.value,
    })
    message.success('BGM 偏好已保存')
    queryClient.invalidateQueries({ queryKey: ['character-voices', props.characterId] })
  } catch (error) {
    message.error(`保存失败：${(error as Error).message}`)
  } finally {
    bgmSaving.value = false
  }
}
function onSizeInput(event: Event) {
  bgmSize.value = Math.min(100, Math.max(0, Number((event.target as HTMLInputElement).value) || 0))
}
const cacheMap = ref<Record<string, string>>({})
function onDialogClosed() {
  for (const url of Object.values(cacheMap.value)) {
    if (url.startsWith('blob:')) URL.revokeObjectURL(url)
  }
  cacheMap.value = {}
}
onBeforeUnmount(() => {
  for (const url of Object.values(cacheMap.value)) {
    if (url.startsWith('blob:')) URL.revokeObjectURL(url)
  }
})
</script>

<template>
  <NDrawer v-model:show="visible" :width="700" placement="right" @after-leave="onDialogClosed">
    <NDrawerContent closable :native-scrollbar="false">
      <template #header><span class="drawer-title">角色配音 · 全局音色</span></template>
      <div class="vc-drawer">
        <div class="current-hero">
          <span class="hero-avatar">{{ heroInitial }}</span>
          <div class="hero-info">
            <div class="hero-role">{{ characterName || '当前角色' }}</div>
            <template v-if="hasVoice">
              <div class="hero-voice-line">
                <span class="hero-voice-name">{{ currentVoiceName }}</span>
                <NTag v-if="currentLibraryVoice" size="small" :bordered="false">{{ voiceSourceLabel(currentLibraryVoice.source) }}</NTag>
              </div>
              <div v-if="currentLibraryVoice" class="hero-voice-meta">
                {{ voiceGenderLabel(currentLibraryVoice) }} · {{ languageLabel(currentLibraryVoice.language || current?.language) }}
                <template v-if="currentLibraryVoice.style"> · {{ currentLibraryVoice.style }}</template>
              </div>
              <p v-if="current?.default_instruct" class="hero-instruct">“{{ current.default_instruct }}”</p>
            </template>
            <div v-else class="hero-empty">尚未配置音色，从下方全局音色库选择。</div>
          </div>
          <VoicePreviewControls v-if="currentLibraryVoice" :voice="currentLibraryVoice" button-label="试听" />
        </div>

        <section class="vc-section">
          <h3 class="vc-title">选择全局音色 <span class="vc-tip">单条配置 · 保存即覆盖</span></h3>
          <NSpin :show="voicesQuery.isLoading.value || libraryQuery.isLoading.value">
            <VoiceLibraryPicker
              v-model="formLibraryId"
              :voice-code="formSpeaker"
              h3-hint
              @change="selectVoice"
            />
          </NSpin>
        </section>

        <section class="vc-section">
          <h3 class="vc-title">情绪指令 <span class="vc-tip">实际作用于配音工作流</span></h3>
          <NInput v-model:value="formInstruct" type="textarea" placeholder="用自然语言描述情绪 / 语气，例如：温柔地、开心地、压低声音" :autosize="{ minRows: 2, maxRows: 4 }" />
        </section>

        <section class="vc-section">
          <h3 class="vc-title">配音语言</h3>
          <NSelect v-model:value="formLanguage" :options="LANGUAGE_OPTIONS" style="width: 200px" />
        </section>

        <section class="vc-section">
          <h3 class="vc-title">BGM 氛围提示 <span class="vc-tip">选填 · 解说 BGM 氛围偏好的数据来源</span></h3>
          <p class="bgm-help">为角色关联配乐氛围，后续在「解说 BGM」中可读取此偏好。</p>
          <NInput v-model:value="bgmPrompt" type="textarea" placeholder="氛围 / 风格描述，例如：dark cinematic ambient, slow tension build" :autosize="{ minRows: 2, maxRows: 3 }" class="bgm-field" />
          <NInput v-model:value="bgmInstruct" type="textarea" placeholder="乐器 / 情绪指令，例如：fading out smoothly at the end" :autosize="{ minRows: 2, maxRows: 3 }" class="bgm-field" />
          <div class="bgm-params">
            <input v-model.number="bgmSeed" class="bgm-seed" type="number" placeholder="Seed（留空随机）" />
            <div class="bgm-size-row"><label>人声音量占比 {{ bgmSize }}%</label><input type="range" min="0" max="100" :value="bgmSize" style="flex: 1" @input="onSizeInput" /></div>
          </div>
          <NButton secondary size="small" :loading="bgmSaving" @click="saveBgm">保存 BGM 偏好</NButton>
        </section>

        <div class="vc-actions">
          <NButton type="primary" block :loading="saveMutation.isPending.value" :disabled="!formLibraryId || !formSpeaker" @click="saveMutation.mutate()">
            {{ hasVoice ? '更新配音（覆盖原配置）' : '保存配音' }}
          </NButton>
        </div>
      </div>
    </NDrawerContent>
  </NDrawer>
</template>

<style scoped>
.drawer-title { font-family: var(--font-display); font-size: 16px; font-weight: 600; }
.vc-drawer { display: flex; flex-direction: column; gap: 20px; padding: 16px; }
.current-hero { display: flex; align-items: flex-start; gap: 12px; padding: 14px; border-radius: var(--radius-lg); background: linear-gradient(135deg, var(--brand-soft) 0%, var(--bg-sunken) 100%); border: 1px solid var(--border-subtle); }
.hero-avatar { flex: none; width: 42px; height: 42px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-family: var(--font-display); font-size: 20px; font-weight: 700; color: var(--brand-primary); background: var(--bg-panel); box-shadow: var(--shadow-sm); }
.hero-info { flex: 1; min-width: 0; }
.hero-role { font-size: 11px; color: var(--text-tertiary); }
.hero-voice-line { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-top: 2px; }
.hero-voice-name { font-size: 16px; font-weight: 700; color: var(--text-primary); }
.hero-voice-meta { margin-top: 4px; font-size: 12px; color: var(--text-secondary); }
.hero-instruct { margin: 8px 0 0; font-size: 12px; line-height: 1.6; color: var(--text-tertiary); }
.hero-empty { margin-top: 4px; font-size: 13px; color: var(--text-tertiary); }
.current-hero > :deep(.voice-preview) { flex: none; }
.vc-section { display: flex; flex-direction: column; gap: 10px; padding-top: 16px; border-top: 1px solid var(--border-subtle); }
.vc-title { font-size: 13px; font-weight: 700; margin: 0; color: var(--text-primary); }
.vc-tip { font-size: 11px; font-weight: 400; color: var(--text-tertiary); margin-left: 6px; }
.bgm-help { margin: 0; font-size: 12px; color: var(--text-tertiary); }
.bgm-field { font-size: 13px; }
.bgm-params { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
.bgm-seed { width: 160px; padding: 7px 10px; border: 1px solid var(--border-subtle); border-radius: var(--radius); color: var(--text-primary); background: var(--bg-panel); }
.bgm-size-row { display: flex; align-items: center; gap: 8px; flex: 1; min-width: 180px; font-size: 12px; color: var(--text-secondary); }
.bgm-size-row label { flex: none; }
.vc-actions { padding-top: 4px; }
@media (max-width: 480px) { .current-hero { flex-wrap: wrap; } .current-hero > :deep(.voice-preview) { width: 100%; } }
</style>
