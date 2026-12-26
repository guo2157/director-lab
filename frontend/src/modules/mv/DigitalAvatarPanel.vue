<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { NAlert, NButton, NIcon, NInput, NModal, NSpin, useMessage } from 'naive-ui'
import {
  AddOutline,
  ChevronDownOutline,
  CloseOutline,
  CloudUploadOutline,
  CreateOutline,
  MicOutline,
  RefreshOutline,
} from '@vicons/ionicons5'
import {
  avatarImageUrl,
  createAvatar,
  deleteAvatar,
  listAvatars,
  updateAvatar,
} from '@/api/digitalAvatars'
import type { AvatarImageSlot, AvatarInput, AvatarProfile, AvatarStatus } from '@/api/digitalAvatars'
import { listVoiceLibrary, voiceSourceLabel } from '@/api/voiceLibrary'
import type { VoiceLibraryItem } from '@/api/voiceLibrary'
import VoicePickerModal from '@/components/voices/VoicePickerModal.vue'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const props = withDefaults(defineProps<{
  selectedId?: string | null
  selectedName?: string | null
}>(), {
  selectedId: null,
  selectedName: null,
})

const emit = defineEmits<{
  select: [profile: AvatarProfile | null]
  'update:selected': [profile: AvatarProfile]
  'count-change': [count: number]
}>()

const message = useMessage()
const confirm = useConfirmDialog()

const avatars = ref<AvatarProfile[]>([])
const loading = ref(false)
const loadError = ref('')
const submitting = ref(false)
const voices = ref<VoiceLibraryItem[]>([])
const showCreate = ref(false)
// 正在编辑的档案；为 null 时弹窗处于「新建」模式
const editingId = ref<string | null>(null)
// 编辑进入时的原始音色，用于判断是否需要「清空音色」
const editedVoiceId = ref<string | null>(null)
// 编辑时图片：该槽位原有图片被替换后置空，避免与新选文件的预览冲突
const existingImages = reactive<Record<AvatarImageSlot, string>>({
  composite: '',
  portrait: '',
  default_scene: '',
})

const isEditing = computed(() => editingId.value !== null)

const form = reactive({
  name: '',
  visual_prompt: '',
  voice_library_id: null as string | null,
  composite: null as File | null,
  portrait: null as File | null,
  default_scene: null as File | null,
})

const previews = reactive<Record<AvatarImageSlot, string>>({
  composite: '',
  portrait: '',
  default_scene: '',
})

const uploadSlots: { key: AvatarImageSlot; label: string; hint: string }[] = [
  { key: 'composite', label: '完整画面', hint: '推荐 · 人物已在目标场景中' },
  { key: 'portrait', label: '人物身份图', hint: '干净人物近景，用于融合场景' },
  { key: 'default_scene', label: '场景基线', hint: '可选 · 默认场景' },
]

const voiceNameMap = computed(() => new Map(voices.value.map((voice) => [voice.id, voice.name])))
const selectedVoice = computed(() => voices.value.find((voice) => voice.id === form.voice_library_id) ?? null)

// ---------- 默认音色选择弹窗（复用共享组件 VoicePickerModal） ----------
const showVoicePicker = ref(false)

function openVoicePicker(): void {
  showVoicePicker.value = true
}

function onVoicePicked(voice: VoiceLibraryItem): void {
  form.voice_library_id = voice.id
  showVoicePicker.value = false
}

function onVoiceCleared(): void {
  form.voice_library_id = null
  showVoicePicker.value = false
}

function selectedVoiceLabel(): string {
  const voice = selectedVoice.value
  if (!voice) return '跟随口播表单当前音色'
  const source = voiceSourceLabel(voice.source)
  return voice.style ? `${voice.name} · ${voice.style}（${source}）` : `${voice.name}（${source}）`
}

const inputRefs: Partial<Record<AvatarImageSlot, HTMLInputElement | null>> = {}

function setInputRef(slot: AvatarImageSlot, el: unknown): void {
  inputRefs[slot] = (el as HTMLInputElement | null) ?? null
}

const STATUS_LABELS: Record<AvatarStatus, string> = {
  ready: '就绪',
  draft: '草稿',
  review_required: '待复核',
}

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : '操作失败，请稍后重试'
}

function statusLabel(item: AvatarProfile): string {
  return STATUS_LABELS[item.status] ?? item.status
}

function assetSummary(item: AvatarProfile): string {
  if (item.has_composite) return '完整画面'
  const parts: string[] = []
  if (item.has_portrait) parts.push('人物图')
  if (item.has_default_scene) parts.push('场景基线')
  return parts.length ? parts.join(' + ') : '无素材'
}

function voiceLabel(item: AvatarProfile): string {
  if (!item.voice_library_id) return '跟随表单音色'
  const name = voiceNameMap.value.get(item.voice_library_id)
  return name ? `音色 · ${name}` : '已设默认音色'
}

function previewSlot(item: AvatarProfile): AvatarImageSlot | null {
  if (item.has_composite) return 'composite'
  if (item.has_portrait) return 'portrait'
  if (item.has_default_scene) return 'default_scene'
  return null
}

function thumbUrl(item: AvatarProfile): string {
  const slot = previewSlot(item)
  return slot ? avatarImageUrl(item.id, slot) : ''
}

async function loadAvatars(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const data = await listAvatars()
    avatars.value = data.items ?? []
  } catch (e) {
    loadError.value = errMsg(e)
  } finally {
    loading.value = false
  }
}

async function loadVoices(): Promise<void> {
  try {
    const data = await listVoiceLibrary()
    voices.value = data.items ?? []
  } catch {
    // 音色库加载失败不阻断新建档案，音色字段保持留空
    voices.value = []
  }
}

function inputFor(slot: AvatarImageSlot): HTMLInputElement | null {
  return inputRefs[slot] ?? null
}

function revokePreview(slot: AvatarImageSlot): void {
  if (previews[slot]) {
    URL.revokeObjectURL(previews[slot])
    previews[slot] = ''
  }
}

function pickFile(slot: AvatarImageSlot, event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  if (slot === 'composite') form.composite = file
  else if (slot === 'portrait') form.portrait = file
  else form.default_scene = file
  revokePreview(slot)
  if (file) {
    previews[slot] = URL.createObjectURL(file)
    // 新图替换旧图：不再保留原图（新图上传后，后端也会删除旧文件）
    existingImages[slot] = ''
  }
}

function slotHasImage(slot: AvatarImageSlot): boolean {
  return Boolean(previews[slot] || existingImages[slot])
}

function slotPreviewUrl(slot: AvatarImageSlot): string {
  return previews[slot] || existingImages[slot]
}

function fileName(slot: AvatarImageSlot): string {
  const file = slot === 'composite' ? form.composite : slot === 'portrait' ? form.portrait : form.default_scene
  if (file) return file.name
  return existingImages[slot] ? '当前图片' : ''
}

function triggerFile(slot: AvatarImageSlot): void {
  inputFor(slot)?.click()
}

function clearSlot(slot: AvatarImageSlot): void {
  if (slot === 'composite') form.composite = null
  else if (slot === 'portrait') form.portrait = null
  else form.default_scene = null
  const input = inputFor(slot)
  if (input) input.value = ''
  revokePreview(slot)
}

function clearExisting(slot: AvatarImageSlot): void {
  // 清空该槽位的原图与新选文件；保存时会向后端发送 clear_<slot>
  existingImages[slot] = ''
  clearSlot(slot)
}

function resetForm(): void {
  editingId.value = null
  editedVoiceId.value = null
  form.name = ''
  form.visual_prompt = ''
  form.voice_library_id = null
  form.composite = null
  form.portrait = null
  form.default_scene = null
  existingImages.composite = ''
  existingImages.portrait = ''
  existingImages.default_scene = ''
  clearSlot('composite')
  clearSlot('portrait')
  clearSlot('default_scene')
}

function openCreate(): void {
  // resetForm 会把 editingId 清空，先复位再置为新建模式
  resetForm()
  showCreate.value = true
}

function openEdit(item: AvatarProfile): void {
  resetForm()
  editingId.value = item.id
  editedVoiceId.value = item.voice_library_id ?? null
  form.name = item.name
  form.visual_prompt = item.visual_prompt ?? ''
  form.voice_library_id = item.voice_library_id ?? null
  if (item.has_composite) existingImages.composite = avatarImageUrl(item.id, 'composite')
  if (item.has_portrait) existingImages.portrait = avatarImageUrl(item.id, 'portrait')
  if (item.has_default_scene) existingImages.default_scene = avatarImageUrl(item.id, 'default_scene')
  showCreate.value = true
}

function closeCreate(): void {
  if (submitting.value) return
  showCreate.value = false
}

function onModalAfterLeave(): void {
  resetForm()
}

async function submit(): Promise<void> {
  if (submitting.value) return
  const name = form.name.trim()
  if (!name) {
    message.warning('请填写档案名称')
    return
  }
  if (isEditing.value) {
    await submitEdit(name)
    return
  }
  if (!form.composite && !form.portrait) {
    message.warning('请至少上传完整画面或人物身份图')
    return
  }
  submitting.value = true
  try {
    await createAvatar({
      name,
      visual_prompt: form.visual_prompt.trim() || undefined,
      voice_library_id: form.voice_library_id || undefined,
      composite: form.composite,
      portrait: form.portrait,
      default_scene: form.default_scene,
    })
    message.success('数字人档案已创建')
    showCreate.value = false
    resetForm()
    await loadAvatars()
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    submitting.value = false
  }
}

async function submitEdit(name: string): Promise<void> {
  const id = editingId.value
  if (!id) return
  // 保存后至少要保留一张图片（完整画面或人物身份图）
  const keepComposite = Boolean(form.composite || existingImages.composite)
  const keepPortrait = Boolean(form.portrait || existingImages.portrait)
  if (!keepComposite && !keepPortrait) {
    message.warning('请至少保留完整画面或人物身份图其中一张')
    return
  }
  const payload: AvatarInput = { name, visual_prompt: form.visual_prompt.trim() }
  // 音色：有值就写入；原本有值现在被清空则发送 clear_voice
  if (form.voice_library_id) {
    payload.voice_library_id = form.voice_library_id
  } else if (editedVoiceId.value) {
    payload.clear_voice = true
  }
  if (form.composite) payload.composite = form.composite
  if (form.portrait) payload.portrait = form.portrait
  if (form.default_scene) payload.default_scene = form.default_scene
  if (!existingImages.composite) payload.clear_composite = true
  if (!existingImages.portrait) payload.clear_portrait = true
  if (!existingImages.default_scene) payload.clear_default_scene = true

  submitting.value = true
  try {
    const updated = await updateAvatar(id, payload)
    const index = avatars.value.findIndex((entry) => entry.id === updated.id)
    if (index >= 0) avatars.value[index] = updated
    if (props.selectedId === updated.id) emit('update:selected', updated)
    message.success('档案已更新')
    showCreate.value = false
    resetForm()
  } catch (e) {
    message.error(errMsg(e))
  } finally {
    submitting.value = false
  }
}

function archive(item: AvatarProfile): void {
  confirm({
    title: '归档数字人档案',
    message: `归档后「${item.name}」不再出现在档案库，已创建的任务不受影响。`,
    impact: [item.name],
    confirmText: '归档',
    danger: true,
    onConfirm: async () => {
      try {
        await deleteAvatar(item.id)
        avatars.value = avatars.value.filter((entry) => entry.id !== item.id)
        if (props.selectedId === item.id) emit('select', null)
        message.success('档案已归档')
      } catch (e) {
        message.error(errMsg(e))
      }
    },
  })
}

watch(
  () => avatars.value.length,
  (count) => emit('count-change', count),
  { immediate: true },
)

onMounted(() => {
  void loadAvatars()
  void loadVoices()
})

onBeforeUnmount(() => {
  revokePreview('composite')
  revokePreview('portrait')
  revokePreview('default_scene')
})
</script>

<template>
  <section class="panel-card avatar-panel" aria-label="数字人档案库">
    <header class="avatar-head">
      <div class="avatar-head-copy">
        <div class="avatar-summary-row">
          <strong class="avatar-summary">
            {{ avatars.length ? `${avatars.length} 位数字人` : '档案库为空' }}
          </strong>
          <span v-if="selectedId && selectedName" class="avatar-current">
            <i aria-hidden="true"></i>当前使用：{{ selectedName }}
          </span>
        </div>
        <p class="avatar-subtitle">
          选定一位数字人后返回「口播创作」，会自动沿用 TA 的形象、外观约束与默认音色。
        </p>
      </div>
      <div class="avatar-head-actions">
        <NButton
          quaternary
          circle
          size="small"
          :loading="loading"
          aria-label="刷新档案库"
          title="刷新档案库"
          @click="loadAvatars"
        >
          <template #icon><NIcon :component="RefreshOutline" :size="16" /></template>
        </NButton>
        <NButton type="primary" size="small" @click="openCreate">
          <template #icon><NIcon :component="AddOutline" :size="15" /></template>
          新建数字人
        </NButton>
      </div>
    </header>

    <NAlert v-if="loadError" type="error" :show-icon="false" class="avatar-alert">
      {{ loadError }}
      <NButton size="tiny" text @click="loadAvatars">重试</NButton>
    </NAlert>

    <NSpin :show="loading">
      <div v-if="avatars.length" class="avatar-grid" role="list">
        <article
          v-for="item in avatars"
          :key="item.id"
          class="avatar-tile"
          :class="{ 'is-active': item.id === selectedId }"
          role="listitem"
        >
          <div class="avatar-tile-media">
            <img
              v-if="thumbUrl(item)"
              class="avatar-tile-img"
              :src="thumbUrl(item)"
              :alt="`${item.name} 形象预览`"
              loading="lazy"
            />
            <span v-else class="avatar-tile-fallback" aria-hidden="true">
              <NIcon :component="MicOutline" :size="26" />
            </span>
            <span class="avatar-status" :class="`is-${item.status}`">
              <i aria-hidden="true"></i>{{ statusLabel(item) }}
            </span>
            <span v-if="item.id === selectedId" class="avatar-active-flag">正在使用</span>
          </div>

          <div class="avatar-tile-body">
            <h3 class="avatar-tile-name" :title="item.name">{{ item.name }}</h3>
            <p class="avatar-tile-assets">{{ assetSummary(item) }}</p>
            <p
              v-if="item.visual_prompt"
              class="avatar-tile-look"
              :title="item.visual_prompt"
            >
              {{ item.visual_prompt }}
            </p>
            <span class="avatar-tile-voice">
              <NIcon :component="MicOutline" :size="12" />
              {{ voiceLabel(item) }}
            </span>
          </div>

          <footer class="avatar-tile-foot">
            <NButton
              v-if="item.id !== selectedId"
              size="small"
              type="primary"
              secondary
              @click="emit('select', item)"
            >
              使用此档案
            </NButton>
            <NButton v-else size="small" type="primary" disabled>使用中</NButton>
            <div class="avatar-tile-tools">
              <NButton
                size="small"
                quaternary
                circle
                class="avatar-tile-edit"
                :aria-label="`编辑 ${item.name}`"
                :title="`编辑 ${item.name}`"
                @click="openEdit(item)"
              >
                <template #icon><NIcon :component="CreateOutline" :size="15" /></template>
              </NButton>
              <NButton size="small" quaternary @click="archive(item)">归档</NButton>
            </div>
          </footer>
        </article>

        <button type="button" class="avatar-tile-create" @click="openCreate">
          <span class="avatar-tile-create-icon" aria-hidden="true">
            <NIcon :component="AddOutline" :size="18" />
          </span>
          <b>新建档案</b>
          <small>存下形象、外观描述与默认音色</small>
        </button>
      </div>

      <div v-else class="avatar-empty">
        <div class="avatar-empty-visual" aria-hidden="true">
          <span></span><span></span><span></span>
        </div>
        <div class="avatar-empty-copy">
          <h3>还没有数字人档案</h3>
          <p>建一份档案，把人物图片、外观描述和默认音色存下来，之后每次口播都能一键沿用。</p>
        </div>
        <NButton type="primary" @click="openCreate">
          <template #icon><NIcon :component="AddOutline" :size="15" /></template>
          创建第一个档案
        </NButton>
      </div>
    </NSpin>

    <NModal
      v-model:show="showCreate"
      preset="card"
      :title="isEditing ? '编辑数字人档案' : '新建数字人档案'"
      :bordered="false"
      :mask-closable="!submitting"
      :style="{ width: 'min(760px, calc(100vw - 32px))' }"
      @after-leave="onModalAfterLeave"
    >
      <form class="avatar-form" @submit.prevent="submit">
        <label class="field">
          <span class="field-label">档案名称</span>
          <NInput
            v-model:value="form.name"
            maxlength="60"
            autofocus
            placeholder="如：知识主播 · 小夏"
          />
        </label>

        <div class="field">
          <span class="field-label">
            人物图片
            <small>完整画面或人物身份图至少保留一项</small>
          </span>
          <div class="upload-grid">
            <div
              v-for="slot in uploadSlots"
              :key="slot.key"
              class="upload-slot"
              :class="{ 'has-file': slotHasImage(slot.key) }"
            >
              <input
                :ref="(el) => setInputRef(slot.key, el)"
                type="file"
                accept=".jpg,.jpeg,.png,.webp"
                class="file-input"
                :aria-label="`上传${slot.label}`"
                @change="pickFile(slot.key, $event)"
              />
              <button
                type="button"
                class="upload-trigger"
                :disabled="submitting"
                @click="triggerFile(slot.key)"
              >
                <img
                  v-if="slotHasImage(slot.key)"
                  :src="slotPreviewUrl(slot.key)"
                  :alt="`${slot.label}预览`"
                  class="upload-preview"
                />
                <span v-else class="upload-empty">
                  <NIcon :component="CloudUploadOutline" :size="20" />
                  <b>{{ slot.label }}</b>
                  <small>{{ slot.hint }}</small>
                </span>
                <span v-if="slotHasImage(slot.key)" class="upload-caption">
                  <b>{{ slot.label }}</b>
                  <small :title="fileName(slot.key)">{{ fileName(slot.key) }}</small>
                </span>
              </button>
              <button
                v-if="slotHasImage(slot.key)"
                type="button"
                class="upload-clear"
                :aria-label="`移除${slot.label}`"
                :disabled="submitting"
                @click="clearExisting(slot.key)"
              >
                <NIcon :component="CloseOutline" :size="13" />
              </button>
            </div>
          </div>
          <p class="field-hint">支持 jpg / png / webp。重新选择图片会替换当前图片。</p>
        </div>

        <div class="field-grid">
          <label class="field">
            <span class="field-label">外观描述 <small>可选</small></span>
            <NInput
              v-model:value="form.visual_prompt"
              maxlength="200"
              placeholder="如：短发、米色针织衫"
            />
            <p class="field-hint">生成母版与分段视频时会作为人物外观约束。</p>
          </label>
          <div class="field">
            <span class="field-label">默认音色 <small>可选</small></span>
            <button
              type="button"
              class="voice-trigger"
              :class="{ 'has-value': Boolean(form.voice_library_id) }"
              :disabled="submitting"
              @click="openVoicePicker"
            >
              <NIcon :component="MicOutline" :size="15" class="voice-trigger-icon" />
              <span class="voice-trigger-text">{{ selectedVoiceLabel() }}</span>
              <NIcon :component="ChevronDownOutline" :size="15" class="voice-trigger-caret" />
            </button>
            <p class="field-hint">选中该档案后会自动带出此音色。</p>
          </div>
        </div>
      </form>

      <template #footer>
        <div class="modal-actions">
          <NButton quaternary :disabled="submitting" @click="closeCreate">取消</NButton>
          <NButton type="primary" :loading="submitting" @click="submit">
            {{ isEditing ? '保存修改' : '创建档案' }}
          </NButton>
        </div>
      </template>
    </NModal>

    <VoicePickerModal
      v-model:show="showVoicePicker"
      :model-value="form.voice_library_id"
      allow-none
      kicker="默认音色"
      title="选择默认音色"
      subtitle="选定一位数字人后，口播页会自动沿用这里的默认音色；也可以让它跟随口播表单当前音色。"
      confirm-label="使用该音色"
      @confirm="onVoicePicked"
      @clear="onVoiceCleared"
    />
  </section>
</template>

<style scoped>
.avatar-panel {
  min-width: 0;
}

.avatar-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  margin-bottom: var(--sp-4);
}

.avatar-head-copy {
  min-width: 0;
}

.avatar-summary-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
}

.avatar-summary {
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 700;
  letter-spacing: -0.01em;
  line-height: 1.3;
  color: var(--text-primary);
}

.avatar-current {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 260px;
  padding: 1px 8px;
  overflow: hidden;
  border: 1px solid var(--brand-line);
  border-radius: 999px;
  background: var(--brand-soft);
  font-size: 11px;
  line-height: 1.6;
  color: var(--brand-hover);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.avatar-current i {
  flex: none;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--brand-primary);
}

.avatar-subtitle {
  margin: 4px 0 0;
  max-width: 62ch;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}

.avatar-head-actions {
  display: flex;
  flex: none;
  align-items: center;
  gap: var(--sp-2);
}

.avatar-alert {
  margin-bottom: var(--sp-3);
}

.avatar-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(212px, 1fr));
  gap: var(--sp-4);
  padding: 2px;
}

.avatar-tile {
  position: relative;
  display: flex;
  flex-direction: column;
  min-width: 0;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-sunken);
  box-shadow: var(--card-sheen);
  transition:
    border-color var(--transition-fast),
    transform var(--transition-fast),
    box-shadow var(--transition-fast);
}

.avatar-tile:hover {
  border-color: var(--border-strong);
  transform: translateY(-1px);
}

.avatar-tile.is-active {
  border-color: var(--brand-line);
  box-shadow: var(--card-sheen-strong), 0 0 0 1px var(--brand-line);
}

.avatar-tile.is-active::before {
  position: absolute;
  z-index: 2;
  top: 0;
  right: 0;
  left: 0;
  height: 2px;
  background: var(--brand-gradient-line);
  content: '';
}

.avatar-tile-media {
  position: relative;
  aspect-ratio: 4 / 5;
  overflow: hidden;
  background: var(--bg-elevated);
}

.avatar-tile-img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
  transition: transform 0.35s ease;
}

.avatar-tile:hover .avatar-tile-img {
  transform: scale(1.035);
}

.avatar-tile-fallback {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
  color: var(--text-tertiary);
  background:
    linear-gradient(160deg, var(--bg-elevated) 0%, var(--bg-sunken) 100%);
}

.avatar-status {
  position: absolute;
  top: 8px;
  left: 8px;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 7px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: var(--scrim);
  font-size: 10px;
  line-height: 1.5;
  color: var(--text-secondary);
}

.avatar-status i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--text-tertiary);
}

.avatar-status.is-ready i {
  background: var(--state-success);
}

.avatar-status.is-review_required i {
  background: var(--state-warning);
}

.avatar-active-flag {
  position: absolute;
  top: 8px;
  right: 8px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--brand-gradient);
  font-size: 10px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--text-on-brand);
}

.avatar-tile-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  padding: 10px 11px 8px;
}

.avatar-tile-name {
  margin: 0;
  overflow: hidden;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.avatar-tile-assets {
  margin: 0;
  font-size: 11px;
  color: var(--text-tertiary);
}

.avatar-tile-look {
  display: -webkit-box;
  margin: 2px 0 0;
  overflow: hidden;
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-secondary);
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 1;
}

.avatar-tile-voice {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  align-self: flex-start;
  max-width: 100%;
  margin-top: 4px;
  padding: 2px 7px;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-panel);
  font-size: 10px;
  line-height: 1.5;
  color: var(--text-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.avatar-tile-create {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: 170px;
  padding: var(--sp-4);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-lg);
  background: transparent;
  color: var(--text-tertiary);
  font: inherit;
  text-align: center;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast),
    color var(--transition-fast);
}

.avatar-tile-create:hover {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.avatar-tile-create:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.avatar-tile-create-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 38px;
  height: 38px;
  border: 1px solid var(--border-subtle);
  border-radius: 50%;
  background: var(--bg-panel);
}

.avatar-tile-create b {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-secondary);
}

.avatar-tile-create:hover b {
  color: var(--brand-hover);
}

.avatar-tile-create small {
  max-width: 15ch;
  font-size: 11px;
  line-height: 1.5;
}

.avatar-tile.is-active .avatar-tile-voice {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.avatar-tile-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: 8px 11px 10px;
  border-top: 1px solid var(--border-subtle);
}

.avatar-tile-foot > :deep(.n-button:first-child) {
  flex: 1;
}

.avatar-tile-tools {
  display: flex;
  flex: none;
  align-items: center;
  gap: var(--sp-1);
}

.avatar-tile-edit {
  color: var(--text-tertiary);
}

.avatar-tile-edit:hover {
  color: var(--brand-hover);
}

.avatar-empty {
  display: flex;
  align-items: center;
  gap: var(--sp-5);
  padding: var(--sp-6) var(--sp-5);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-lg);
  background: var(--bg-sunken);
}

.avatar-empty-visual {
  position: relative;
  flex: none;
  width: 88px;
  height: 104px;
}

.avatar-empty-visual span {
  position: absolute;
  top: 8px;
  left: 14px;
  width: 58px;
  height: 82px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-md);
  background: var(--bg-elevated);
}

.avatar-empty-visual span:nth-child(2) {
  transform: translate(9px, 4px) rotate(5deg);
  background: var(--bg-sunken);
}

.avatar-empty-visual span:nth-child(3) {
  transform: translate(-7px, 2px) rotate(-4deg);
  border-color: var(--brand-line);
  background:
    linear-gradient(150deg, var(--brand-soft) 0%, transparent 62%),
    var(--bg-elevated);
}

.avatar-empty-visual span:nth-child(3)::after {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: inherit;
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 500;
  line-height: 1;
  color: var(--brand-hover);
  content: '+';
}

.avatar-empty-copy {
  flex: 1;
  min-width: 0;
}

.avatar-empty-copy h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}

.avatar-empty-copy p {
  margin: 4px 0 0;
  max-width: 52ch;
  font-size: 12px;
  line-height: 1.65;
  color: var(--text-secondary);
}

/* ---------- 新建档案弹窗 ---------- */

.avatar-form {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.field-label {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.field-label small {
  font-size: 11px;
  font-weight: 400;
  color: var(--text-tertiary);
}

.field-hint {
  margin: 0;
  font-size: 11px;
  line-height: 1.55;
  color: var(--text-tertiary);
}

.field-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--sp-3);
}

.upload-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-3);
}

.upload-slot {
  position: relative;
  min-width: 0;
}

.upload-trigger {
  position: relative;
  display: flex;
  flex-direction: column;
  width: 100%;
  aspect-ratio: 4 / 5;
  padding: 0;
  overflow: hidden;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  color: var(--text-secondary);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast);
}

.upload-trigger:hover:not(:disabled) {
  border-color: var(--brand-line);
  background: var(--bg-elevated);
}

.upload-trigger:focus-visible,
.upload-clear:focus-visible,
.avatar-tile-foot :deep(.n-button):focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.upload-slot.has-file .upload-trigger {
  border-style: solid;
  border-color: var(--border-subtle);
  background: var(--bg-elevated);
}

.upload-preview {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.upload-empty {
  display: flex;
  flex: 1;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 5px;
  padding: var(--sp-3);
  text-align: center;
}

.upload-empty b {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.upload-empty small {
  font-size: 11px;
  line-height: 1.45;
  color: var(--text-tertiary);
}

.upload-caption {
  position: absolute;
  right: 0;
  bottom: 0;
  left: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 18px 9px 8px;
  background: linear-gradient(to top, var(--bg-panel) 35%, transparent 100%);
  text-align: left;
}

.upload-caption b {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.upload-caption small {
  overflow: hidden;
  font-size: 10px;
  color: var(--text-tertiary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.upload-clear {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 1px solid var(--border-subtle);
  border-radius: 50%;
  background: var(--scrim);
  color: var(--text-primary);
  cursor: pointer;
}

.upload-clear:hover {
  background: var(--bg-elevated);
}

.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}

.file-input {
  display: none;
}

/* ---------- 默认音色选择 ---------- */

.voice-trigger {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 34px;
  padding: 0 10px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  color: var(--text-tertiary);
  font: inherit;
  font-size: 13px;
  text-align: left;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast),
    color var(--transition-fast);
}

.voice-trigger:hover:not(:disabled) {
  border-color: var(--brand-line);
  background: var(--bg-elevated);
}

.voice-trigger.has-value {
  color: var(--text-primary);
}

.voice-trigger:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.voice-trigger:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.voice-trigger-icon {
  flex: none;
  color: var(--brand-hover);
  opacity: 0.85;
}

.voice-trigger-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.voice-trigger-caret {
  flex: none;
  color: var(--text-tertiary);
}

@media (max-width: 900px) {
  .avatar-empty {
    flex-wrap: wrap;
  }
}

@media (max-width: 640px) {
  .avatar-head {
    flex-wrap: wrap;
  }

  .avatar-empty {
    flex-direction: column;
    align-items: flex-start;
    gap: var(--sp-4);
  }

  .avatar-empty-copy {
    flex: none;
  }

  .field-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 480px) {
  .upload-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .upload-trigger {
    aspect-ratio: 16 / 9;
  }
}

@media (prefers-reduced-motion: reduce) {
  .avatar-tile,
  .avatar-tile-img,
  .upload-trigger,
  .avatar-tile-create {
    transition: none;
  }

  .avatar-tile:hover {
    transform: none;
  }

  .avatar-tile:hover .avatar-tile-img {
    transform: none;
  }
}
</style>
