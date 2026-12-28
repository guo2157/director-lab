<script setup lang="ts">
/**
 * 音色选择弹窗（共享组件）：
 * - 口播页：选定数字人后若未绑定音色时弹出，或点击「更换音色」时弹出。
 * - 数字人档案：编辑/新建档案时选择「默认音色」。
 *
 * 全量复用音色库（预设音色 / 声音设计 / 声音克隆三种来源），按来源分组浏览，
 * 支持关键词搜索（名称、语言、风格）、逐条试听，选中后「使用该音色」确认回填。
 * 只做「选」——新建音色仍走「管理音色库」的编辑弹窗，避免两处维护同一套表单。
 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { NButton, NIcon, NInput, NModal, NSpin } from 'naive-ui'
import {
  CheckmarkCircleOutline,
  FingerPrintOutline,
  MicOutline,
  SearchOutline,
  SparklesOutline,
} from '@vicons/ionicons5'
import {
  listVoiceLibrary,
  voiceGenderLabel,
  voiceSourceLabel,
  type VoiceLibraryItem,
  type VoiceSource,
} from '@/api/voiceLibrary'
import VoicePreviewControls from './VoicePreviewControls.vue'

const props = withDefaults(defineProps<{
  show: boolean
  modelValue?: string | null
  avatarName?: string | null
  firstRun?: boolean
  /** 是否允许「跟随口播表单 / 不设默认」这一选项（档案默认音色用） */
  allowNone?: boolean
  /** 自定义标题与副标题；不传则沿用口播场景文案 */
  kicker?: string | null
  title?: string | null
  subtitle?: string | null
  /** 确认按钮文案 */
  confirmLabel?: string | null
}>(), {
  modelValue: null,
  avatarName: null,
  firstRun: false,
  allowNone: false,
  kicker: null,
  title: null,
  subtitle: null,
  confirmLabel: null,
})

const emit = defineEmits<{
  'update:show': [value: boolean]
  confirm: [voice: VoiceLibraryItem]
  /** 选择「不设默认音色 / 跟随表单」时触发 */
  clear: []
}>()

const router = useRouter()
const query = useQuery({ queryKey: ['voice-library'], queryFn: listVoiceLibrary })
const activeTab = ref<VoiceSource>('preset')
const keyword = ref('')
const pendingId = ref<string | null>(null)
// 是否选中了「跟随口播表单 / 不设默认」
const pendingNone = ref(false)

const TABS: { value: VoiceSource; label: string; icon: typeof MicOutline }[] = [
  { value: 'preset', label: '预设音色', icon: MicOutline },
  { value: 'design', label: '声音设计', icon: SparklesOutline },
  { value: 'clone', label: '声音克隆', icon: FingerPrintOutline },
]

const allVoices = computed<VoiceLibraryItem[]>(() =>
  (query.data.value?.items ?? []).filter(
    (voice) => voice.enabled !== false && voice.status !== 'disabled' && voice.available !== false,
  ),
)

const counts = computed<Record<VoiceSource, number>>(() => {
  const base: Record<VoiceSource, number> = { preset: 0, design: 0, clone: 0 }
  for (const voice of allVoices.value) base[voice.source] += 1
  return base
})

const filtered = computed<VoiceLibraryItem[]>(() => {
  const text = keyword.value.trim().toLowerCase()
  return allVoices.value.filter((voice) => {
    if (voice.source !== activeTab.value) return false
    if (!text) return true
    return `${voice.name} ${voice.language ?? ''} ${voice.style ?? ''}`.toLowerCase().includes(text)
  })
})

const pendingVoice = computed<VoiceLibraryItem | null>(
  () => allVoices.value.find((voice) => voice.id === pendingId.value) ?? null,
)

const headKicker = computed(() => props.kicker ?? (props.firstRun ? '第一步 · 先定音色' : '更换音色'))
const headTitle = computed(() => props.title ?? (props.firstRun ? '为数字人选一个音色' : '换一个音色'))
const headSubtitle = computed(() => {
  if (props.subtitle) return props.subtitle
  return `数字人「${props.avatarName || '当前形象'}」还没有绑定音色。选一条音色后即可用它朗读口播文案，音色会跟随这位数字人保存。`
})
const confirmLabel = computed(() => props.confirmLabel ?? '使用该音色')

// 打开时对齐到已选音色所在分组；没有则落在预设
watch(() => props.show, (show) => {
  if (!show) return
  keyword.value = ''
  pendingNone.value = false
  pendingId.value = props.modelValue ?? null
  const current = allVoices.value.find((voice) => voice.id === props.modelValue)
  if (current) activeTab.value = current.source
})

function pick(voice: VoiceLibraryItem) {
  pendingNone.value = false
  pendingId.value = voice.id
}

function pickNone() {
  pendingNone.value = true
  pendingId.value = null
}

function confirm() {
  if (pendingNone.value) {
    emit('clear')
    emit('update:show', false)
    return
  }
  if (pendingVoice.value) emit('confirm', pendingVoice.value)
}

function close() {
  emit('update:show', false)
}

function manageLibrary() {
  emit('update:show', false)
  void router.push('/voices')
}
</script>

<template>
  <NModal
    :show="show"
    preset="card"
    class="voice-picker-modal"
    :style="{ width: 'min(760px, calc(100vw - 24px))' }"
    :mask-closable="false"
    @update:show="emit('update:show', $event)"
  >
    <template #header>
      <div class="vpm-head">
        <div class="vpm-head-main">
          <span class="vpm-kicker">{{ headKicker }}</span>
          <h2 class="vpm-title">
            {{ headTitle }}<span v-if="avatarName" class="vpm-avatar">· {{ avatarName }}</span>
          </h2>
          <p class="vpm-sub">{{ headSubtitle }}</p>
        </div>
        <NButton size="small" quaternary class="vpm-manage" @click="manageLibrary">管理音色库</NButton>
      </div>
    </template>

    <div class="vpm-body">
      <div class="vpm-controls">
        <div class="vpm-tabs" role="tablist" aria-label="音色来源">
          <button
            v-for="tab in TABS"
            :key="tab.value"
            type="button"
            role="tab"
            class="vpm-tab"
            :class="{ 'is-active': activeTab === tab.value }"
            :aria-selected="activeTab === tab.value"
            @click="activeTab = tab.value"
          >
            <NIcon :component="tab.icon" :size="15" />
            <span>{{ tab.label }}</span>
            <em class="vpm-tab-count">{{ counts[tab.value] }}</em>
          </button>
        </div>
        <NInput
          v-model:value="keyword"
          class="vpm-search"
          size="small"
          clearable
          placeholder="搜索名称、语言或风格"
        >
          <template #prefix><NIcon :component="SearchOutline" :size="15" /></template>
        </NInput>
      </div>

      <button
        v-if="allowNone"
        type="button"
        class="vpm-none"
        :class="{ 'is-selected': pendingNone }"
        :aria-pressed="pendingNone"
        @click="pickNone"
      >
        <span class="vpm-radio" aria-hidden="true">
          <NIcon v-if="pendingNone" :component="CheckmarkCircleOutline" :size="18" />
        </span>
        <span class="vpm-none-main">
          <b>跟随口播表单当前音色</b>
          <small>不设默认，选用该档案时沿用口播表单里已选的音色</small>
        </span>
      </button>

      <NSpin :show="query.isLoading.value">
        <div v-if="query.isError.value" class="vpm-empty is-error">
          <p>{{ query.error.value?.message || '音色库加载失败' }}</p>
          <NButton size="small" secondary @click="query.refetch()">重试</NButton>
        </div>
        <ul v-else-if="filtered.length" class="vpm-list" role="listbox" aria-label="可选音色">
          <li
            v-for="voice in filtered"
            :key="voice.id"
            class="vpm-item"
            :class="{ 'is-selected': !pendingNone && pendingId === voice.id }"
            role="option"
            :aria-selected="!pendingNone && pendingId === voice.id"
            tabindex="0"
            @click="pick(voice)"
            @keydown.enter.prevent="pick(voice)"
            @keydown.space.prevent="pick(voice)"
          >
            <span class="vpm-radio" aria-hidden="true">
              <NIcon v-if="!pendingNone && pendingId === voice.id" :component="CheckmarkCircleOutline" :size="18" />
            </span>
            <div class="vpm-item-main">
              <div class="vpm-item-title">
                <strong>{{ voice.name }}</strong>
                <span class="vpm-source">{{ voiceSourceLabel(voice.source) }}</span>
              </div>
              <p class="vpm-item-meta">
                {{ voiceGenderLabel(voice) }} · {{ voice.language || '未标注语言' }}<template v-if="voice.style"> · {{ voice.style }}</template>
              </p>
              <p v-if="voice.description || voice.design_prompt" class="vpm-item-desc">
                {{ voice.description || voice.design_prompt }}
              </p>
            </div>
            <div class="vpm-item-preview" @click.stop @keydown.stop>
              <VoicePreviewControls :voice="voice" button-label="试听" />
            </div>
          </li>
        </ul>
        <div v-else class="vpm-empty">
          <p>{{ keyword ? '没有匹配的音色' : `还没有${voiceSourceLabel(activeTab)}` }}</p>
          <p class="vpm-empty-hint">
            到「音色库」新建{{ voiceSourceLabel(activeTab) }}，或切换上方其他来源。
          </p>
        </div>
      </NSpin>
    </div>

    <template #footer>
      <div class="vpm-footer">
        <span class="vpm-footer-hint">
          {{ pendingNone ? '将跟随口播表单当前音色' : pendingVoice ? `已选：${pendingVoice.name}` : '选择一条音色后确认' }}
        </span>
        <div class="vpm-actions">
          <NButton secondary @click="close">取消</NButton>
          <NButton type="primary" :disabled="!pendingNone && !pendingVoice" @click="confirm">
            {{ pendingNone ? '不设默认' : confirmLabel }}
          </NButton>
        </div>
      </div>
    </template>
  </NModal>
</template>

<style scoped>
.voice-picker-modal :deep(.n-card-header) {
  padding: 20px 24px 16px;
  border-bottom: 1px solid var(--border-subtle);
}
.voice-picker-modal :deep(.n-card__content) {
  padding: 18px 24px;
}
.voice-picker-modal :deep(.n-card__footer) {
  padding: 14px 24px;
  border-top: 1px solid var(--border-subtle);
  background: var(--bg-panel);
}

.vpm-head { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--sp-3); }
.vpm-head-main { min-width: 0; }
.vpm-manage { flex: none; margin-top: 2px; }
.vpm-kicker {
  display: inline-block;
  font-size: 11px;
  letter-spacing: 0.04em;
  color: var(--brand-hover);
}
.vpm-title {
  margin: 3px 0 0;
  font-family: var(--font-display);
  font-size: 21px;
  font-weight: 600;
  letter-spacing: -0.01em;
  line-height: 1.25;
  color: var(--text-primary);
}
.vpm-avatar { margin-left: 6px; color: var(--text-tertiary); font-weight: 400; }
.vpm-sub { margin: 6px 0 0; max-width: 60ch; font-size: 12px; line-height: 1.6; color: var(--text-secondary); }

.vpm-body { display: flex; flex-direction: column; gap: var(--sp-3); }
.vpm-controls { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }

.vpm-tabs {
  display: inline-flex;
  gap: 4px;
  padding: 4px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
}
.vpm-tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 12px;
  border: 1px solid transparent;
  border-radius: var(--radius);
  background: transparent;
  color: var(--text-secondary);
  font-family: var(--font-ui);
  font-size: 13px;
  cursor: pointer;
  transition: color var(--transition-fast), background var(--transition-fast), border-color var(--transition-fast);
}
.vpm-tab:hover:not(.is-active) { color: var(--text-primary); background: var(--overlay-hover); }
.vpm-tab.is-active {
  border-color: var(--brand-line);
  background: var(--bg-elevated);
  color: var(--brand-hover);
  font-weight: 600;
}
.vpm-tab:focus-visible { outline: none; box-shadow: var(--focus-ring); }
.vpm-tab > .n-icon { opacity: 0.8; }
.vpm-tab.is-active > .n-icon { color: var(--brand-primary); opacity: 1; }
.vpm-tab-count {
  min-width: 18px;
  padding: 0 5px;
  border-radius: var(--radius-pill);
  background: var(--neutral-soft);
  font-family: var(--font-mono);
  font-size: 10px;
  font-style: normal;
  line-height: 16px;
  text-align: center;
  color: var(--text-tertiary);
}
.vpm-tab.is-active .vpm-tab-count { background: var(--brand-soft); color: var(--brand-hover); }
.vpm-search { flex: 1 1 200px; min-width: 160px; }

.vpm-none {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  width: 100%;
  padding: 11px 14px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-sunken);
  color: var(--text-primary);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color var(--transition-fast), background var(--transition-fast);
}
.vpm-none:hover { border-color: var(--border-strong); }
.vpm-none.is-selected {
  border-color: var(--brand-primary);
  background: var(--brand-soft);
  box-shadow: inset 0 0 0 1px var(--brand-line);
}
.vpm-none:focus-visible { outline: none; box-shadow: var(--focus-ring); }
.vpm-none.is-selected .vpm-radio { border-color: var(--brand-primary); background: var(--brand-soft); }
.vpm-none-main { display: flex; flex: 1; flex-direction: column; gap: 2px; min-width: 0; }
.vpm-none-main b { font-size: 13px; font-weight: 600; color: var(--text-primary); }
.vpm-none-main small { font-size: 11px; line-height: 1.5; color: var(--text-tertiary); }

.vpm-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: min(46vh, 380px);
  margin: 0;
  padding: 1px;
  overflow-y: auto;
  list-style: none;
  overscroll-behavior: contain;
}
.vpm-item {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: 12px 14px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-panel);
  cursor: pointer;
  transition: border-color var(--transition-fast), background var(--transition-fast);
}
.vpm-item:hover { border-color: var(--border-strong); }
.vpm-item.is-selected {
  border-color: var(--brand-primary);
  background: var(--brand-soft);
  box-shadow: inset 0 0 0 1px var(--brand-line);
}
.vpm-item:focus-visible { outline: none; box-shadow: var(--focus-ring); }
.vpm-radio {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border: 1px solid var(--border-strong);
  border-radius: 50%;
  color: var(--brand-hover);
  background: var(--bg-sunken);
}
.vpm-item.is-selected .vpm-radio { border-color: var(--brand-primary); background: var(--brand-soft); }
.vpm-item-main { flex: 1; min-width: 0; }
.vpm-item-title { display: flex; align-items: center; gap: 8px; min-width: 0; }
.vpm-item-title strong {
  overflow: hidden;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
  text-overflow: ellipsis;
  white-space: nowrap;
}
.vpm-source {
  flex: none;
  padding: 1px 7px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  font-size: 10px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.vpm-item.is-selected .vpm-source { border-color: var(--brand-line); color: var(--brand-hover); }
.vpm-item-meta { margin: 3px 0 0; font-size: 11.5px; color: var(--text-tertiary); }
.vpm-item-desc {
  display: -webkit-box;
  margin: 4px 0 0;
  overflow: hidden;
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-secondary);
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 1;
}
.vpm-item-preview { flex: none; width: 132px; }

.vpm-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 40px 16px;
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-md);
  text-align: center;
}
.vpm-empty p { margin: 0; font-size: 13px; color: var(--text-secondary); }
.vpm-empty.is-error p { color: var(--danger-text); }
.vpm-empty-hint { font-size: 11.5px; color: var(--text-tertiary); }

.vpm-footer { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); }
.vpm-footer-hint { font-size: 12px; color: var(--text-tertiary); }
.vpm-actions { display: flex; gap: var(--sp-2); }
.vpm-actions :deep(.n-button) { min-width: 88px; }

@media (max-width: 560px) {
  .vpm-item { flex-wrap: wrap; }
  .vpm-item-preview { width: 100%; padding-left: 28px; }
  .vpm-footer { flex-direction: column; align-items: stretch; }
  .vpm-footer-hint { display: none; }
  .vpm-actions :deep(.n-button) { flex: 1; }
}

@media (prefers-reduced-motion: reduce) {
  .vpm-tab, .vpm-item { transition: none; }
}
</style>
