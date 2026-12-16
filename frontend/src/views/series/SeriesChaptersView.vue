<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NInput, useMessage } from 'naive-ui'
import { useRouter } from 'vue-router'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import { listNovelEpisodes, patchEpisodeChapter } from '@/api/seriesV3'
import type { NovelEpisode } from '@/types/seriesV3'

const props = defineProps<{ seriesId: string }>()
const message = useMessage()
const queryClient = useQueryClient()
const router = useRouter()

const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const episodes = computed(() => episodesQuery.data.value?.items ?? [])
const selectedId = ref<string | null>(null)
const draftTitle = ref('')
const draftText = ref('')
const saving = ref(false)
const staleNote = ref('')
const saveError = ref('')
const savedEpisodeId = ref<string | null>(null)
const savedAt = ref('')

const selected = computed(() => episodes.value.find((e) => e.id === selectedId.value) ?? null)
const locked = computed(
  () => Boolean(selected.value && selected.value.generation_status === 'confirmed'),
)
const dirty = computed(() => {
  const ep = selected.value
  if (!ep) return false
  return (
    draftTitle.value.trim() !== (ep.chapter_title || ep.title || '') ||
    draftText.value !== (ep.chapter_text || '')
  )
})
const saveStatus = computed(() => {
  if (!selected.value) return ''
  if (dirty.value) return '有未保存修改'
  if (savedEpisodeId.value === selected.value.id && savedAt.value) return `已保存 ${savedAt.value}`
  return ''
})

const railSteps = computed<FlowStep[]>(() => [
  { key: 'import', no: '01', label: '导入', routeName: 'series-import', count: episodes.value.filter((e) => e.source_kind === 'import').length },
  { key: 'chapters', no: '02', label: '切章', routeName: 'series-chapters', count: episodes.value.length },
  { key: 'entities', no: '03', label: '实体表', routeName: 'series-entities' },
  { key: 'scripts', no: '04', label: '剧本', routeName: 'series-scripts' },
  { key: 'assets', no: '05', label: '资产出图', routeName: 'series-assets' },
  { key: 'analysis', no: '06', label: '分析', routeName: 'series-analysis' },
  { key: 'production', no: '07', label: '单集制作', routeName: 'series-episodes' },
])
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.entities = '请先导入章节'
    locks.scripts = '请先导入章节'
    locks.analysis = '请先导入章节'
    locks.assets = '请先导入章节'
  }
  return locks
})

watch(
  episodes,
  (list) => {
    if (!list.length) {
      selectedId.value = null
      return
    }
    if (!selectedId.value || !list.some((e) => e.id === selectedId.value)) {
      selectedId.value = list[0].id
    }
  },
  { immediate: true },
)

watch(
  selected,
  (ep) => {
    draftTitle.value = ep?.chapter_title || ep?.title || ''
    draftText.value = ep?.chapter_text || ''
    staleNote.value = ''
    saveError.value = ''
  },
  { immediate: true },
)

function selectEpisode(ep: NovelEpisode) {
  selectedId.value = ep.id
  staleNote.value = ''
}

async function saveChapter() {
  if (!selected.value) return
  if (!draftText.value.trim()) {
    message.warning('章节正文不能为空')
    return
  }
  saving.value = true
  saveError.value = ''
  const episodeId = selected.value.id
  try {
    const res = await patchEpisodeChapter(episodeId, {
      title: draftTitle.value.trim() || undefined,
      text: draftText.value,
    })
    staleNote.value = res.stale_affected.length
      ? `已标记 ${res.stale_affected.length} 集为过期（含本集）；已分析的集只提示，不会改动分析结果`
      : ''
    savedEpisodeId.value = episodeId
    savedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    message.success('章节已保存')
    await queryClient.invalidateQueries({ queryKey: ['series-novel-episodes'] })
  } catch (e) {
    const text = e instanceof Error ? e.message : '保存失败'
    saveError.value = text
    message.error(text)
  } finally {
    saving.value = false
  }
}

function sourceLabel(kind: string) {
  if (kind === 'import') return '导入'
  if (kind === 'manual') return '手写'
  return '旧剧本'
}
function contentLabel(kind: string | null) {
  if (kind === 'outline') return '大纲'
  if (kind === 'script') return '剧本'
  return '小说'
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="production" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="chapters" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <h2 class="section-title">02 切章</h2>
        <p class="lead">章节直接挂在剧集上；修改原文或标题会标记本集与后续未分析集为过期。已确认剧本的章节已锁定。</p>
        <EmptyState
          v-if="!episodes.length"
          title="还没有章节"
          description="先到「01 导入」上传小说或手写一集，确认切章后会出现在这里。"
        />
        <div v-else class="chapter-grid">
          <aside class="chapter-list panel-card" aria-label="章节列表">
            <button
              v-for="ep in episodes"
              :key="ep.id"
              type="button"
              class="chapter-row"
              :class="{ 'is-active': ep.id === selectedId }"
              @click="selectEpisode(ep)"
            >
              <span class="row-no">{{ String(ep.episode_number).padStart(2, '0') }}</span>
              <span class="row-main">
                <span class="row-title">{{ ep.chapter_title || ep.title || `第 ${ep.episode_number} 集` }}</span>
                <span class="row-meta">
                  {{ (ep.chapter_text || '').length }} 字 · {{ contentLabel(ep.content_kind) }} · {{ sourceLabel(ep.source_kind) }}
                </span>
              </span>
              <StatusTag
                v-if="ep.is_stale"
                status="stale"
                label="已过期"
              />
            </button>
          </aside>

          <section v-if="selected" class="chapter-detail panel-card" aria-label="章节编辑">
            <header class="detail-head">
              <h3 class="block-title">第 {{ selected.episode_number }} 集</h3>
              <span class="muted">
                来源 {{ sourceLabel(selected.source_kind) }} · 类型 {{ contentLabel(selected.content_kind) }}
                <template v-if="selected.is_stale"> · 过期原因：{{ selected.stale_reason }}</template>
              </span>
            </header>
            <p v-if="locked" class="lock-note">本集剧本已确认，章节已锁定，不能直接修改原文；如需修改请先重新生成剧本。</p>
            <label class="field-label" for="chapter-title-input">章节标题</label>
            <n-input
              id="chapter-title-input"
              v-model:value="draftTitle"
              :disabled="locked"
              placeholder="章节标题"
            />
            <label class="field-label" for="chapter-text-input">章节原文</label>
            <n-input
              id="chapter-text-input"
              v-model:value="draftText"
              type="textarea"
              :disabled="locked"
              :autosize="{ minRows: 14, maxRows: 30 }"
            />
            <p v-if="staleNote" class="stale-note">{{ staleNote }}</p>
            <p v-if="saveError" class="save-error" role="alert">{{ saveError }}</p>
            <div class="detail-actions">
              <span class="muted">哈希：{{ selected.chapter_hash?.slice(0, 16) || '—' }}</span>
              <span
                class="save-status"
                :class="{ 'is-dirty': dirty, 'is-error': Boolean(saveError) }"
                aria-live="polite"
              >
                {{ saveError ? '保存失败' : saveStatus }}
              </span>
              <n-button
                type="primary"
                :loading="saving"
                :disabled="locked || saving"
                @click="saveChapter"
              >
                保存章节
              </n-button>
            </div>
            <div class="next-step-bar">
              <span class="muted">保存完成后，下一步确认实体表并提取角色/场景/道具</span>
              <n-button secondary type="primary" @click="router.push({ name: 'series-entities', params: { id: seriesId } })">
                下一步：实体表 →
              </n-button>
            </div>
          </section>
        </div>
      </main>
    </div>
  </SeriesShell>
</template>

<style scoped>
.flow-layout {
  display: grid;
  grid-template-columns: 216px minmax(0, 1fr);
  gap: var(--sp-5);
  align-items: start;
}
.flow-main {
  min-width: 0;
}
.lead {
  margin: 0 0 var(--sp-4);
  color: var(--text-secondary);
  font-size: 13px;
}
.chapter-grid {
  display: grid;
  grid-template-columns: minmax(220px, 320px) minmax(0, 1fr);
  gap: var(--sp-4);
  align-items: start;
}
.chapter-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  max-height: 640px;
  overflow-y: auto;
  padding: var(--sp-3);
}
.chapter-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 8px;
  border: 1px solid transparent;
  border-radius: var(--radius);
  background: transparent;
  color: var(--text-secondary);
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.chapter-row:hover {
  background: var(--overlay-hover);
}
.chapter-row.is-active {
  background: var(--brand-soft);
  border-color: var(--brand-line);
}
.row-no {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.row-main {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.row-title {
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.row-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.chapter-detail {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
.detail-head {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.block-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.muted {
  font-size: 12px;
  color: var(--text-tertiary);
}
.field-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.lock-note,
.stale-note {
  margin: 0;
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--text-secondary);
  background: var(--muted-soft);
  border: 1px solid var(--muted-line);
}
.detail-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.save-status {
  margin-left: auto;
  font-size: 12px;
  color: var(--text-tertiary);
}
.save-status.is-dirty {
  color: var(--state-warning);
}
.save-status.is-error {
  color: var(--danger-text);
}
.next-step-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-top: var(--sp-2);
  padding: var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--muted-soft);
  border: 1px solid var(--muted-line);
}
.save-error {
  margin: 0;
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--danger-text);
  background: var(--danger-soft);
  border: 1px solid var(--danger-line);
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 768px) {
  .chapter-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .chapter-list {
    max-height: 260px;
  }
}
@media (max-width: 480px) {
  .chapter-row {
    min-height: 28px;
  }
}
</style>
