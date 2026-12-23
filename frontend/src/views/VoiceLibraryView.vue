<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import {
  NAlert,
  NButton,
  NIcon,
  NInput,
  NSelect,
  NSpin,
  NTag,
  useMessage,
} from 'naive-ui'
import { AddOutline, ArrowBackOutline, CreateOutline, TrashOutline } from '@vicons/ionicons5'
import {
  deleteVoiceLibraryItem,
  getVoiceCapabilities,
  listVoiceLibrary,
  updateVoiceLibraryItem,
  voiceGenderLabel,
  voiceSourceLabel,
  voiceStatusLabel,
  type VoiceLibraryItem,
  type VoiceSource,
} from '@/api/voiceLibrary'
import VoiceEditorModal from '@/components/voices/VoiceEditorModal.vue'
import VoicePreviewControls from '@/components/voices/VoicePreviewControls.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const router = useRouter()
const message = useMessage()
const confirm = useConfirmDialog()
const queryClient = useQueryClient()
const query = useQuery({ queryKey: ['voice-library'], queryFn: listVoiceLibrary })
const capabilitiesQuery = useQuery({ queryKey: ['voice-library-capabilities'], queryFn: getVoiceCapabilities })
const keyword = ref('')
const sourceFilter = ref<string | null>(null)
const genderFilter = ref<string | null>(null)
const languageFilter = ref<string | null>(null)
const styleFilter = ref<string | null>(null)
const statusFilter = ref<string | null>(null)
const editorVisible = ref(false)
const editingVoice = ref<VoiceLibraryItem | null>(null)
const initialSource = ref<VoiceSource>('preset')
const customVoiceId = ref<string | null>(null)
const customTexts = ref<Record<string, string>>({})
const deletingId = ref<string | null>(null)
const togglingId = ref<string | null>(null)
const operationError = ref('')

const sourceOptions = [
  { label: '预设音色', value: 'preset' },
  { label: '声音设计', value: 'design' },
  { label: '声音克隆', value: 'clone' },
]
const genderOptions = [
  { label: '女声', value: 'female' },
  { label: '男声', value: 'male' },
  { label: '中性', value: 'neutral' },
]
const statusOptions = [
  { label: '已启用', value: 'enabled' },
  { label: '已停用', value: 'disabled' },
  { label: '草稿', value: 'draft' },
  { label: '处理中', value: 'processing' },
  { label: '失败', value: 'failed' },
]
const allItems = computed(() => query.data.value?.items ?? [])
const languageOptions = computed(() => [...new Set(allItems.value.map((item) => item.language).filter(Boolean) as string[])].map((value) => ({ label: value === 'Chinese' ? '中文' : value === 'English' ? '英文' : value, value })))
const styleOptions = computed(() => [...new Set(allItems.value.map((item) => item.style).filter(Boolean) as string[])].map((value) => ({ label: value, value })))
const filteredItems = computed(() => {
  const search = keyword.value.trim().toLowerCase()
  return allItems.value.filter((item) => {
    const searchable = `${item.name} ${item.description ?? ''} ${item.style ?? ''}`.toLowerCase()
    const gender = item.gender || item.gender_presentation || ''
    const status = item.enabled === false ? 'disabled' : item.status || 'enabled'
    return (!search || searchable.includes(search))
      && (!sourceFilter.value || item.source === sourceFilter.value)
      && (!genderFilter.value || gender === genderFilter.value)
      && (!languageFilter.value || item.language === languageFilter.value)
      && (!styleFilter.value || item.style === styleFilter.value)
      && (!statusFilter.value || status === statusFilter.value)
  })
})
const unavailableSources = computed(() => sourceOptions.filter((option) => capabilitiesQuery.data.value?.[option.value as VoiceSource]?.available === false))
const anyAvailable = computed(() => {
  if (!capabilitiesQuery.data.value) return true
  return sourceOptions.some((option) => capabilitiesQuery.data.value?.[option.value as VoiceSource]?.available !== false)
})
const hasFilters = computed(() => Boolean(keyword.value || sourceFilter.value || genderFilter.value || languageFilter.value || styleFilter.value || statusFilter.value))

function refresh() {
  void queryClient.invalidateQueries({ queryKey: ['voice-library'] })
}
function openCreate(source: VoiceSource = 'preset') {
  editingVoice.value = null
  initialSource.value = source
  editorVisible.value = true
}
function openEdit(voice: VoiceLibraryItem) {
  editingVoice.value = voice
  editorVisible.value = true
}
function clearFilters() {
  keyword.value = ''
  sourceFilter.value = null
  genderFilter.value = null
  languageFilter.value = null
  styleFilter.value = null
  statusFilter.value = null
}
async function toggleVoice(voice: VoiceLibraryItem) {
  togglingId.value = voice.id
  operationError.value = ''
  const enabled = voice.enabled === false || voice.status === 'disabled'
  try {
    await updateVoiceLibraryItem(voice.id, { enabled, status: enabled ? 'enabled' : 'disabled' })
    message.success(enabled ? '音色已启用' : '音色已停用')
    refresh()
  } catch (error) {
    operationError.value = error instanceof Error ? error.message : '状态更新失败'
  } finally {
    togglingId.value = null
  }
}
function removeVoice(voice: VoiceLibraryItem) {
  confirm({
    title: '删除音色',
    message: `确定删除「${voice.name}」吗？已被作品引用的音色不能删除。`,
    impact: ['删除后不可恢复', '已生成的历史音频不受影响'],
    confirmText: '删除',
    danger: true,
    onConfirm: async () => {
      deletingId.value = voice.id
      operationError.value = ''
      try {
        const result = await deleteVoiceLibraryItem(voice.id)
        if (!result.deleted) {
          refresh()
          throw new Error('该音色已被作品引用，禁止删除，已保持为停用状态')
        }
        message.success('音色已删除')
        refresh()
      } catch (error) {
        operationError.value = error instanceof Error ? error.message : '删除失败'
        message.error(operationError.value)
      } finally {
        deletingId.value = null
      }
    },
  })
}
function installGuide(source: VoiceSource) {
  const capabilities = capabilitiesQuery.data.value
  const cap = capabilities?.[source]
  return cap?.install_guide || cap?.install_instructions || cap?.reason || capabilities?.install_guide || capabilities?.install_instructions || '请在设置中安装并启用对应语音模型。'
}
</script>

<template>
  <section class="page voice-library-page">
    <header class="library-head">
      <div class="head-title">
        <NButton quaternary circle size="small" aria-label="返回" @click="router.back()">
          <template #icon><NIcon :component="ArrowBackOutline" :size="18" /></template>
        </NButton>
        <div>
          <h1 class="page-title">音色库</h1>
          <p class="page-subtitle">统一管理预设、声音设计与克隆音色，供角色配音和口播创作复用。</p>
        </div>
      </div>
      <NButton type="primary" :disabled="!anyAvailable" @click="openCreate()">
        <template #icon><NIcon :component="AddOutline" /></template>
        新建音色
      </NButton>
    </header>

    <NAlert v-if="unavailableSources.length" type="warning" class="library-alert" title="部分声音模型不可用">
      <p v-for="item in unavailableSources" :key="item.value">{{ item.label }}：{{ installGuide(item.value as VoiceSource) }}</p>
    </NAlert>
    <NAlert v-if="operationError" type="error" class="library-alert" closable @close="operationError = ''">
      {{ operationError }}
    </NAlert>

    <section class="filter-panel" aria-label="音色筛选">
      <NInput v-model:value="keyword" class="search-input" clearable placeholder="搜索名称、描述或风格" />
      <NSelect v-model:value="sourceFilter" clearable placeholder="全部来源" :options="sourceOptions" />
      <NSelect v-model:value="genderFilter" clearable placeholder="全部性别" :options="genderOptions" />
      <NSelect v-model:value="languageFilter" clearable placeholder="全部语言" :options="languageOptions" />
      <NSelect v-model:value="styleFilter" clearable placeholder="全部风格" :options="styleOptions" />
      <NSelect v-model:value="statusFilter" clearable placeholder="全部状态" :options="statusOptions" />
    </section>

    <NSpin :show="query.isLoading.value">
      <NAlert v-if="query.isError.value" type="error" title="音色库加载失败">
        {{ query.error.value?.message }}
        <NButton size="small" secondary @click="query.refetch()">重试</NButton>
      </NAlert>
      <EmptyState
        v-else-if="!filteredItems.length"
        :title="hasFilters ? '没有匹配的音色' : '音色库还是空的'"
        :description="hasFilters ? '调整搜索词或清除筛选后再试。' : '从模型预设开始，或创建自己的设计、克隆音色。'"
        :action-text="hasFilters ? '清除筛选' : '新建音色'"
        @action="hasFilters ? clearFilters() : openCreate()"
      />
      <div v-else class="voice-grid">
        <article v-for="voice in filteredItems" :key="voice.id" class="voice-card" :class="{ disabled: voice.enabled === false || voice.status === 'disabled' }">
          <header class="voice-card-head">
            <div class="voice-identity">
              <span class="voice-initial" aria-hidden="true">{{ voice.name.trim().slice(0, 1) || '音' }}</span>
              <div><h2>{{ voice.name }}</h2><span>{{ voiceSourceLabel(voice.source) }}</span></div>
            </div>
            <NTag size="small" :bordered="false" :type="voice.enabled === false || voice.status === 'disabled' ? 'default' : voice.status === 'failed' ? 'error' : 'success'">
              {{ voiceStatusLabel(voice) }}
            </NTag>
          </header>

          <div class="voice-metadata">
            <span>{{ voiceGenderLabel(voice) }}</span>
            <span>{{ voice.language || '未标注语言' }}</span>
            <span>{{ voice.style || '通用风格' }}</span>
          </div>
          <p class="voice-description">{{ voice.description || voice.design_prompt || '暂无音色描述' }}</p>
          <NAlert v-if="voice.available === false" type="warning" size="small" :show-icon="false">
            模型不可用。{{ installGuide(voice.source) }}
          </NAlert>

          <div class="standard-preview">
            <VoicePreviewControls :voice="voice" :disabled="voice.available === false" button-label="标准试听" />
          </div>
          <div v-if="customVoiceId === voice.id" class="custom-preview">
            <NInput
              v-model:value="customTexts[voice.id]"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 4 }"
              maxlength="500"
              show-count
              placeholder="输入想试听的文案，不超过 500 字"
            />
            <VoicePreviewControls
              :voice="voice"
              :text="customTexts[voice.id]"
              :disabled="voice.available === false || !customTexts[voice.id]?.trim()"
              button-label="试听自定义文案"
            />
          </div>

          <footer class="voice-card-actions">
            <NButton size="small" quaternary @click="customVoiceId = customVoiceId === voice.id ? null : voice.id">
              {{ customVoiceId === voice.id ? '收起文案' : '自定义文案' }}
            </NButton>
            <div>
              <NButton size="small" quaternary title="编辑资料" aria-label="编辑资料" @click="openEdit(voice)">
                <template #icon><NIcon :component="CreateOutline" /></template>
              </NButton>
              <NButton size="small" quaternary :loading="togglingId === voice.id" @click="toggleVoice(voice)">
                {{ voice.enabled === false || voice.status === 'disabled' ? '启用' : '停用' }}
              </NButton>
              <NButton size="small" quaternary title="删除音色" aria-label="删除音色" :loading="deletingId === voice.id" @click="removeVoice(voice)">
                <template #icon><NIcon :component="TrashOutline" /></template>
              </NButton>
            </div>
          </footer>
        </article>
      </div>
    </NSpin>

    <VoiceEditorModal v-model:show="editorVisible" :voice="editingVoice" :initial-source="initialSource" @saved="refresh" />
  </section>
</template>

<style scoped>
.voice-library-page { min-height: calc(100vh - var(--app-header-height, 64px)); }
.library-head { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 20px; }
.head-title { display: flex; align-items: flex-start; gap: 8px; min-width: 0; }
.head-title .page-subtitle { max-width: 64ch; }
.library-alert { margin-bottom: 16px; }
.library-alert p { margin: 3px 0; }
.filter-panel { display: grid; grid-template-columns: minmax(210px, 1.6fr) repeat(5, minmax(112px, 1fr)); gap: 8px; margin-bottom: 20px; padding: 12px; border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); background: var(--bg-panel); }
.voice-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }
.voice-card { display: flex; flex-direction: column; min-width: 0; padding: 18px; border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); background: var(--bg-panel); box-shadow: var(--card-sheen); }
.voice-card.disabled { background: var(--bg-sunken); }
.voice-card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.voice-identity { display: flex; align-items: center; gap: 10px; min-width: 0; }
.voice-initial { display: inline-flex; align-items: center; justify-content: center; width: 38px; height: 38px; flex: none; border-radius: var(--radius-md); color: var(--brand-primary); background: var(--brand-soft); font-family: var(--font-display); font-size: 18px; font-weight: 600; }
.voice-identity h2 { margin: 0; overflow: hidden; font-family: var(--font-display); font-size: 16px; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
.voice-identity div > span { display: block; margin-top: 2px; font-size: 11px; color: var(--text-tertiary); }
.voice-metadata { display: flex; flex-wrap: wrap; gap: 6px 14px; margin: 16px 0 10px; font-size: 12px; color: var(--text-secondary); }
.voice-metadata span + span { position: relative; }
.voice-metadata span + span::before { position: absolute; left: -8px; content: '·'; color: var(--text-tertiary); }
.voice-description { min-height: 42px; margin: 0 0 14px; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; font-size: 12px; line-height: 1.7; color: var(--text-tertiary); }
.standard-preview, .custom-preview { padding-top: 12px; border-top: 1px solid var(--border-subtle); }
.custom-preview { display: flex; flex-direction: column; gap: 10px; margin-top: 12px; }
.voice-card-actions { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: auto; padding-top: 16px; }
.voice-card-actions > div { display: flex; align-items: center; }
@media (max-width: 1260px) { .filter-panel { grid-template-columns: repeat(3, minmax(0, 1fr)); } .search-input { grid-column: span 3; } .voice-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 680px) {
  .library-head { align-items: flex-start; }
  .head-title .page-subtitle { display: none; }
  .filter-panel { grid-template-columns: repeat(2, minmax(0, 1fr)); padding: 10px; }
  .search-input { grid-column: span 2; }
  .voice-grid { grid-template-columns: 1fr; gap: 12px; }
  .voice-card { padding: 16px; }
}
@media (max-width: 390px) { .filter-panel { grid-template-columns: 1fr; } .search-input { grid-column: auto; } .library-head { flex-wrap: wrap; } }
</style>
