<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { NAlert, NButton, NIcon, NInput, NSpin, useMessage } from 'naive-ui'
import { CloudUploadOutline, RefreshOutline } from '@vicons/ionicons5'
import {
  avatarImageUrl,
  createAvatar,
  deleteAvatar,
  listAvatars,
} from '@/api/digitalAvatars'
import type { AvatarImageSlot, AvatarProfile, AvatarStatus } from '@/api/digitalAvatars'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const props = withDefaults(defineProps<{
  selectedId?: string | null
}>(), {
  selectedId: null,
})

const emit = defineEmits<{
  select: [profile: AvatarProfile | null]
}>()

const message = useMessage()
const confirm = useConfirmDialog()

const avatars = ref<AvatarProfile[]>([])
const loading = ref(false)
const loadError = ref('')
const submitting = ref(false)

const form = reactive({
  name: '',
  visual_prompt: '',
  voice_library_id: '',
  composite: null as File | null,
  portrait: null as File | null,
  default_scene: null as File | null,
})

const compositeInput = ref<HTMLInputElement | null>(null)
const portraitInput = ref<HTMLInputElement | null>(null)
const defaultSceneInput = ref<HTMLInputElement | null>(null)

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
  const parts: string[] = []
  if (item.has_composite) parts.push('完整画面')
  if (item.has_portrait) parts.push('人物图')
  if (item.has_default_scene) parts.push('场景')
  return parts.length ? parts.join(' · ') : '无素材'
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

function pickFile(slot: AvatarImageSlot, event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  if (slot === 'composite') form.composite = file
  else if (slot === 'portrait') form.portrait = file
  else form.default_scene = file
}

function fileName(slot: AvatarImageSlot): string {
  const file = slot === 'composite' ? form.composite : slot === 'portrait' ? form.portrait : form.default_scene
  return file?.name ?? ''
}

function triggerFile(slot: AvatarImageSlot): void {
  if (slot === 'composite') compositeInput.value?.click()
  else if (slot === 'portrait') portraitInput.value?.click()
  else defaultSceneInput.value?.click()
}

function resetForm(): void {
  form.name = ''
  form.visual_prompt = ''
  form.voice_library_id = ''
  form.composite = null
  form.portrait = null
  form.default_scene = null
  if (compositeInput.value) compositeInput.value.value = ''
  if (portraitInput.value) portraitInput.value.value = ''
  if (defaultSceneInput.value) defaultSceneInput.value.value = ''
}

async function submit(): Promise<void> {
  if (submitting.value) return
  const name = form.name.trim()
  if (!name) {
    message.warning('请填写档案名称')
    return
  }
  if (!form.composite && !form.portrait) {
    message.warning('请至少上传人物完整画面或人物身份图')
    return
  }
  submitting.value = true
  try {
    await createAvatar({
      name,
      visual_prompt: form.visual_prompt.trim() || undefined,
      voice_library_id: form.voice_library_id.trim() || undefined,
      composite: form.composite,
      portrait: form.portrait,
      default_scene: form.default_scene,
    })
    message.success('数字人档案已创建')
    resetForm()
    await loadAvatars()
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

onMounted(() => {
  void loadAvatars()
})
</script>

<template>
  <section class="panel-card avatar-panel" aria-label="数字人档案库">
    <header class="avatar-head">
      <h2 class="card-title">数字人档案库</h2>
      <NButton size="small" quaternary :loading="loading" @click="loadAvatars">
        <template #icon><NIcon :component="RefreshOutline" :size="15" /></template>
        刷新
      </NButton>
    </header>

    <div class="avatar-body">
      <div class="avatar-list-wrap">
        <NSpin :show="loading">
          <NAlert v-if="loadError" type="error" :show-icon="false">
            {{ loadError }}
            <NButton size="tiny" text @click="loadAvatars">重试</NButton>
          </NAlert>
          <div v-else-if="avatars.length" class="avatar-list">
            <article
              v-for="item in avatars"
              :key="item.id"
              class="avatar-card"
              :class="{ active: item.id === selectedId }"
            >
              <img
                v-if="thumbUrl(item)"
                class="avatar-thumb"
                :src="thumbUrl(item)"
                :alt="`${item.name} 缩略图`"
              />
              <span v-else class="avatar-thumb is-empty" aria-hidden="true">无图</span>
              <div class="avatar-card-info">
                <strong class="avatar-name" :title="item.name">{{ item.name }}</strong>
                <span class="avatar-summary">{{ statusLabel(item) }} · {{ assetSummary(item) }}</span>
              </div>
              <div class="avatar-card-actions">
                <NButton size="small" :type="item.id === selectedId ? 'primary' : 'default'" @click="emit('select', item)">
                  使用
                </NButton>
                <NButton size="small" tertiary @click="archive(item)">归档</NButton>
              </div>
            </article>
          </div>
          <p v-else class="avatar-empty">暂无数字人档案，可在右侧新建。</p>
        </NSpin>
      </div>

      <form class="avatar-form" @submit.prevent="submit">
        <h3 class="form-title">新建档案</h3>
        <label class="field">
          <span>档案名称</span>
          <NInput v-model:value="form.name" size="small" maxlength="60" placeholder="如：知识主播 · 小夏" />
        </label>
        <div class="field">
          <span>人物图片（完整画面与身份图至少上传一项）</span>
          <div class="file-row">
            <input
              ref="compositeInput"
              type="file"
              accept=".jpg,.jpeg,.png,.webp"
              class="file-input"
              @change="pickFile('composite', $event)"
            />
            <NButton size="small" secondary @click="triggerFile('composite')">
              <template #icon><NIcon :component="CloudUploadOutline" :size="15" /></template>
              人物完整画面
            </NButton>
            <span class="file-name">{{ fileName('composite') || '未选择' }}</span>
          </div>
          <div class="file-row">
            <input
              ref="portraitInput"
              type="file"
              accept=".jpg,.jpeg,.png,.webp"
              class="file-input"
              @change="pickFile('portrait', $event)"
            />
            <NButton size="small" secondary @click="triggerFile('portrait')">
              <template #icon><NIcon :component="CloudUploadOutline" :size="15" /></template>
              人物身份图
            </NButton>
            <span class="file-name">{{ fileName('portrait') || '未选择' }}</span>
          </div>
          <div class="file-row">
            <input
              ref="defaultSceneInput"
              type="file"
              accept=".jpg,.jpeg,.png,.webp"
              class="file-input"
              @change="pickFile('default_scene', $event)"
            />
            <NButton size="small" secondary @click="triggerFile('default_scene')">
              <template #icon><NIcon :component="CloudUploadOutline" :size="15" /></template>
              场景基线
            </NButton>
            <span class="file-name">{{ fileName('default_scene') || '未选择' }}</span>
          </div>
        </div>
        <label class="field">
          <span>外观描述</span>
          <NInput v-model:value="form.visual_prompt" size="small" maxlength="200" placeholder="可选，如：短发、米色针织衫" />
        </label>
        <label class="field">
          <span>音色 ID</span>
          <NInput v-model:value="form.voice_library_id" size="small" placeholder="可选，留空则使用默认音色" />
        </label>
        <div class="form-actions">
          <NButton size="small" type="primary" attr-type="submit" :loading="submitting">创建档案</NButton>
        </div>
      </form>
    </div>
  </section>
</template>

<style scoped>
.avatar-panel { min-width: 0; margin-bottom: var(--sp-4); }
.avatar-head { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); margin-bottom: var(--sp-3); }
.avatar-head .card-title { margin: 0; font-family: var(--font-display); font-size: 16px; font-weight: 600; color: var(--text-primary); }
.avatar-body { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 360px); gap: var(--sp-4); align-items: start; }
.avatar-list-wrap { min-width: 0; }
.avatar-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: var(--sp-2); max-height: 320px; overflow-y: auto; }
.avatar-card { display: flex; align-items: center; gap: var(--sp-2); min-width: 0; padding: 8px; border: 1px solid var(--border-subtle); border-radius: var(--radius-md); background: var(--bg-panel); }
.avatar-card.active { border-color: var(--brand-primary); background: var(--brand-soft); }
.avatar-thumb { flex: none; width: 44px; height: 44px; border-radius: var(--radius); object-fit: cover; background: var(--bg-elevated, var(--bg-panel)); }
.avatar-thumb.is-empty { display: flex; align-items: center; justify-content: center; border: 1px dashed var(--border-subtle); font-size: 10px; color: var(--text-tertiary); }
.avatar-card-info { display: flex; flex: 1; flex-direction: column; gap: 2px; min-width: 0; }
.avatar-name { overflow: hidden; font-size: 13px; color: var(--text-primary); text-overflow: ellipsis; white-space: nowrap; }
.avatar-summary { overflow: hidden; font-size: 11px; color: var(--text-tertiary); text-overflow: ellipsis; white-space: nowrap; }
.avatar-card-actions { display: flex; flex: none; flex-direction: column; gap: 4px; }
.avatar-empty { margin: 0; padding: 24px 12px; border: 1px dashed var(--border-subtle); border-radius: var(--radius-md); font-size: 12px; text-align: center; color: var(--text-tertiary); }
.avatar-form { display: flex; flex-direction: column; gap: var(--sp-2); min-width: 0; padding-left: var(--sp-4); border-left: 1px solid var(--border-subtle); }
.form-title { margin: 0; font-size: 13px; font-weight: 600; color: var(--text-primary); }
.field { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.field > span { font-size: 12px; font-weight: 500; color: var(--text-secondary); }
.file-input { display: none; }
.file-row { display: flex; align-items: center; gap: var(--sp-2); min-width: 0; }
.file-name { overflow: hidden; flex: 1; font-size: 11px; color: var(--text-tertiary); text-overflow: ellipsis; white-space: nowrap; }
.form-actions { display: flex; justify-content: flex-end; margin-top: 2px; }
@media (max-width: 1100px) {
  .avatar-body { grid-template-columns: minmax(0, 1fr); }
  .avatar-form { padding-left: 0; padding-top: var(--sp-3); border-top: 1px solid var(--border-subtle); border-left: none; }
  .avatar-card-actions { flex-direction: row; }
}
</style>
