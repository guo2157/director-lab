<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import {
  NAlert,
  NButton,
  NCollapseTransition,
  NIcon,
  NInput,
  NSelect,
  NSpin,
  NSwitch,
  NTag,
  useMessage,
} from 'naive-ui'
import {
  AddOutline,
  ArrowBackOutline,
  ChevronDownOutline,
  CreateOutline,
  FingerPrintOutline,
  MicOutline,
  SearchOutline,
  SparklesOutline,
  TrashOutline,
} from '@vicons/ionicons5'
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
const sourceTabs = computed(() => [
  { label: '全部音色', value: null, count: allItems.value.length },
  ...sourceOptions.map((option) => ({
    ...option,
    count: allItems.value.filter((item) => item.source === option.value).length,
  })),
])
const LANGUAGE_LABELS: Record<string, string> = { Chinese: '中文', English: '英文', Japanese: '日语', Korean: '韩语' }
const LANGUAGE_ALIASES: Record<string, string> = {
  中文: 'Chinese', 普通话: 'Chinese', 国语: 'Chinese', 粤语: 'Chinese',
  英文: 'English', 英语: 'English', 日文: 'Japanese', 日语: 'Japanese',
  韩文: 'Korean', 韩语: 'Korean',
}
/** 语言归一码：库里既有 English 枚举码也有「中文 / 中文（京腔）」中文写法，统一归到语种码做筛选 */
function canonicalLanguage(value?: string | null): string {
  const raw = (value ?? '').trim()
  if (!raw) return ''
  const base = raw.split(/[（(]/)[0].trim()
  if (LANGUAGE_ALIASES[base]) return LANGUAGE_ALIASES[base]
  const lower = base.toLowerCase()
  return lower ? lower.charAt(0).toUpperCase() + lower.slice(1) : ''
}
const languageOptions = computed(() =>
  [...new Set(allItems.value.map((item) => canonicalLanguage(item.language)).filter(Boolean))]
    .map((key) => ({ label: LANGUAGE_LABELS[key] ?? key, value: key })),
)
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
      && (!languageFilter.value || canonicalLanguage(item.language) === languageFilter.value)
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
function isVoiceEnabled(voice: VoiceLibraryItem) {
  return voice.enabled !== false && voice.status !== 'disabled'
}
function voiceSourceIcon(source: VoiceSource) {
  if (source === 'design') return SparklesOutline
  if (source === 'clone') return FingerPrintOutline
  return MicOutline
}
function voiceLanguageLabel(voice: VoiceLibraryItem) {
  const raw = (voice.language ?? '').trim()
  if (!raw) return '未标注语言'
  // 带口音修饰的原文（中文（京腔）/ 英文（美式））按原文展示，其余映射为中文标签
  if (raw.includes('（') || raw.includes('(')) return raw
  return LANGUAGE_LABELS[canonicalLanguage(raw)] ?? raw
}
async function setVoiceEnabled(voice: VoiceLibraryItem, enabled: boolean) {
  togglingId.value = voice.id
  operationError.value = ''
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
        <NButton class="back-button" quaternary circle aria-label="返回" @click="router.back()">
          <template #icon><NIcon :component="ArrowBackOutline" :size="18" /></template>
        </NButton>
        <h1 class="page-title">音色库</h1>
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

    <nav class="source-nav" aria-label="音色来源">
      <button
        v-for="tab in sourceTabs"
        :key="tab.value ?? 'all'"
        type="button"
        class="source-tab"
        :class="{ active: sourceFilter === tab.value }"
        :aria-pressed="sourceFilter === tab.value"
        @click="sourceFilter = tab.value"
      >
        <span>{{ tab.label }}</span>
        <span class="source-count">{{ tab.count }}</span>
      </button>
    </nav>

    <section class="filter-panel" aria-label="音色筛选">
      <NInput v-model:value="keyword" class="search-input" clearable placeholder="搜索名称、描述或风格">
        <template #prefix><NIcon :component="SearchOutline" :size="16" /></template>
      </NInput>
      <NSelect v-model:value="genderFilter" clearable placeholder="全部性别" :options="genderOptions" />
      <NSelect v-model:value="languageFilter" clearable placeholder="全部语言" :options="languageOptions" />
      <NSelect v-model:value="styleFilter" clearable placeholder="全部风格" :options="styleOptions" />
      <NSelect v-model:value="statusFilter" clearable placeholder="全部状态" :options="statusOptions" />
    </section>

    <div v-if="!query.isLoading.value && !query.isError.value && allItems.length" class="results-meta" aria-live="polite">
      <span>当前显示 <strong>{{ filteredItems.length }}</strong> 个音色</span>
      <NButton v-if="hasFilters" text type="primary" size="small" @click="clearFilters">清除筛选</NButton>
    </div>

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
        <article v-for="voice in filteredItems" :key="voice.id" class="voice-card" :class="{ disabled: !isVoiceEnabled(voice) }">
          <header class="voice-card-head">
            <div class="voice-identity">
              <span class="voice-initial" aria-hidden="true">{{ voice.name.trim().slice(0, 1) || '音' }}</span>
              <div class="voice-heading">
                <h2 :title="voice.name">{{ voice.name }}</h2>
                <span><NIcon :component="voiceSourceIcon(voice.source)" :size="12" />{{ voiceSourceLabel(voice.source) }}</span>
              </div>
            </div>
            <NTag
              class="voice-status"
              size="small"
              :bordered="false"
              :type="!isVoiceEnabled(voice) ? 'default' : voice.status === 'failed' ? 'error' : 'success'"
            >
              {{ voiceStatusLabel(voice) }}
            </NTag>
          </header>

          <div class="voice-metadata">
            <span>{{ voiceGenderLabel(voice) }}</span>
            <span>{{ voiceLanguageLabel(voice) }}</span>
            <span>{{ voice.style || '通用风格' }}</span>
          </div>
          <p class="voice-description">{{ voice.description || voice.design_prompt || '暂无音色描述' }}</p>
          <NAlert v-if="voice.available === false" type="warning" size="small" :show-icon="false">
            模型不可用。{{ installGuide(voice.source) }}
          </NAlert>

          <div class="standard-preview">
            <span class="preview-label">标准试听</span>
            <VoicePreviewControls :voice="voice" :disabled="voice.available === false" button-label="播放标准试听" block />
          </div>
          <NCollapseTransition>
            <div v-if="customVoiceId === voice.id" class="custom-preview">
              <NInput
                v-model:value="customTexts[voice.id]"
                type="textarea"
                :autosize="{ minRows: 3, maxRows: 5 }"
                maxlength="500"
                show-count
                placeholder="输入想试听的文案，不超过 500 字"
              />
              <VoicePreviewControls
                :voice="voice"
                :text="customTexts[voice.id]"
                :disabled="voice.available === false || !customTexts[voice.id]?.trim()"
                button-label="生成并试听"
                block
              />
            </div>
          </NCollapseTransition>

          <footer class="voice-card-actions">
            <NButton
              class="custom-preview-trigger"
              size="small"
              quaternary
              :aria-expanded="customVoiceId === voice.id"
              @click="customVoiceId = customVoiceId === voice.id ? null : voice.id"
            >
              {{ customVoiceId === voice.id ? '收起试听文案' : '自定义试听' }}
              <template #icon>
                <NIcon class="custom-chevron" :class="{ expanded: customVoiceId === voice.id }" :component="ChevronDownOutline" />
              </template>
            </NButton>
            <div class="voice-management">
              <NButton size="small" quaternary circle title="编辑资料" :aria-label="`编辑 ${voice.name}`" @click="openEdit(voice)">
                <template #icon><NIcon :component="CreateOutline" :size="16" /></template>
              </NButton>
              <NSwitch
                size="small"
                :value="isVoiceEnabled(voice)"
                :loading="togglingId === voice.id"
                :aria-label="`${isVoiceEnabled(voice) ? '停用' : '启用'} ${voice.name}`"
                @update:value="setVoiceEnabled(voice, $event)"
              />
              <NButton class="delete-button" size="small" quaternary circle title="删除音色" :aria-label="`删除 ${voice.name}`" :loading="deletingId === voice.id" @click="removeVoice(voice)">
                <template #icon><NIcon :component="TrashOutline" :size="16" /></template>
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
.library-head { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-4); margin-bottom: var(--sp-6); }
.head-title { display: flex; align-items: center; gap: var(--sp-3); min-width: 0; }
.back-button { flex: none; border: 1px solid var(--border-subtle); background: var(--bg-panel); }
.head-title .page-title { margin: 0; font-size: 28px; line-height: 1.2; letter-spacing: -.02em; }
.library-alert { margin-bottom: var(--sp-4); }
.library-alert p { margin: 3px 0; }
.source-nav { display: flex; width: fit-content; max-width: 100%; gap: var(--sp-1); margin-bottom: var(--sp-3); padding: var(--sp-1); overflow-x: auto; border: 1px solid var(--border-subtle); border-radius: var(--radius-md); background: var(--bg-sunken); }
.source-tab { display: inline-flex; align-items: center; justify-content: center; gap: var(--sp-2); min-height: 34px; padding: 6px 14px; border: 0; border-radius: var(--radius); color: var(--text-secondary); background: transparent; font: inherit; font-size: 13px; white-space: nowrap; cursor: pointer; transition: color var(--transition-fast), background var(--transition-fast); }
.source-tab:hover { color: var(--text-primary); background: var(--overlay-hover); }
.source-tab.active { color: var(--text-primary); background: var(--bg-elevated); box-shadow: var(--card-sheen-strong); }
.source-tab:focus-visible { outline: none; box-shadow: var(--focus-ring); }
.source-count { min-width: 20px; padding: 0 5px; border-radius: var(--radius-pill); color: var(--text-tertiary); background: var(--neutral-soft); font-family: var(--font-mono); font-size: 10px; line-height: 18px; text-align: center; }
.source-tab.active .source-count { color: var(--brand-primary); background: var(--brand-soft); }
.filter-panel { display: grid; grid-template-columns: minmax(240px, 1.8fr) repeat(4, minmax(124px, 1fr)); gap: var(--sp-2); margin-bottom: var(--sp-3); }
.search-input :deep(.n-input__prefix) { color: var(--text-tertiary); }
.results-meta { display: flex; align-items: center; justify-content: space-between; min-height: 30px; margin-bottom: var(--sp-3); color: var(--text-tertiary); font-size: 12px; }
.results-meta strong { margin: 0 3px; color: var(--text-secondary); font-family: var(--font-mono); font-weight: 500; }
.voice-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--sp-4); }
.voice-card { display: flex; flex-direction: column; min-width: 0; padding: var(--sp-5); overflow: hidden; border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); background: var(--bg-panel); box-shadow: var(--card-sheen); transition: border-color var(--transition-base); }
.voice-card:hover { border-color: var(--border-strong); }
.voice-card.disabled { background: var(--bg-sunken); }
.voice-card.disabled .voice-initial { color: var(--text-tertiary); background: var(--neutral-soft); }
.voice-card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--sp-3); }
.voice-identity { display: flex; align-items: center; gap: var(--sp-3); min-width: 0; }
.voice-initial { display: inline-flex; align-items: center; justify-content: center; width: 44px; height: 44px; flex: none; border: 1px solid var(--brand-line); border-radius: 50%; color: var(--brand-primary); background: var(--brand-soft); font-family: var(--font-display); font-size: 20px; font-weight: 600; }
.voice-heading { min-width: 0; }
.voice-heading h2 { margin: 0; overflow: hidden; font-family: var(--font-display); font-size: 17px; font-weight: 600; line-height: 1.4; text-overflow: ellipsis; white-space: nowrap; }
.voice-heading > span { display: flex; align-items: center; gap: 5px; margin-top: 3px; color: var(--text-tertiary); font-size: 11px; }
.voice-status { flex: none; margin-top: 2px; }
.voice-metadata { display: flex; flex-wrap: wrap; align-items: center; gap: 7px 12px; margin: var(--sp-5) 0 var(--sp-2); color: var(--text-secondary); font-size: 12px; }
.voice-metadata span + span { display: inline-flex; align-items: center; gap: 12px; }
.voice-metadata span + span::before { width: 1px; height: 10px; background: var(--border-strong); content: ''; }
.voice-description { min-height: 44px; margin: 0 0 var(--sp-4); overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; color: var(--text-tertiary); font-size: 12px; line-height: 1.8; }
.standard-preview { margin: auto calc(var(--sp-5) * -1) 0; padding: 14px var(--sp-5); border-top: 1px solid var(--border-subtle); border-bottom: 1px solid var(--border-subtle); background: var(--bg-sunken); }
.preview-label { display: block; margin-bottom: var(--sp-2); color: var(--text-tertiary); font-size: 11px; }
.standard-preview :deep(.n-button), .custom-preview :deep(.n-button) { min-height: 34px; }
.custom-preview { display: flex; flex-direction: column; gap: var(--sp-3); margin: 0 calc(var(--sp-5) * -1); padding: var(--sp-4) var(--sp-5); border-bottom: 1px solid var(--border-subtle); background: var(--bg-sunken); }
.voice-card-actions { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2); padding-top: var(--sp-3); }
.custom-preview-trigger { padding-left: 0; }
.custom-chevron { transition: transform var(--transition-fast); }
.custom-chevron.expanded { transform: rotate(180deg); }
.voice-management { display: flex; align-items: center; gap: var(--sp-2); }
.delete-button:hover { color: var(--danger-text); background: var(--danger-soft); }
@media (max-width: 1100px) {
  .filter-panel { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .search-input { grid-column: span 4; }
  .voice-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 768px) {
  .library-head { margin-bottom: var(--sp-5); }
  .head-title { gap: var(--sp-2); }
  .head-title .page-title { font-size: 24px; }
  .source-nav { width: 100%; }
  .source-tab { flex: 1 0 auto; }
  .filter-panel { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .search-input { grid-column: span 2; }
  .voice-grid { grid-template-columns: 1fr; gap: var(--sp-3); }
}
@media (max-width: 480px) {
  .library-head { align-items: flex-start; }
  .filter-panel { grid-template-columns: 1fr; }
  .search-input { grid-column: auto; }
  .voice-card { padding: var(--sp-4); }
  .standard-preview, .custom-preview { margin-right: calc(var(--sp-4) * -1); margin-left: calc(var(--sp-4) * -1); padding-right: var(--sp-4); padding-left: var(--sp-4); }
}
@media (prefers-reduced-motion: reduce) {
  .voice-card, .source-tab, .custom-chevron { transition: none; }
}
</style>
