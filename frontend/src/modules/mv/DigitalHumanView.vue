<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { NButton, NIcon, useMessage } from 'naive-ui'
import { ArrowBackOutline, MicOutline, PersonOutline } from '@vicons/ionicons5'
import MvToolView from './MvToolView.vue'
import DigitalAvatarPanel from './DigitalAvatarPanel.vue'
import { avatarImageUrl } from '@/api/digitalAvatars'
import type { AvatarProfile } from '@/api/digitalAvatars'
import type { MvMeta } from '@/api/mv'

type StudioTab = 'compose' | 'avatars'

const route = useRoute()
const router = useRouter()
const message = useMessage()

const pageRef = ref<HTMLElement | null>(null)
const activeTab = ref<StudioTab>(route.query.tab === 'avatars' ? 'avatars' : 'compose')
const avatarCount = ref(0)
const meta = ref<MvMeta | null>(null)
const selectedAvatar = ref<AvatarProfile | null>(null)

const selectedAvatarThumbUrl = computed(() => {
  const profile = selectedAvatar.value
  if (!profile) return null
  const slot = profile.has_composite
    ? 'composite'
    : profile.has_portrait
      ? 'portrait'
      : profile.has_default_scene
        ? 'default_scene'
        : null
  return slot ? avatarImageUrl(profile.id, slot) : null
})

function setTab(
  tab: StudioTab,
  options: { updateRoute?: boolean; scroll?: boolean } = {},
): void {
  const { updateRoute = true, scroll = true } = options
  const changed = activeTab.value !== tab
  activeTab.value = tab

  if (updateRoute) {
    const query = { ...route.query }
    if (tab === 'avatars') query.tab = 'avatars'
    else delete query.tab
    void router.replace({ query })
  }

  if (changed && scroll) {
    void nextTick(() => pageRef.value?.scrollIntoView({ block: 'start' }))
  }
}

function onTabKeydown(event: KeyboardEvent, current: StudioTab): void {
  let next: StudioTab | null = null
  if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') {
    next = current === 'compose' ? 'avatars' : 'compose'
  } else if (event.key === 'Home') {
    next = 'compose'
  } else if (event.key === 'End') {
    next = 'avatars'
  }
  if (!next) return
  event.preventDefault()
  setTab(next, { scroll: false })
  void nextTick(() => {
    document.getElementById(`studio-tab-${next}`)?.focus()
  })
}

function onSelect(profile: AvatarProfile | null): void {
  selectedAvatar.value = profile
  if (!profile) return
  message.success(`已选用数字人：${profile.name}`)
  setTab('compose')
}

function onAvatarUpdated(profile: AvatarProfile): void {
  // 编辑的正是当前选用档案时，同步刷新口播表单的形象/音色/外观
  if (selectedAvatar.value?.id === profile.id) {
    selectedAvatar.value = profile
    message.success('当前数字人资料已同步更新')
  }
}

function clearAvatar(): void {
  selectedAvatar.value = null
  message.info('已清空所选档案，可手动上传口播参考图')
}

function openAvatarLibrary(): void {
  setTab('avatars')
}

function onAvatarCountChange(count: number): void {
  avatarCount.value = count
}

function onMetaChange(value: MvMeta | null): void {
  meta.value = value
}

watch(
  () => route.query.tab,
  (tab) => {
    const next: StudioTab = tab === 'avatars' ? 'avatars' : 'compose'
    if (next !== activeTab.value) setTab(next, { updateRoute: false, scroll: false })
  },
)
</script>

<template>
  <section ref="pageRef" class="page digital-human-view">
    <header class="studio-head">
      <div class="studio-head-main">
        <NButton
          class="studio-back"
          quaternary
          circle
          aria-label="返回上一页"
          title="返回"
          @click="router.back()"
        >
          <template #icon><NIcon :component="ArrowBackOutline" :size="18" /></template>
        </NButton>
        <div class="studio-heading">
          <div class="studio-title-row">
            <h1 class="page-title">口播创作</h1>
            <span
              v-if="meta"
              class="status-tag"
              :class="meta.enabled ? 'is-succeeded' : 'is-pending'"
            >
              {{ meta.enabled ? '已启用' : '未启用' }}
            </span>
          </div>
          <p class="page-subtitle">
            选数字人、写文案或上传录音生成口播；形象、外观约束与默认音色来自数字人档案。
          </p>
        </div>
      </div>
    </header>

    <div class="studio-tabs" role="tablist" aria-label="口播工作室">
      <button
        id="studio-tab-compose"
        type="button"
        class="studio-tab"
        :class="{ 'is-active': activeTab === 'compose' }"
        role="tab"
        :aria-selected="activeTab === 'compose'"
        aria-controls="studio-panel-compose"
        :tabindex="activeTab === 'compose' ? 0 : -1"
        @click="setTab('compose')"
        @keydown="onTabKeydown($event, 'compose')"
      >
        <NIcon :component="MicOutline" :size="15" />
        <span>口播创作</span>
        <span v-if="selectedAvatar" class="studio-tab-flag" :title="`已选用：${selectedAvatar.name}`">
          已选 · {{ selectedAvatar.name }}
        </span>
      </button>
      <button
        id="studio-tab-avatars"
        type="button"
        class="studio-tab"
        :class="{ 'is-active': activeTab === 'avatars' }"
        role="tab"
        :aria-selected="activeTab === 'avatars'"
        aria-controls="studio-panel-avatars"
        :tabindex="activeTab === 'avatars' ? 0 : -1"
        @click="setTab('avatars')"
        @keydown="onTabKeydown($event, 'avatars')"
      >
        <NIcon :component="PersonOutline" :size="15" />
        <span>数字人档案库</span>
        <span class="studio-tab-count" aria-hidden="true">{{ avatarCount }}</span>
      </button>
    </div>

    <div
      v-show="activeTab === 'compose'"
      id="studio-panel-compose"
      class="studio-panel"
      role="tabpanel"
      aria-labelledby="studio-tab-compose"
    >
      <MvToolView
        task-type="digital"
        embedded
        :avatar-profile-id="selectedAvatar?.id ?? null"
        :avatar-profile-name="selectedAvatar?.name ?? null"
        :avatar-profile-voice-id="selectedAvatar?.voice_library_id ?? null"
        :avatar-profile-visual-prompt="selectedAvatar?.visual_prompt ?? null"
        :avatar-profile-thumb-url="selectedAvatarThumbUrl"
        @clear-avatar="clearAvatar"
        @open-avatar-library="openAvatarLibrary"
        @meta-change="onMetaChange"
      />
    </div>

    <div
      v-show="activeTab === 'avatars'"
      id="studio-panel-avatars"
      class="studio-panel"
      role="tabpanel"
      aria-labelledby="studio-tab-avatars"
    >
      <DigitalAvatarPanel
        :selected-id="selectedAvatar?.id ?? null"
        :selected-name="selectedAvatar?.name ?? null"
        @select="onSelect"
        @update:selected="onAvatarUpdated"
        @count-change="onAvatarCountChange"
      />
    </div>
  </section>
</template>

<style scoped>
.digital-human-view {
  min-width: 0;
}

.studio-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  margin-bottom: var(--sp-4);
}

.studio-head-main {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-3);
  min-width: 0;
}

.studio-back {
  flex: none;
  margin-top: 2px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-panel);
}

.studio-heading {
  min-width: 0;
}

.studio-title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-3);
}

.studio-title-row .page-title {
  margin: 0;
  font-size: 30px;
  line-height: 1.2;
}

.studio-tabs {
  display: flex;
  align-items: stretch;
  gap: var(--sp-1);
  margin-bottom: var(--sp-5);
  overflow-x: auto;
  border-bottom: 1px solid var(--border-subtle);
  scrollbar-width: none;
}

.studio-tabs::-webkit-scrollbar {
  display: none;
}

.studio-tab {
  position: relative;
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: 7px;
  max-width: 100%;
  padding: 9px 14px 11px;
  border: 0;
  border-bottom: 2px solid transparent;
  border-radius: var(--radius-sm) var(--radius-sm) 0 0;
  background: transparent;
  color: var(--text-secondary);
  font-family: var(--font-ui);
  font-size: 13.5px;
  font-weight: 500;
  line-height: 1.4;
  white-space: nowrap;
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background var(--transition-fast),
    border-color var(--transition-fast);
}

.studio-tab:hover {
  color: var(--text-primary);
  background: var(--bg-sunken);
}

.studio-tab.is-active {
  border-bottom-color: var(--brand-primary);
  color: var(--brand-hover);
  font-weight: 600;
}

.studio-tab:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.studio-tab > .n-icon {
  flex: none;
  opacity: 0.72;
}

.studio-tab.is-active > .n-icon {
  color: var(--brand-primary);
  opacity: 1;
}

.studio-tab-count {
  min-width: 20px;
  padding: 0 6px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: var(--bg-sunken);
  font-family: var(--font-mono);
  font-size: 10px;
  font-variant-numeric: tabular-nums;
  line-height: 16px;
  text-align: center;
  color: var(--text-tertiary);
}

.studio-tab.is-active .studio-tab-count {
  border-color: var(--brand-line);
  background: var(--brand-soft);
  color: var(--brand-hover);
}

.studio-tab-flag {
  max-width: 140px;
  padding: 0 6px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--brand-soft);
  font-size: 10px;
  line-height: 16px;
  color: var(--brand-hover);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.studio-panel {
  min-width: 0;
}

@media (max-width: 640px) {
  .studio-head-main {
    width: 100%;
  }

  .studio-title-row .page-title {
    font-size: 26px;
  }

  .studio-tab {
    padding: 9px 10px 11px;
    font-size: 13px;
  }

  .studio-tab-flag {
    display: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  .studio-tab {
    transition: none;
  }
}
</style>
