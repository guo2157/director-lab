<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { NButton, NSpin, NTag, useMessage } from 'naive-ui'
import {
  adoptDirection,
  confirmBible,
  createIncubationTurn,
  getIncubation,
  getSeries,
  saveBibleDraft,
  updateSeries,
} from '@/api/series'
import { getStyleOptions } from '@/api/projects'
import BibleCard from '@/components/series/BibleCard.vue'
import IncubationChat from '@/components/series/IncubationChat.vue'
import { useSeriesBusinessError } from '@/composables/useSeriesBusinessError'
import type {
  BibleCharacter,
  BibleV2,
  EpisodeSpec,
  IncubationMessage,
} from '@/types/series'
import type { StyleConfig } from '@/types/project'

const route = useRoute()
const router = useRouter()
const message = useMessage()
const seriesId = computed(() => String(route.params.id ?? ''))
const businessError = useSeriesBusinessError(() => seriesId.value)

const seriesQuery = useQuery({
  queryKey: ['series-detail', seriesId],
  queryFn: () => getSeries(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})
const incubationQuery = useQuery({
  queryKey: ['series-incubation', seriesId],
  queryFn: () => getIncubation(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})
const styleOptionsQuery = useQuery({
  queryKey: ['style-options'],
  queryFn: () => getStyleOptions(),
  staleTime: 5 * 60 * 1000,
})

const bible = ref<BibleV2 | null>(null)
const styleConfig = ref<StyleConfig | null>(null)
const episodeSpec = ref<EpisodeSpec | null>(null)
const aspectRatio = ref('9:16')
const missing = ref<string[]>([])
const ready = ref(false)
const messages = ref<IncubationMessage[]>([])
const sending = ref(false)
const confirming = ref(false)
const savedAt = ref('')
const saveError = ref('')
const autoTriggered = ref(false)
const hydrating = ref(false)
let lastSeriesSnapshot = ''
/** 窄屏用两个 Tab 切换对话与设定卡（文档 §4.9.3 移动端要求） */
const isNarrow = ref(false)
const mobileTab = ref<'chat' | 'bible'>('chat')
let mediaQuery: MediaQueryList | null = null
const onMediaChange = (event: MediaQueryListEvent) => {
  isNarrow.value = event.matches
}
onMounted(() => {
  mediaQuery = window.matchMedia('(max-width: 900px)')
  isNarrow.value = mediaQuery.matches
  mediaQuery.addEventListener('change', onMediaChange)
})
onBeforeUnmount(() => {
  mediaQuery?.removeEventListener('change', onMediaChange)
})

const seriesName = computed(() => seriesQuery.data.value?.name ?? '')
const styleOptions = computed(() => styleOptionsQuery.data.value ?? null)

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

function seriesSnapshot(): string {
  return JSON.stringify([styleConfig.value, episodeSpec.value, aspectRatio.value])
}

function hydrate() {
  const state = incubationQuery.data.value
  const series = seriesQuery.data.value
  if (!state) return
  hydrating.value = true
  bible.value = clone(state.bible_draft)
  messages.value = state.messages
  missing.value = state.missing
  ready.value = state.ready
  if (series) {
    const defaults = styleOptionsQuery.data.value?.defaults
    styleConfig.value = {
      ...(defaults ?? {}),
      ...((series.style_config ?? {}) as StyleConfig),
    } as StyleConfig
    episodeSpec.value = {
      duration_sec_min: 60,
      duration_sec_max: 120,
      planned_episodes: null,
      cliffhanger: true,
      ...(series.episode_spec ?? {}),
    }
    aspectRatio.value = series.aspect_ratio
  }
  lastSeriesSnapshot = seriesSnapshot()
  void nextTick(() => {
    hydrating.value = false
  })
}

watch([incubationQuery.data, seriesQuery.data, styleOptionsQuery.data], hydrate, { immediate: true })

// 创建系列时写入的一句话创意还没有被回复：自动触发一次孵化（后端做了幂等去重）
watch(
  () => [incubationQuery.data.value, seriesQuery.data.value],
  () => {
    const state = incubationQuery.data.value
    if (!state || autoTriggered.value || sending.value) return
    const last = state.messages[state.messages.length - 1]
    if (last && last.role === 'user') {
      autoTriggered.value = true
      void send(last.content, true)
    }
  },
  { immediate: true },
)

let saveTimer: number | null = null
function scheduleSave() {
  if (hydrating.value || !bible.value) return
  if (saveTimer !== null) window.clearTimeout(saveTimer)
  saveTimer = window.setTimeout(() => void saveNow(), 800)
}

watch([bible, styleConfig, episodeSpec, aspectRatio], scheduleSave, { deep: true })

async function saveNow() {
  if (!bible.value) return
  saveError.value = ''
  try {
    const res = await saveBibleDraft(seriesId.value, bible.value as unknown as Record<string, unknown>)
    missing.value = res.missing
    ready.value = res.ready
    const key = seriesSnapshot()
    if (styleConfig.value && key !== lastSeriesSnapshot) {
      await updateSeries(seriesId.value, {
        style_config: styleConfig.value as unknown as Record<string, unknown>,
        episode_spec: episodeSpec.value ?? undefined,
        aspect_ratio: aspectRatio.value as '9:16' | '16:9' | '1:1',
      })
      lastSeriesSnapshot = key
    }
    savedAt.value = new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
  } catch (err) {
    saveError.value = err instanceof Error ? err.message : '自动保存失败'
  }
}

function applyBible(next: BibleV2) {
  bible.value = next
}

function applyCharacters(next: BibleCharacter[]) {
  if (!bible.value) return
  bible.value = { ...bible.value, characters: next }
}

async function send(text: string, silent = false) {
  if (sending.value) return
  sending.value = true
  if (!silent) {
    messages.value = [
      ...messages.value,
      {
        id: `local_${Date.now()}`,
        role: 'user',
        content: text,
        payload: {},
        created_at: null,
      },
    ]
  }
  try {
    const res = await createIncubationTurn(seriesId.value, text)
    bible.value = clone(res.bible_draft)
    missing.value = res.missing
    ready.value = res.ready
    await incubationQuery.refetch()
  } catch (err) {
    if (!businessError.handle(err)) {
      message.error(err instanceof Error ? err.message : 'AI 暂时没有响应，请稍后重试')
    }
  } finally {
    sending.value = false
  }
}

async function pickDirection(directionId: string) {
  try {
    const res = await adoptDirection(seriesId.value, directionId)
    bible.value = clone(res.bible_draft)
    missing.value = res.missing
    ready.value = res.ready
    await incubationQuery.refetch()
    message.success('已采纳方向，设定卡已更新')
  } catch (err) {
    message.error(err instanceof Error ? err.message : '采纳方向失败')
  }
}

async function confirmSetup() {
  if (!ready.value || confirming.value) return
  confirming.value = true
  try {
    await saveNow()
    const res = await confirmBible(seriesId.value)
    message.success(`设定 v${res.version} 已确认，开始创作第 1 集`)
    await router.push({
      name: 'series-episode',
      params: { id: seriesId.value, number: '1' },
    })
  } catch (err) {
    if (!businessError.handle(err)) message.error(err instanceof Error ? err.message : '确认设定失败')
  } finally {
    confirming.value = false
  }
}

function backToSeries() {
  void router.push({ name: 'series-detail', params: { id: seriesId.value } })
}

onBeforeUnmount(() => {
  if (saveTimer !== null) window.clearTimeout(saveTimer)
})
</script>

<template>
  <div class="setup-page">
    <header class="page-head">
      <div class="head-main">
        <n-button text size="tiny" class="back-link" @click="backToSeries">← 返回系列</n-button>
        <h1>{{ seriesName || '故事设定' }}</h1>
        <p class="sub">左边聊，右边改。设定确认后才能创作第 1 集，AI 建议不会自动变成正式设定。</p>
      </div>
      <div class="save-state">
        <n-tag v-if="ready" size="small" type="success">已可确认</n-tag>
        <n-tag v-else size="small" type="warning">设定未完成</n-tag>
        <span v-if="savedAt" class="hint">已保存 {{ savedAt }}</span>
        <span v-if="saveError" class="hint error">{{ saveError }}</span>
      </div>
    </header>

    <div v-if="incubationQuery.isError.value" class="state-box error">
      <span>设定加载失败：{{ (incubationQuery.error.value as any)?.message }}</span>
      <n-button size="small" @click="incubationQuery.refetch()">重试</n-button>
    </div>

    <div v-else-if="!bible" class="state-box">
      <n-spin size="small" />
      <span>加载设定…</span>
    </div>

    <div v-else class="setup-grid" :class="{ narrow: isNarrow }">
      <div v-if="isNarrow" class="mobile-tabs" role="tablist" aria-label="孵化区切换">
        <button
          type="button"
          role="tab"
          class="mobile-tab"
          :class="{ active: mobileTab === 'chat' }"
          :aria-selected="mobileTab === 'chat'"
          @click="mobileTab = 'chat'"
        >对话</button>
        <button
          type="button"
          role="tab"
          class="mobile-tab"
          :class="{ active: mobileTab === 'bible' }"
          :aria-selected="mobileTab === 'bible'"
          @click="mobileTab = 'bible'"
        >设定卡</button>
      </div>
      <section v-show="!isNarrow || mobileTab === 'chat'" class="chat-column">
        <IncubationChat
          :messages="messages"
          :sending="sending"
          @send="send"
          @pick="pickDirection"
        />
      </section>

      <section v-show="!isNarrow || mobileTab === 'bible'" class="bible-column">
        <div class="bible-scroll">
          <BibleCard
            :bible="bible"
            editable
            :style-config="styleConfig"
            :style-options="styleOptions"
            :episode-spec="episodeSpec"
            :aspect-ratio="aspectRatio"
            @update:bible="applyBible"
            @update:characters="applyCharacters"
            @update:style-config="(v) => (styleConfig = v)"
            @update:episode-spec="(v) => (episodeSpec = v)"
            @update:aspect-ratio="(v) => (aspectRatio = v)"
          />
        </div>
        <div class="confirm-bar">
          <n-button
            type="primary"
            block
            size="large"
            :disabled="!ready"
            :loading="confirming"
            @click="confirmSetup"
          >
            确认设定，开始创作第 1 集
          </n-button>
          <p v-if="!ready" class="missing">
            还差：<span v-for="(item, index) in missing" :key="item">{{ item }}<span v-if="index < missing.length - 1">、</span></span>
          </p>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.setup-page {
  max-width: var(--page-max);
  height: calc(100vh - 64px);
  margin: 0 auto;
  padding: var(--sp-4) var(--sp-6) var(--sp-4);
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--sp-4);
  padding-bottom: var(--sp-3);
  margin-bottom: var(--sp-3);
  border-bottom: 1px solid var(--border-subtle);
}
.back-link {
  color: var(--text-tertiary);
}
.back-link:hover {
  color: var(--brand-hover);
}
.page-head h1 {
  margin: 2px 0 0;
  font-family: var(--font-display);
  font-size: 26px;
  font-weight: 600;
  color: var(--text-primary);
}
.sub {
  margin: 4px 0 0;
  max-width: 62ch;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.save-state {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.hint {
  font-size: 12px;
  color: var(--text-tertiary);
}
.hint.error {
  color: var(--danger);
}
.setup-grid {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(360px, 2fr);
  gap: var(--sp-4);
}
.mobile-tabs {
  grid-column: 1 / -1;
  display: flex;
  gap: 4px;
  padding: 3px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
}
.mobile-tab {
  flex: 1;
  padding: 6px 0;
  border: 0;
  border-radius: calc(var(--radius) - 2px);
  background: transparent;
  font-size: 13px;
  color: var(--text-secondary);
  cursor: pointer;
}
.mobile-tab.active {
  background: var(--bg-elevated);
  color: var(--text-primary);
}
.setup-grid.narrow {
  grid-template-columns: 1fr;
}
.chat-column {
  min-height: 0;
  display: flex;
}
.chat-column > * {
  flex: 1;
}
.bible-column {
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.bible-scroll {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding-right: 4px;
}
.confirm-bar {
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
.missing {
  margin: var(--sp-2) 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--danger);
}
.state-box {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--sp-2);
  padding: var(--sp-16);
  color: var(--text-secondary);
  font-size: 13px;
}
.state-box.error {
  color: var(--danger);
}
@media (max-width: 900px) {
  .setup-page {
    height: auto;
    padding: var(--sp-3) var(--sp-3) var(--sp-10);
  }
  .setup-grid {
    grid-template-columns: 1fr;
  }
  .chat-column {
    min-height: 60vh;
  }
  .bible-scroll {
    overflow: visible;
  }
}
</style>
