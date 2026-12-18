<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useMutation, useQuery } from '@tanstack/vue-query'
import {
  NButton,
  NEmpty,
  NImage,
  NInput,
  NModal,
  NSpin,
  NTabPane,
  NTabs,
  NTag,
  useDialog,
  useMessage,
} from 'naive-ui'
import {
  deleteSeriesLibraryAsset,
  getSeriesLibrary,
  getWorkspaceSummary,
  renameSeriesLibraryAsset,
  replaceSeriesLibraryAssetImage,
  setSeriesLibraryAssetVoice,
} from '@/api/seriesV3'
import { getAudioAssetUrl, listSystemVoices, previewSystemVoice } from '@/api/audio'
import { apiUrl } from '@/api/client'
import { getJob } from '@/api/jobs'
import type { SeriesLibraryItem } from '@/types/seriesV3'
import type { SystemVoice } from '@/types/audio'
import type { Asset } from '@/types/asset'
import AssetRegenDrawer from '@/components/assets/AssetRegenDrawer.vue'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 系列公共资产：在「公共资产出图」出图并存入公共资产库的角色/场景/道具会汇总到这里。
 * 支持移除、上传替换、重新生成；替换/重新生成只改公共副本，不追溯已引入的集。
 */
const route = useRoute()
const message = useMessage()
const dialog = useDialog()

const seriesId = computed(() => String(route.params.id ?? ''))
const activeTab = ref<'character' | 'scene' | 'prop'>('character')
const keywordInput = ref('')
const keyword = ref('')

// 输入防抖：避免每敲一个字都触发一次列表请求
watch(keywordInput, (value, _prev, onCleanup) => {
  const timer = window.setTimeout(() => {
    keyword.value = value.trim()
  }, 250)
  onCleanup(() => window.clearTimeout(timer))
})

const libraryQuery = useQuery({
  queryKey: ['series-library', seriesId, activeTab, keyword],
  queryFn: () =>
    getSeriesLibrary(seriesId.value, {
      asset_type: activeTab.value,
      keyword: keyword.value || undefined,
    }),
  enabled: computed(() => Boolean(seriesId.value)),
  staleTime: 30_000,
  // 同类型下搜索词变化时保留旧列表，避免整页回到加载态闪烁；切换类型则正常进入加载态
  placeholderData: (previousData, previousQuery) =>
    previousQuery?.queryKey?.[2] === activeTab.value ? previousData : undefined,
})

const libraryLoading = computed(
  () => libraryQuery.isPending.value && !libraryQuery.data.value,
)

const workspaceQuery = useQuery({
  queryKey: ['series-workspace', seriesId],
  queryFn: () => getWorkspaceSummary(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const items = computed<SeriesLibraryItem[]>(() => libraryQuery.data.value?.items ?? [])
const episodeNumberById = computed<Record<string, number>>(() => {
  const map: Record<string, number> = {}
  for (const ep of workspaceQuery.data.value?.episodes ?? []) {
    map[ep.episode_id] = ep.episode_number
  }
  return map
})

const TYPE_LABEL: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}

const totalCount = computed(() => {
  const c = workspaceQuery.data.value?.shared_asset_counts
  return c ? c.characters + c.scenes + c.props : 0
})

function sourceLabel(item: SeriesLibraryItem): string {
  if (!item.source_episode_id) return '来源：未知'
  const no = episodeNumberById.value[item.source_episode_id]
  return no ? `来源：第 ${no} 集` : '来源：本连续集某集'
}

/* ---------------- 改名 ---------------- */
const editingId = ref<string | null>(null)
const editingName = ref('')

function startRename(item: SeriesLibraryItem) {
  editingId.value = item.id
  editingName.value = item.name
}

function cancelRename() {
  editingId.value = null
  editingName.value = ''
}

const renameMutation = useMutation({
  mutationFn: (item: SeriesLibraryItem) =>
    renameSeriesLibraryAsset(seriesId.value, item.id, editingName.value.trim()),
  onSuccess: () => {
    message.success('已改名')
    cancelRename()
    void refreshLibrary()
  },
  onError: (err: any) => message.error(err?.message ?? '改名失败'),
})

/* ---------------- 删除 ---------------- */
const deleteMutation = useMutation({
  mutationFn: (itemId: string) => deleteSeriesLibraryAsset(seriesId.value, itemId),
  onSuccess: () => {
    message.success('已移除，后续集不会再自动引入')
    void refreshLibrary()
  },
  onError: (err: any) => message.error(err?.message ?? '移除失败'),
})

function confirmDelete(item: SeriesLibraryItem) {
  dialog.warning({
    title: '从公共资产中移除？',
    content: `「${item.name}」将不再出现在公共资产中；已经引入到某一集的图不受影响。`,
    positiveText: '移除',
    negativeText: '取消',
    onPositiveClick: () => deleteMutation.mutate(item.id),
  })
}

/* ---------------- 上传替换 ---------------- */
const fileInput = ref<HTMLInputElement | null>(null)
const replaceTarget = ref<SeriesLibraryItem | null>(null)
const replaceBusyId = ref<string | null>(null)

function pickReplace(item: SeriesLibraryItem) {
  replaceTarget.value = item
  fileInput.value?.click()
}

async function onFilePicked(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  const item = replaceTarget.value
  input.value = ''
  if (!file || !item) return
  replaceBusyId.value = item.id
  try {
    await replaceSeriesLibraryAssetImage(seriesId.value, item.id, file)
    message.success('已替换公共图（已引入的集保持原图）')
    await refreshLibrary()
  } catch (err: any) {
    message.error(err?.message ?? '替换失败')
  } finally {
    replaceBusyId.value = null
    replaceTarget.value = null
  }
}

/* ---------------- 角色音色 ---------------- */
const voiceModalVisible = ref(false)
const voiceTarget = ref<SeriesLibraryItem | null>(null)
const selectedVoiceId = ref<string | null>(null)
const voiceSaving = ref(false)

const systemVoicesQuery = useQuery({
  queryKey: ['system-voices-picker'],
  queryFn: () => listSystemVoices({ enabled: true }),
  enabled: computed(() => voiceModalVisible.value),
  staleTime: 60_000,
})
const systemVoices = computed<SystemVoice[]>(
  () => systemVoicesQuery.data.value?.items ?? [],
)

function openVoice(item: SeriesLibraryItem) {
  voiceTarget.value = item
  selectedVoiceId.value = item.voice?.voice_library_id ?? null
  voiceModalVisible.value = true
}

function closeVoice() {
  stopPreview()
  voiceModalVisible.value = false
  voiceTarget.value = null
}

async function saveVoice() {
  const item = voiceTarget.value
  if (!item || !selectedVoiceId.value) return
  voiceSaving.value = true
  try {
    await setSeriesLibraryAssetVoice(seriesId.value, item.id, selectedVoiceId.value)
    message.success('已保存角色音色，后续新引入的集会继承')
    closeVoice()
    await refreshLibrary()
  } catch (err: any) {
    message.error(err?.message ?? '保存音色失败')
  } finally {
    voiceSaving.value = false
  }
}

async function clearVoice() {
  const item = voiceTarget.value
  if (!item) return
  if (!item.voice) {
    closeVoice()
    return
  }
  voiceSaving.value = true
  try {
    await setSeriesLibraryAssetVoice(seriesId.value, item.id, null)
    message.success('已清除角色音色')
    closeVoice()
    await refreshLibrary()
  } catch (err: any) {
    message.error(err?.message ?? '清除音色失败')
  } finally {
    voiceSaving.value = false
  }
}

const playingCode = ref<string | null>(null)
const previewingCodes = ref<Set<string>>(new Set())
let currentAudio: HTMLAudioElement | null = null

function stopPreview() {
  currentAudio?.pause()
  currentAudio = null
  playingCode.value = null
}

function playPreview(voiceCode: string, url: string) {
  currentAudio?.pause()
  const audio = new Audio(url)
  currentAudio = audio
  playingCode.value = voiceCode
  audio.onended = () => {
    playingCode.value = null
    currentAudio = null
  }
  audio.play().catch(() => message.error('音频播放失败'))
}

async function togglePreview(voice: SystemVoice) {
  const code = voice.voice_code
  if (playingCode.value === code && currentAudio) {
    stopPreview()
    return
  }
  previewingCodes.value.add(code)
  try {
    const r = await previewSystemVoice(code)
    if (r.cached && r.audio_url) {
      playPreview(code, r.asset_id ? getAudioAssetUrl(r.asset_id) : apiUrl(r.audio_url))
      return
    }
    if (r.job_id) {
      message.info('试听音频生成中，请稍候…')
      await pollPreviewJob(code, r.job_id, 0)
    }
  } catch (err: any) {
    message.error(`试听失败：${err?.message ?? '未知错误'}`)
  } finally {
    previewingCodes.value.delete(code)
  }
}

async function pollPreviewJob(voiceCode: string, jobId: string, attempt: number) {
  if (attempt > 60) {
    message.warning('试听任务耗时较长，请稍后再试')
    return
  }
  await new Promise((resolve) => setTimeout(resolve, 3000))
  try {
    const job = await getJob(jobId)
    if (job.status === 'succeeded') {
      const assets =
        ((job.result as { assets?: Array<{ asset_id?: string; asset_type?: string }> } | null)
          ?.assets) ?? []
      const assetId = (assets.find((a) => a.asset_type === 'audio') ?? assets[0])?.asset_id
      if (assetId) {
        playPreview(voiceCode, getAudioAssetUrl(assetId))
        return
      }
      message.warning('试听任务完成但未找到音频资产')
      return
    }
    if (job.status === 'failed') {
      message.error('试听音频生成失败，请稍后重试')
      return
    }
    await pollPreviewJob(voiceCode, jobId, attempt + 1)
  } catch {
    await pollPreviewJob(voiceCode, jobId, attempt + 1)
  }
}

onBeforeUnmount(() => {
  stopPreview()
})

/* ---------------- 重新生成 ---------------- */
const regenVisible = ref(false)
const regenItem = ref<SeriesLibraryItem | null>(null)
const regenAsset = computed<Asset | null>(() => regenItem.value?.source_asset ?? null)

function openRegen(item: SeriesLibraryItem) {
  if (!item.source_asset) {
    message.warning('这条素材没有可重新生成的源资产，请使用「替换」上传新图')
    return
  }
  regenItem.value = item
  regenVisible.value = true
}

async function refreshLibrary() {
  await Promise.all([
    libraryQuery.refetch(),
    workspaceQuery.refetch(),
  ])
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="library">
    <n-spin :show="libraryLoading">
      <header class="page-head">
        <div class="head-text">
          <h2 class="page-title">公共资产</h2>
          <p class="sub">
            在「公共资产出图」出图并存入公共资产库的角色 / 场景 / 道具会汇总到这里；后续集解析完成时按同名自动引入一张独立快照。
          </p>
        </div>
        <div class="head-meta">
          <span class="meta-chip">公共素材 <b>{{ totalCount }}</b></span>
        </div>
      </header>

      <n-tabs v-model:value="activeTab" type="line" animated>
        <n-tab-pane
          v-for="tab in (['character', 'scene', 'prop'] as const)"
          :key="tab"
          :name="tab"
          :tab="TYPE_LABEL[tab]"
        >
          <div class="toolbar">
            <n-input
              v-model:value="keywordInput"
              size="small"
              clearable
              placeholder="搜索名称"
              class="search"
            />
            <span class="hint">
              {{ items.length }} 个{{ TYPE_LABEL[tab] }}
              <template v-if="libraryQuery.isFetching.value"> · 加载中…</template>
            </span>
          </div>

          <div v-if="!items.length" class="empty-block">
            <p>还没有{{ TYPE_LABEL[tab] }}素材。</p>
            <p class="hint">在「公共资产出图」完成出图并存入公共资产库后，这里会自动出现。</p>
          </div>

          <div v-else class="asset-grid">
            <article v-for="item in items" :key="item.id" class="asset-card">
              <div class="card-cover">
                <n-image
                  :src="item.thumb_url || item.file_url"
                  :alt="item.name"
                  object-fit="cover"
                  class="cover-img"
                />
                <span v-if="replaceBusyId === item.id" class="cover-busy">替换中…</span>
              </div>

              <div class="card-body">
                <template v-if="editingId === item.id">
                  <n-input
                    v-model:value="editingName"
                    size="tiny"
                    maxlength="200"
                    @keydown.enter="renameMutation.mutate(item)"
                    @keydown.esc="cancelRename"
                  />
                  <div class="edit-actions">
                    <n-button
                      size="tiny"
                      type="primary"
                      :loading="renameMutation.isPending.value"
                      @click="renameMutation.mutate(item)"
                    >
                      保存
                    </n-button>
                    <n-button size="tiny" quaternary @click="cancelRename">取消</n-button>
                  </div>
                </template>
                <template v-else>
                  <div class="name-row">
                    <b class="asset-name" :title="item.name">{{ item.name }}</b>
                    <button type="button" class="rename-link" @click="startRename(item)">改名</button>
                  </div>
                  <span class="asset-meta">{{ sourceLabel(item) }}</span>
                  <span v-if="item.asset_type === 'character'" class="asset-meta">
                    音色：{{ item.voice?.voice_name || '未设置' }}
                  </span>
                  <div class="card-actions">
                    <n-button
                      v-if="item.asset_type === 'character'"
                      size="tiny"
                      quaternary
                      @click="openVoice(item)"
                    >
                      {{ item.voice ? '改音色' : '设音色' }}
                    </n-button>
                    <n-button size="tiny" quaternary @click="pickReplace(item)">替换</n-button>
                    <n-button
                      size="tiny"
                      quaternary
                      :disabled="!item.source_asset"
                      @click="openRegen(item)"
                    >
                      重新生成
                    </n-button>
                    <n-button size="tiny" quaternary @click="confirmDelete(item)">移除</n-button>
                  </div>
                </template>
              </div>
            </article>
          </div>
        </n-tab-pane>
      </n-tabs>

      <input
        ref="fileInput"
        type="file"
        accept="image/png,image/jpeg,image/webp,image/bmp"
        class="hidden-input"
        @change="onFilePicked"
      />

      <AssetRegenDrawer
        v-model:show="regenVisible"
        :asset="regenAsset"
        @refresh="refreshLibrary"
      />

      <n-modal
        v-model:show="voiceModalVisible"
        preset="card"
        title="角色音色"
        class="voice-modal"
        :style="{ width: '560px', maxWidth: '92vw' }"
        @after-leave="stopPreview"
      >
        <p class="voice-hint">
          系列内统一音色：保存后仅对之后新引入的同名角色自动继承为已确认音色，已引入的集不受影响。
        </p>
        <n-spin :show="systemVoicesQuery.isPending.value">
          <n-empty
            v-if="!systemVoices.length"
            description="系统音色库为空或已全部停用"
          />
          <div v-else class="voice-grid">
            <div
              v-for="v in systemVoices"
              :key="v.id"
              class="voice-option"
              :class="{ active: selectedVoiceId === v.id }"
              role="button"
              tabindex="0"
              @click="selectedVoiceId = v.id"
              @keydown.enter="selectedVoiceId = v.id"
            >
              <div class="voice-option-main">
                <div class="voice-option-name">
                  {{ v.name }}
                  <n-tag size="tiny" :bordered="false">
                    {{ v.gender_presentation === 'male' ? '男' : '女' }}
                  </n-tag>
                </div>
                <div class="voice-option-desc">{{ v.description }}</div>
              </div>
              <div class="voice-option-actions">
                <n-button
                  size="tiny"
                  :loading="previewingCodes.has(v.voice_code)"
                  @click.stop="togglePreview(v)"
                >
                  {{ playingCode === v.voice_code ? '停止' : '试听' }}
                </n-button>
              </div>
            </div>
          </div>
        </n-spin>
        <template #footer>
          <div class="voice-modal-foot">
            <n-button
              size="small"
              quaternary
              :disabled="!voiceTarget?.voice"
              :loading="voiceSaving"
              @click="clearVoice"
            >
              清除音色
            </n-button>
            <div class="voice-modal-foot-right">
              <n-button size="small" @click="closeVoice">取消</n-button>
              <n-button
                size="small"
                type="primary"
                :disabled="!selectedVoiceId"
                :loading="voiceSaving"
                @click="saveVoice"
              >
                保存
              </n-button>
            </div>
          </div>
        </template>
      </n-modal>
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.page-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 22px;
  font-weight: 600;
  color: var(--text-primary);
}
.sub {
  margin: var(--sp-2) 0 var(--sp-5);
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-secondary);
  max-width: 720px;
}
.head-meta {
  padding-top: var(--sp-2);
}
.meta-chip {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  padding: 4px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  font-size: 12px;
  color: var(--text-tertiary);
}
.meta-chip b {
  font-family: var(--font-mono);
  font-size: 14px;
  color: var(--text-primary);
}
.toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
  flex-wrap: wrap;
}
.search {
  max-width: 280px;
}
.hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.asset-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: var(--sp-5) var(--sp-3);
}
.asset-card {
  min-width: 0;
  background: transparent;
}
.card-cover {
  position: relative;
  aspect-ratio: 3 / 4;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  overflow: hidden;
}
.asset-card:hover .card-cover,
.asset-card:focus-within .card-cover {
  border-color: var(--border-strong);
}
.cover-img {
  width: 100%;
  height: 100%;
  display: block;
}
.cover-img :deep(img) {
  width: 100%;
  height: 100%;
  object-fit: cover;
  cursor: zoom-in;
  transition: transform 160ms var(--ease-out);
}
.asset-card:hover .cover-img :deep(img) {
  transform: scale(1.02);
}
@media (prefers-reduced-motion: reduce) {
  .cover-img :deep(img) {
    transition: none;
  }
  .asset-card:hover .cover-img :deep(img) {
    transform: none;
  }
}
.cover-busy {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  color: #fff;
  background: rgba(0, 0, 0, 0.5);
}
.card-body {
  padding: var(--sp-2) 2px 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.name-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
}
.asset-name {
  font-size: 13.5px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rename-link {
  flex: none;
  padding: 0;
  border: none;
  background: none;
  font-size: 11px;
  color: var(--text-tertiary);
  cursor: pointer;
}
.rename-link:hover {
  color: var(--brand-hover);
}
.asset-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.card-actions {
  display: flex;
  gap: var(--sp-2);
  margin-top: var(--sp-1);
  padding-top: var(--sp-1);
  border-top: 1px solid var(--border-subtle);
  flex-wrap: wrap;
}
.edit-actions {
  display: flex;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.empty-block {
  padding: var(--sp-10) var(--sp-4);
  text-align: center;
  color: var(--text-secondary);
  font-size: 13px;
  border: 1px dashed var(--border-subtle);
  border-radius: var(--radius-lg);
}
.empty-block p {
  margin: 0 0 var(--sp-2);
}
.hidden-input {
  display: none;
}
.voice-hint {
  margin: 0 0 var(--sp-3);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.voice-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--sp-2);
  max-height: 52vh;
  overflow-y: auto;
}
.voice-option {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-2);
  padding: 10px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  cursor: pointer;
  transition: border-color 120ms var(--ease-out), background 120ms var(--ease-out);
}
.voice-option:hover {
  border-color: var(--border-strong);
}
.voice-option.active {
  border-color: var(--brand);
  background: var(--brand-soft, rgba(99, 102, 241, 0.08));
}
.voice-option-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.voice-option-name {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.voice-option-desc {
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-tertiary);
}
.voice-option-actions {
  flex: none;
}
.voice-modal-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
}
.voice-modal-foot-right {
  display: flex;
  gap: var(--sp-2);
}
@media (max-width: 520px) {
  .voice-grid {
    grid-template-columns: 1fr;
  }
}
</style>
