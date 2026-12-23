<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import {
  NAlert,
  NButton,
  NCheckbox,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NTab,
  NTabs,
  useMessage,
} from 'naive-ui'
import { listSpeakers } from '@/api/audio'
import {
  createVoiceLibraryItem,
  getVoiceCapabilities,
   updateVoiceLibraryItem,
  uploadVoiceReference,
  type VoiceCapability,
  type VoiceLibraryItem,
  type VoiceLibraryPayload,
  type VoicePreviewResult,
  type VoiceSource,
} from '@/api/voiceLibrary'
import VoicePreviewControls from './VoicePreviewControls.vue'

const props = defineProps<{
  show: boolean
  voice?: VoiceLibraryItem | null
  initialSource?: VoiceSource
}>()
const emit = defineEmits<{
  'update:show': [value: boolean]
  saved: []
}>()

const message = useMessage()
const saving = ref(false)
const activeSource = ref<VoiceSource>('preset')
const referenceFile = ref<File | null>(null)
const referenceDuration = ref<number | null>(null)
const referenceUrl = ref('')
const referenceError = ref('')
const uploading = ref(false)
const uploadData = ref<Record<string, unknown>>({})
const draftResult = ref<VoicePreviewResult | null>(null)
const draftSignature = ref('')
const pendingDraftSignature = ref('')
const form = reactive({
  name: '',
  voiceCode: null as string | null,
  gender: 'female',
  language: 'Chinese',
  style: '',
  description: '',
  designPrompt: '',
  referenceText: '',
  authorization: false,
})

const capabilitiesQuery = useQuery({ queryKey: ['voice-library-capabilities'], queryFn: getVoiceCapabilities })
const speakersQuery = useQuery({ queryKey: ['audio-speakers'], queryFn: listSpeakers })
const isEditing = computed(() => Boolean(props.voice))
const source = computed<VoiceSource>(() => props.voice?.source ?? activeSource.value)
const genderOptions = [
  { label: '女声', value: 'female' },
  { label: '男声', value: 'male' },
  { label: '中性', value: 'neutral' },
]
const languageOptions = [
  { label: '中文', value: 'Chinese' },
  { label: '英文', value: 'English' },
  { label: '日语', value: 'Japanese' },
  { label: '韩语', value: 'Korean' },
]
const presetOptions = computed(() => (speakersQuery.data.value?.speakers ?? []).map((speaker) => ({
  label: `${speaker.display_name || speaker.speaker}${speaker.gender ? `（${speaker.gender === 'female' ? '女声' : speaker.gender === 'male' ? '男声' : speaker.gender}）` : ''}`,
  value: speaker.speaker,
  disabled: speaker.enabled === false,
})))

function capability(value: VoiceSource): VoiceCapability {
  const cap: VoiceCapability = capabilitiesQuery.data.value?.[value] ?? { available: true }
  return { ...cap, available: cap.available !== false }
}
function installGuide(value: VoiceSource) {
  const cap = capability(value)
  const capabilities = capabilitiesQuery.data.value
  return cap.install_guide || cap.install_instructions || cap.reason || capabilities?.install_guide || capabilities?.install_instructions || '请在设置中安装并启用对应的语音模型，然后刷新能力状态。'
}

const currentSignature = computed(() => JSON.stringify({
  source: source.value,
  name: form.name,
  voiceCode: form.voiceCode,
  gender: form.gender,
  language: form.language,
  style: form.style,
  designPrompt: form.designPrompt,
  referenceText: form.referenceText,
  authorization: form.authorization,
  upload: uploadData.value,
}))
const draftReady = computed(() => Boolean(draftResult.value && draftSignature.value === currentSignature.value))
const previewPayload = computed<Record<string, unknown>>(() => ({
  source: source.value,
  source_type: source.value,
  name: form.name.trim(),
  display_name: form.name.trim(),
  voice_code: form.voiceCode || undefined,
  speaker_id: source.value === 'preset' ? form.voiceCode || undefined : undefined,
  gender: form.gender,
  gender_presentation: form.gender,
  language: form.language,
  style: form.style.trim(),
  speaking_styles: form.style.trim() ? [form.style.trim()] : [],
  description: source.value === 'design' ? form.designPrompt.trim() : form.description.trim(),
  design_prompt: source.value === 'design' ? form.designPrompt.trim() : undefined,
  reference_text: source.value === 'clone' ? form.referenceText.trim() : undefined,
  authorization_confirmed: source.value === 'clone' ? form.authorization : undefined,
  ...(source.value === 'clone' ? uploadData.value : {}),
}))
const canPreviewDraft = computed(() => {
  if (source.value === 'preset' || !capability(source.value).available) return false
  if (!form.name.trim()) return false
  if (source.value === 'design') return Boolean(form.designPrompt.trim()) && form.designPrompt.length <= 500
  return Boolean(referenceFile.value && uploadData.value && form.authorization && !uploading.value && !referenceError.value)
})
const canSave = computed(() => {
  if (!form.name.trim() || !capability(source.value).available) return false
  if (isEditing.value) return true
  if (source.value === 'preset') return Boolean(form.voiceCode)
  return canPreviewDraft.value && draftReady.value
})

function resetForm() {
  const voice = props.voice
  activeSource.value = props.initialSource ?? voice?.source ?? 'preset'
  form.name = voice?.name ?? ''
  form.voiceCode = voice?.voice_code ?? voice?.speaker_id ?? null
  form.gender = voice?.gender ?? voice?.gender_presentation ?? 'female'
  form.language = voice?.language ?? 'Chinese'
  form.style = voice?.style ?? ''
  form.description = voice?.description ?? ''
  form.designPrompt = voice?.design_prompt ?? (voice?.source === 'design' ? voice?.description ?? '' : '')
  form.referenceText = voice?.reference_text ?? ''
  form.authorization = voice?.authorization_confirmed ?? false
  referenceFile.value = null
  referenceDuration.value = null
  referenceError.value = ''
  uploadData.value = voice?.reference_audio_id ? { reference_audio_id: voice.reference_audio_id } : {}
  draftResult.value = null
  draftSignature.value = ''
  pendingDraftSignature.value = ''
  if (referenceUrl.value) URL.revokeObjectURL(referenceUrl.value)
  referenceUrl.value = ''
}

watch(() => props.show, (show) => { if (show) resetForm() }, { immediate: true })
watch(currentSignature, () => {
  if (draftSignature.value && draftSignature.value !== currentSignature.value) draftResult.value = null
})

function selectPreset(value: string | null) {
  form.voiceCode = value
  const speaker = speakersQuery.data.value?.speakers.find((item) => item.speaker === value)
  if (!speaker || isEditing.value) return
  if (!form.name.trim()) form.name = speaker.display_name || speaker.speaker
  form.gender = speaker.gender || form.gender
  form.language = speaker.language?.[0] || form.language
  if (!form.description) form.description = speaker.description || ''
}

function onDraftStart() {
  pendingDraftSignature.value = currentSignature.value
}

function onDraftReady(result: VoicePreviewResult) {
  draftResult.value = result
  draftSignature.value = pendingDraftSignature.value
}

function readDuration(file: File) {
  return new Promise<number>((resolve, reject) => {
    const audio = new Audio()
    const url = URL.createObjectURL(file)
    audio.preload = 'metadata'
    audio.onloadedmetadata = () => {
      URL.revokeObjectURL(url)
      Number.isFinite(audio.duration) ? resolve(audio.duration) : reject(new Error('无法读取音频时长'))
    }
    audio.onerror = () => {
      URL.revokeObjectURL(url)
      reject(new Error('无法读取音频，请检查文件是否损坏'))
    }
    audio.src = url
  })
}

async function selectReference(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  referenceError.value = ''
  const extension = file.name.split('.').pop()?.toLowerCase() ?? ''
  if (!['mp3', 'wav', 'flac', 'm4a'].includes(extension)) {
    referenceError.value = '仅支持 MP3、WAV、FLAC、M4A 格式'
    return
  }
  if (file.size > 20 * 1024 * 1024) {
    referenceError.value = '音频不能超过 20MB'
    return
  }
  try {
    const duration = await readDuration(file)
    if (duration < 3 || duration > 30) {
      referenceError.value = `音频时长为 ${duration.toFixed(1)} 秒，请上传 3–30 秒的音频`
      return
    }
    uploading.value = true
    const result = await uploadVoiceReference(file)
    referenceFile.value = file
    referenceDuration.value = duration
    uploadData.value = result
    draftResult.value = null
    if (referenceUrl.value) URL.revokeObjectURL(referenceUrl.value)
    referenceUrl.value = URL.createObjectURL(file)
    if (!form.name.trim()) form.name = file.name.replace(/\.[^.]+$/, '').slice(0, 100)
    message.success('参考音频已上传')
  } catch (error) {
    referenceError.value = error instanceof Error ? error.message : '参考音频上传失败'
  } finally {
    uploading.value = false
  }
}

function draftFields(result: VoicePreviewResult | null) {
  if (!result) return {}
  const fields: Record<string, unknown> = {}
  for (const key of ['draft_token', 'voice_code', 'voice_id', 'speaker_id', 'voice_seed']) {
    if (result[key] !== undefined && result[key] !== null) fields[key] = result[key]
  }
  return fields
}

async function save() {
  if (!canSave.value) return
  saving.value = true
  try {
    if (props.voice) {
      await updateVoiceLibraryItem(props.voice.id, {
        name: form.name.trim(),
        display_name: form.name.trim(),
        gender: form.gender,
        gender_presentation: form.gender,
        language: form.language,
        style: form.style.trim(),
        speaking_styles: form.style.trim() ? [form.style.trim()] : [],
        description: form.description.trim(),
      })
      message.success('音色资料已更新')
    } else {
      await createVoiceLibraryItem({
        ...previewPayload.value,
        ...draftFields(draftResult.value),
      } as VoiceLibraryPayload)
      message.success('音色已保存到全局音色库')
    }
    emit('saved')
    emit('update:show', false)
  } catch (error) {
    message.error(error instanceof Error ? error.message : '保存失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <NModal
    :show="show"
    preset="card"
    :title="isEditing ? `编辑音色 · ${voice?.name ?? ''}` : '新建音色'"
    class="voice-editor-modal"
    :style="{ width: 'min(680px, calc(100vw - 24px))' }"
    :mask-closable="false"
    @update:show="emit('update:show', $event)"
  >
    <NTabs v-if="!isEditing" v-model:value="activeSource" type="segment">
      <NTab name="preset">预设音色</NTab>
      <NTab name="design">声音设计</NTab>
      <NTab name="clone">声音克隆</NTab>
    </NTabs>

    <NAlert v-if="!capability(source).available" type="warning" class="capability-alert" title="声音模型不可用">
      {{ installGuide(source) }}
    </NAlert>

    <NForm label-placement="top" :show-feedback="false" class="voice-editor-form">
      <NFormItem v-if="source === 'preset'" label="声音来源">
        <NSelect
          :value="form.voiceCode"
          :options="presetOptions"
          :loading="speakersQuery.isLoading.value"
          :disabled="isEditing || !capability('preset').available"
          filterable
          placeholder="选择模型提供的预设音色"
          @update:value="selectPreset"
        />
        <p v-if="isEditing" class="field-note">声音来源不可修改，仅可编辑显示资料。</p>
      </NFormItem>

      <NFormItem label="音色名称" required>
        <NInput v-model:value="form.name" maxlength="100" show-count placeholder="便于在作品中识别的名称" />
      </NFormItem>

      <div class="form-grid">
        <NFormItem label="性别">
          <NSelect v-model:value="form.gender" :options="genderOptions" />
        </NFormItem>
        <NFormItem label="语言">
          <NSelect v-model:value="form.language" :options="languageOptions" filterable tag />
        </NFormItem>
      </div>
      <NFormItem label="风格">
        <NInput v-model:value="form.style" maxlength="100" placeholder="如：沉稳旁白、活泼对话" />
      </NFormItem>

      <NFormItem v-if="source === 'design'" label="声音描述" required>
        <NInput
          v-model:value="form.designPrompt"
          type="textarea"
          :autosize="{ minRows: 4, maxRows: 7 }"
          maxlength="500"
          show-count
          :disabled="isEditing"
          placeholder="描述年龄感、音色、语速、情绪与适用场景，不超过 500 字"
        />
        <p class="field-note">{{ isEditing ? '声音描述属于声音来源，创建后不可修改。' : '先使用当前描述生成草稿试听，确认后再保存。' }}</p>
      </NFormItem>

      <template v-if="source === 'clone'">
        <NFormItem label="参考音频" required>
          <div class="upload-field">
            <label class="file-picker" :class="{ disabled: isEditing || uploading || !capability('clone').available }">
              <input
                type="file"
                accept=".mp3,.wav,.flac,.m4a,audio/mpeg,audio/wav,audio/flac,audio/mp4"
                :disabled="isEditing || uploading || !capability('clone').available"
                @change="selectReference"
              />
              {{ uploading ? '正在上传…' : referenceFile ? '重新选择音频' : '选择音频文件' }}
            </label>
            <span v-if="referenceFile" class="file-meta">{{ referenceFile.name }} · {{ referenceDuration?.toFixed(1) }} 秒</span>
            <span v-else-if="isEditing" class="file-meta">已关联参考音频，声音来源不可更换</span>
            <span v-else class="field-note">MP3 / WAV / FLAC / M4A，不超过 20MB，时长 3–30 秒</span>
            <audio v-if="referenceUrl" :src="referenceUrl" controls preload="metadata" />
            <p v-if="referenceError" class="field-error" role="alert">{{ referenceError }}</p>
          </div>
        </NFormItem>
        <NFormItem label="参考文本（选填）">
          <NInput
            v-model:value="form.referenceText"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 4 }"
            maxlength="1000"
            :disabled="isEditing"
            placeholder="参考音频中说话的内容，有助于提高克隆稳定性"
          />
        </NFormItem>
        <NCheckbox v-model:checked="form.authorization" :disabled="isEditing">
          我确认拥有该声音的使用授权，并承担相应使用责任
        </NCheckbox>
      </template>

      <NFormItem v-if="source !== 'design' || isEditing" label="资料描述">
        <NInput v-model:value="form.description" type="textarea" :autosize="{ minRows: 2, maxRows: 4 }" maxlength="500" placeholder="补充使用场景或管理备注（选填）" />
      </NFormItem>

      <div v-if="!isEditing && source !== 'preset'" class="draft-section">
        <div class="draft-heading">
          <div><strong>草稿试听</strong><p>试听成功后才能保存；修改声音参数后需重新试听。</p></div>
          <span v-if="draftReady" class="ready-mark">草稿已确认</span>
        </div>
        <VoicePreviewControls
          :draft="previewPayload"
          :disabled="!canPreviewDraft"
          button-label="生成草稿试听"
          @start="onDraftStart"
          @ready="onDraftReady"
        />
      </div>
    </NForm>

    <template #footer>
      <div class="modal-actions">
        <NButton @click="emit('update:show', false)">取消</NButton>
        <NButton type="primary" :loading="saving" :disabled="!canSave" @click="save">
          {{ isEditing ? '保存资料' : source === 'preset' ? '保存音色' : draftReady ? '确认并保存' : '请先完成草稿试听' }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>

<style scoped>
.capability-alert { margin-bottom: 16px; }
.voice-editor-form { display: flex; flex-direction: column; gap: 14px; margin-top: 16px; }
.voice-editor-form :deep(.n-form-item) { margin: 0; }
.form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.field-note { margin: 6px 0 0; font-size: 12px; line-height: 1.5; color: var(--text-tertiary); }
.field-error { margin: 0; font-size: 12px; color: var(--state-danger); }
.upload-field { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; width: 100%; }
.upload-field input { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
.file-picker { padding: 7px 14px; border: 1px solid var(--border-subtle); border-radius: var(--radius); font-size: 13px; color: var(--text-primary); background: var(--bg-panel); cursor: pointer; }
.file-picker:hover { border-color: var(--brand-primary); color: var(--brand-primary); }
.file-picker.disabled { opacity: .5; cursor: not-allowed; }
.file-meta { max-width: 100%; overflow-wrap: anywhere; font-size: 12px; color: var(--text-secondary); }
.upload-field audio { width: 100%; height: 34px; }
.draft-section { display: flex; flex-direction: column; gap: 12px; padding: 14px; border: 1px solid var(--border-subtle); border-radius: var(--radius-md); background: var(--bg-sunken); }
.draft-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.draft-heading strong { font-size: 13px; }
.draft-heading p { margin: 4px 0 0; font-size: 12px; color: var(--text-tertiary); }
.ready-mark { flex: none; font-size: 12px; color: var(--state-success); }
.modal-actions { display: flex; justify-content: flex-end; gap: 8px; }
@media (max-width: 520px) { .form-grid { grid-template-columns: 1fr; } }
</style>
