<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import {
  NAlert,
  NButton,
  NCheckbox,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NModal,
  NSelect,
  useMessage,
} from 'naive-ui'
import {
  CheckmarkCircleOutline,
  CloudUploadOutline,
  FingerPrintOutline,
  MicOutline,
  SparklesOutline,
} from '@vicons/ionicons5'
import { listSpeakers } from '@/api/audio'
import {
  createVoiceLibraryItem,
  getVoiceCapabilities,
  updateVoiceLibraryItem,
  uploadVoiceReference,
  voiceSourceLabel,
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
const dragging = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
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
const sourceChoices = [
  { value: 'preset' as VoiceSource, label: '预设音色', description: '选择模型已有声音', icon: MicOutline },
  { value: 'design' as VoiceSource, label: '声音设计', description: '按描述生成新声音', icon: SparklesOutline },
  { value: 'clone' as VoiceSource, label: '声音克隆', description: '从参考音频复刻', icon: FingerPrintOutline },
]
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
const LANGUAGE_CODE_ALIASES: Record<string, string> = { 中文: 'Chinese', 英文: 'English', 日语: 'Japanese', 韩语: 'Korean' }
/** 预设音色返回的语言是中文标签（「中文」），下拉选项值是枚举码（Chinese），回填前先归一 */
function toLanguageOption(value?: string | null): string {
  const raw = (value ?? '').trim()
  return LANGUAGE_CODE_ALIASES[raw] ?? raw
}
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
function sourceIcon(value: VoiceSource) {
  return sourceChoices.find((item) => item.value === value)?.icon ?? MicOutline
}
const canChooseReference = computed(() => !isEditing.value && !uploading.value && capability('clone').available)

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
  // 参考文本必填：模型没有参考文本会直接报错（留空沿用模板示例文本会导致循环长音）
  return Boolean(referenceFile.value && uploadData.value && form.referenceText.trim() && form.authorization && !uploading.value && !referenceError.value)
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
  form.language = toLanguageOption(voice?.language) || 'Chinese'
  form.style = voice?.style ?? ''
  form.description = voice?.description ?? ''
  form.designPrompt = voice?.design_prompt ?? (voice?.source === 'design' ? voice?.description ?? '' : '')
  form.referenceText = voice?.reference_text ?? ''
  form.authorization = voice?.authorization_confirmed ?? false
  referenceFile.value = null
  referenceDuration.value = null
  referenceError.value = ''
  dragging.value = false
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
  form.language = toLanguageOption(speaker.language?.[0]) || form.language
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

async function processReference(file: File) {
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

function selectReference(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) void processReference(file)
}

function dropReference(event: DragEvent) {
  dragging.value = false
  if (!canChooseReference.value) return
  const file = event.dataTransfer?.files[0]
  if (file) void processReference(file)
}

function openReferencePicker() {
  if (canChooseReference.value) fileInput.value?.click()
}

function draftFields(result: VoicePreviewResult | null) {
  if (!result) return {}
  const fields: Record<string, unknown> = {}
  for (const key of ['draft_token', 'voice_code', 'voice_id', 'speaker_id', 'voice_seed']) {
    if (result[key] !== undefined && result[key] !== null) fields[key] = result[key]
  }
  // 草稿试听任务 ID → 后端保存时把它复用为标准试听缓存，避免重复合成
  if (typeof result.job_id === 'string' && result.job_id) fields.preview_job_id = result.job_id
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
    class="voice-editor-modal"
    :style="{ width: 'min(760px, calc(100vw - 24px))' }"
    :mask-closable="false"
    @update:show="emit('update:show', $event)"
  >
    <template #header>
      <div class="modal-heading">
        <span>{{ isEditing ? '编辑音色' : '新建音色' }}</span>
        <span v-if="isEditing" class="editing-name">{{ voice?.name }}</span>
      </div>
    </template>

    <div v-if="!isEditing" class="source-picker" role="group" aria-label="选择音色来源">
      <button
        v-for="choice in sourceChoices"
        :key="choice.value"
        type="button"
        class="source-choice"
        :class="{ active: activeSource === choice.value }"
        :disabled="!capability(choice.value).available"
        :aria-pressed="activeSource === choice.value"
        @click="activeSource = choice.value"
      >
        <span class="source-choice-icon"><NIcon :component="choice.icon" :size="21" /></span>
        <span class="source-choice-copy">
          <strong>{{ choice.label }}</strong>
          <small>{{ choice.description }}</small>
        </span>
        <NIcon v-if="activeSource === choice.value" class="source-choice-check" :component="CheckmarkCircleOutline" :size="17" />
      </button>
    </div>
    <div v-else class="edit-source">
      <span class="edit-source-icon"><NIcon :component="sourceIcon(source)" :size="19" /></span>
      <span><small>声音来源</small><strong>{{ voiceSourceLabel(source) }}</strong></span>
      <span class="edit-source-note">来源与声音参数不可修改</span>
    </div>

    <NAlert v-if="!capability(source).available" type="warning" class="capability-alert" title="声音模型不可用">
      {{ installGuide(source) }}
    </NAlert>

    <NForm label-placement="top" :show-feedback="false" class="voice-editor-form">
      <section class="form-section" aria-labelledby="voice-source-settings">
        <div class="section-heading">
          <h3 id="voice-source-settings">声音设置</h3>
          <span v-if="source !== 'preset' && !isEditing">创建后不可修改</span>
        </div>

        <NFormItem v-if="source === 'preset'" label="模型音色" required>
          <NSelect
            :value="form.voiceCode"
            :options="presetOptions"
            :loading="speakersQuery.isLoading.value"
            :disabled="isEditing || !capability('preset').available"
            filterable
            placeholder="选择模型提供的预设音色"
            @update:value="selectPreset"
          />
          <p v-if="isEditing" class="field-note">当前音色已锁定，仅可编辑下方显示资料。</p>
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
          <p class="field-note">{{ isEditing ? '声音描述决定生成结果，创建后不可修改。' : '尽量描述可听见的特征，保存前可生成草稿试听。' }}</p>
        </NFormItem>

        <template v-if="source === 'clone'">
          <NFormItem label="参考音频" required>
            <div class="upload-field">
              <label
                class="file-picker"
                :class="{ disabled: !canChooseReference, dragging }"
                :tabindex="canChooseReference ? 0 : -1"
                :aria-disabled="!canChooseReference"
                @keydown.enter.prevent="openReferencePicker"
                @keydown.space.prevent="openReferencePicker"
                @dragenter.prevent="dragging = canChooseReference"
                @dragover.prevent="dragging = canChooseReference"
                @dragleave.prevent="dragging = false"
                @drop.prevent="dropReference"
              >
                <input
                  ref="fileInput"
                  type="file"
                  accept=".mp3,.wav,.flac,.m4a,audio/mpeg,audio/wav,audio/flac,audio/mp4"
                  :disabled="!canChooseReference"
                  @change="selectReference"
                />
                <span class="upload-icon"><NIcon :component="CloudUploadOutline" :size="24" /></span>
                <span class="upload-copy">
                  <strong>{{ uploading ? '正在上传参考音频…' : isEditing ? '参考音频已关联' : referenceFile ? '更换参考音频' : '拖入音频，或点击选择' }}</strong>
                  <small v-if="referenceFile">{{ referenceFile.name }} · {{ referenceDuration?.toFixed(1) }} 秒</small>
                  <small v-else-if="isEditing">如需更换声音，请新建音色</small>
                  <small v-else>MP3 / WAV / FLAC / M4A，不超过 20MB，时长 3–30 秒</small>
                </span>
                <NIcon v-if="referenceFile" class="upload-ready" :component="CheckmarkCircleOutline" :size="20" />
              </label>
              <audio v-if="referenceUrl" :src="referenceUrl" controls preload="metadata" />
              <p v-if="referenceError" class="field-error" role="alert">{{ referenceError }}</p>
            </div>
          </NFormItem>
          <NFormItem label="参考文本" required>
            <NInput
              v-model:value="form.referenceText"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 4 }"
              maxlength="1000"
              :disabled="isEditing"
              placeholder="必填：逐字写下参考音频里说的那句话（模型按文本对齐参考音频）"
            />
            <p class="field-note">必须与参考音频内容一致，否则克隆结果会跑成整段乱音。</p>
          </NFormItem>
          <NCheckbox v-model:checked="form.authorization" :disabled="isEditing" class="authorization-check">
            我确认拥有该声音的使用授权，并承担相应使用责任
          </NCheckbox>
        </template>
      </section>

      <section class="form-section" aria-labelledby="voice-basic-info">
        <div class="section-heading"><h3 id="voice-basic-info">基础资料</h3></div>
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
        <NFormItem v-if="source !== 'design' || isEditing" label="资料描述">
          <NInput v-model:value="form.description" type="textarea" :autosize="{ minRows: 2, maxRows: 4 }" maxlength="500" placeholder="补充使用场景或管理备注（选填）" />
        </NFormItem>
      </section>

      <section v-if="!isEditing && source !== 'preset'" class="draft-section" :class="{ ready: draftReady }" aria-labelledby="voice-draft-preview">
        <div class="draft-heading">
          <div>
            <strong id="voice-draft-preview">试听并确认</strong>
            <p>试听成功后即可保存；声音参数变更后需重新试听。</p>
          </div>
          <span v-if="draftReady" class="ready-mark"><NIcon :component="CheckmarkCircleOutline" :size="16" />草稿已确认</span>
        </div>
        <VoicePreviewControls
          :draft="previewPayload"
          :disabled="!canPreviewDraft"
          button-label="生成草稿试听"
          block
          @start="onDraftStart"
          @ready="onDraftReady"
        />
      </section>
    </NForm>

    <template #footer>
      <div class="modal-actions">
        <NButton secondary @click="emit('update:show', false)">取消</NButton>
        <NButton type="primary" :loading="saving" :disabled="!canSave" @click="save">
          {{ isEditing ? '保存修改' : source === 'preset' ? '保存音色' : draftReady ? '确认并保存' : '请先完成试听' }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>

<style scoped>
.voice-editor-modal { --modal-section-gap: 22px; }
.voice-editor-modal :deep(.n-card-header) { padding: 20px 24px 16px; border-bottom: 1px solid var(--border-subtle); }
.voice-editor-modal :deep(.n-card__content) { max-height: calc(100vh - 190px); padding: 20px 24px 24px; overflow-y: auto; overscroll-behavior: contain; }
.voice-editor-modal :deep(.n-card__footer) { padding: 14px 24px; border-top: 1px solid var(--border-subtle); background: var(--bg-panel); }
.modal-heading { display: flex; align-items: baseline; gap: var(--sp-3); min-width: 0; font-size: 17px; font-weight: 600; }
.editing-name { overflow: hidden; color: var(--text-tertiary); font-size: 12px; font-weight: 400; text-overflow: ellipsis; white-space: nowrap; }
.source-picker { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--sp-2); }
.source-choice { position: relative; display: flex; align-items: center; gap: var(--sp-3); min-width: 0; min-height: 74px; padding: 13px; border: 1px solid var(--border-subtle); border-radius: var(--radius-md); color: var(--text-secondary); background: var(--bg-sunken); font: inherit; text-align: left; cursor: pointer; transition: border-color var(--transition-fast), background var(--transition-fast); }
.source-choice:hover:not(:disabled) { border-color: var(--border-strong); background: var(--bg-elevated); }
.source-choice.active { border-color: var(--brand-line); color: var(--text-primary); background: var(--brand-soft); }
.source-choice:focus-visible { outline: none; box-shadow: var(--focus-ring); }
.source-choice:disabled { opacity: .45; cursor: not-allowed; }
.source-choice-icon { display: inline-flex; align-items: center; justify-content: center; width: 36px; height: 36px; flex: none; border-radius: var(--radius); color: var(--text-tertiary); background: var(--neutral-soft); }
.source-choice.active .source-choice-icon { color: var(--brand-primary); background: var(--brand-soft); }
.source-choice-copy { display: flex; flex-direction: column; min-width: 0; }
.source-choice-copy strong { color: inherit; font-size: 13px; font-weight: 600; }
.source-choice-copy small { margin-top: 3px; overflow: hidden; color: var(--text-tertiary); font-size: 11px; text-overflow: ellipsis; white-space: nowrap; }
.source-choice-check { position: absolute; top: 8px; right: 8px; color: var(--brand-primary); }
.edit-source { display: flex; align-items: center; gap: var(--sp-3); min-height: 58px; padding: 10px 14px; border: 1px solid var(--border-subtle); border-radius: var(--radius-md); background: var(--bg-sunken); }
.edit-source-icon { display: inline-flex; color: var(--brand-primary); }
.edit-source > span:nth-child(2) { display: flex; flex-direction: column; }
.edit-source small { color: var(--text-tertiary); font-size: 10px; }
.edit-source strong { font-size: 13px; font-weight: 600; }
.edit-source-note { margin-left: auto; color: var(--text-tertiary); font-size: 11px; }
.capability-alert { margin-top: var(--sp-4); }
.voice-editor-form { display: flex; flex-direction: column; gap: var(--modal-section-gap); margin-top: var(--sp-5); }
.voice-editor-form :deep(.n-form-item) { margin: 0; }
.voice-editor-form :deep(.n-form-item + .n-form-item) { margin-top: var(--sp-4); }
.voice-editor-form :deep(.n-form-item-label) { padding-bottom: 6px; color: var(--text-secondary); font-size: 12px; font-weight: 500; }
.form-section { display: flex; flex-direction: column; padding-top: var(--modal-section-gap); border-top: 1px solid var(--border-subtle); }
.form-section:first-child { padding-top: 0; border-top: 0; }
.section-heading { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); margin-bottom: var(--sp-4); }
.section-heading h3 { margin: 0; font-size: 13px; font-weight: 600; }
.section-heading > span { color: var(--text-tertiary); font-size: 11px; }
.form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--sp-3); }
.form-grid + :deep(.n-form-item) { margin-top: var(--sp-4); }
.field-note { margin: 6px 0 0; color: var(--text-tertiary); font-size: 11px; line-height: 1.6; }
.field-error { margin: 0; color: var(--danger-text); font-size: 12px; }
.upload-field { display: flex; flex-direction: column; align-items: stretch; gap: var(--sp-2); width: 100%; }
.upload-field input { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
.file-picker { display: flex; align-items: center; gap: var(--sp-3); min-height: 84px; padding: var(--sp-4); border: 1px dashed var(--border-strong); border-radius: var(--radius-md); color: var(--text-primary); background: var(--bg-sunken); cursor: pointer; transition: border-color var(--transition-fast), background var(--transition-fast); }
.file-picker:hover:not(.disabled), .file-picker.dragging { border-color: var(--brand-primary); background: var(--brand-soft); }
.file-picker:focus-visible { outline: none; box-shadow: var(--focus-ring); }
.file-picker.disabled { opacity: .65; cursor: not-allowed; }
.upload-icon { display: inline-flex; align-items: center; justify-content: center; width: 42px; height: 42px; flex: none; border-radius: 50%; color: var(--brand-primary); background: var(--brand-soft); }
.upload-copy { display: flex; flex-direction: column; min-width: 0; }
.upload-copy strong { font-size: 13px; font-weight: 500; }
.upload-copy small { margin-top: 4px; overflow-wrap: anywhere; color: var(--text-tertiary); font-size: 11px; line-height: 1.5; }
.upload-ready { margin-left: auto; flex: none; color: var(--state-success); }
.upload-field audio { width: 100%; height: 36px; }
.authorization-check { margin-top: var(--sp-4); padding: 10px 12px; border: 1px solid var(--border-subtle); border-radius: var(--radius); background: var(--bg-sunken); }
.authorization-check :deep(.n-checkbox__label) { color: var(--text-secondary); font-size: 12px; line-height: 1.6; }
.draft-section { display: flex; flex-direction: column; gap: var(--sp-3); padding: var(--sp-4); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); background: var(--bg-sunken); transition: border-color var(--transition-fast); }
.draft-section.ready { border-color: var(--success-line); }
.draft-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--sp-3); }
.draft-heading strong { font-size: 13px; }
.draft-heading p { margin: 4px 0 0; color: var(--text-tertiary); font-size: 11px; }
.ready-mark { display: inline-flex; align-items: center; gap: 5px; flex: none; color: var(--state-success); font-size: 11px; }
.modal-actions { display: flex; justify-content: flex-end; gap: var(--sp-2); }
.modal-actions :deep(.n-button) { min-width: 88px; }
@media (max-width: 480px) {
  .voice-editor-modal :deep(.n-card-header) { padding: 16px; }
  .voice-editor-modal :deep(.n-card__content) { max-height: calc(100vh - 174px); padding: 16px; }
  .voice-editor-modal :deep(.n-card__footer) { padding: 12px 16px; }
  .source-picker { grid-template-columns: 1fr; }
  .source-choice { min-height: 60px; }
  .edit-source-note { display: none; }
  .form-grid { grid-template-columns: 1fr; gap: var(--sp-4); }
  .form-grid :deep(.n-form-item + .n-form-item) { margin-top: 0; }
  .draft-heading { flex-direction: column; }
}
@media (prefers-reduced-motion: reduce) {
  .source-choice, .file-picker, .draft-section { transition: none; }
}
</style>
