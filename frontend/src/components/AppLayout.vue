<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import logoUrl from '@/assets/logo.svg'
import logoCyanUrl from '@/assets/logo-cyan.svg'
import { useRoute, useRouter } from 'vue-router'
import { NIcon, NLayout, NLayoutContent, NModal, useMessage } from 'naive-ui'
import { ArrowBackOutline, ChevronBackOutline, ChevronForwardOutline } from '@vicons/ionicons5'
import { useAgentStore } from '@/stores/agent'
import { useAgentGoalStore } from '@/stores/agentGoal'
import { usePreferencesStore } from '@/stores/preferences'
import { useQuery } from '@tanstack/vue-query'
import { getProject } from '@/api/projects'
import { getProjectSeriesContext } from '@/api/seriesV3'
import { listComfyuiInstances } from '@/api/settings'
import { onWorkspaceEvent, startWorkspaceEvents, useWorkspaceEvents } from '@/composables/useWorkspaceEvents'
import { initContextRevision, setContextConflictHandler } from '@/services/workspaceNavigation'
import type { WorkspaceEvent } from '@/api/workspace'
import type { ProjectSeriesEpisodeLink } from '@/types/seriesV3'
import ProjectProgressRail from '@/components/ProjectProgressRail.vue'
import DirectorAgentPanel from '@/components/DirectorAgentPanel.vue'
import ComfyUIMark from '@/components/ComfyUIMark.vue'

const route = useRoute()
const router = useRouter()
const agent = useAgentStore()
const goalStore = useAgentGoalStore()
const prefs = usePreferencesStore()
const isCyan = computed(() => prefs.theme === 'cyan')
const brandLogo = computed(() => (isCyan.value ? logoCyanUrl : logoUrl))
const { connected } = useWorkspaceEvents()
/** 说明：目标/计划/步骤的展示状态只来自后端查询接口，事件仅作为「需要刷新」的信号。 */
// 断线重连后补齐窗口内可能错过的事件：只刷新已加载的非终态目标
watch(connected, (now, before) => {
  if (now && !before) void goalStore.refreshAllLoaded()
})
// 浏览器后台时 SSE 可能被挂起，回到前台补一次
function onVisibilityChange() {
  if (document.visibilityState === 'visible') void goalStore.refreshAllLoaded()
}

// ── 工作台事件流（V2 Phase 3）──
// 在应用外壳层启动一次，与任何业务页面的挂载/卸载无关（任务不依赖页面生命周期）。
// 这里只做两件事：启动连接 + 订阅导航事件回写 store；不承载业务状态。
let offWorkspaceEvent: (() => void) | null = null
onMounted(() => {
  startWorkspaceEvents()
  // 页面上下文版本号初始化：刷新后本地从 0 开始会必然冲突，启动时读取服务端当前值
  void initContextRevision()
  // 冲突回调：如实提示，不静默覆盖服务端上下文
  setContextConflictHandler(({ currentRevision, expectedRevision }) => {
    agent.navNotice =
      `页面上下文已被更新（本地 ${expectedRevision} / 服务端 ${currentRevision}），已同步最新版本，操作未丢失`
  })
  offWorkspaceEvent = onWorkspaceEvent((ev: WorkspaceEvent) => {
    // 导航事件：仅在本端尚未由 chat 响应写入提示时兜底展示，不重复提示
    if (ev.event_type === 'workspace.navigate' && !agent.navNotice && ev.route_name) {
      agent.navNotice = `已按 Agent 指令切换到「${ev.route_name}」`
    }
    // 目标相关事件：交给 store 做节流刷新（终态目标不刷新，未加载目标不请求）
    goalStore.handleWorkspaceEvent(ev)
  })
  document.addEventListener('visibilitychange', onVisibilityChange)
})
onUnmounted(() => {
  // 只解除本组件订阅，不关闭全局连接（其他消费者仍在用）
  offWorkspaceEvent?.()
  offWorkspaceEvent = null
  document.removeEventListener('visibilitychange', onVisibilityChange)
  setContextConflictHandler(null)
})
/** 助手面板是否以文档流形式占用右侧空间（窄屏由面板自身改为浮层） */
const isAgentDocked = computed(() => agent.panelOpen)

const projectId = computed(() => route.params.id as string | undefined)
/** 仅项目级路由才视为项目页；系列相关路由同样带 id 参数，不能误判 */
const PROJECT_ROUTE_NAMES = [
  'script',
  'parse',
  'storyboard-images',
  'storyboard',
  'assets',
  'compose',
]
const isProjectPage = computed(
  () => Boolean(projectId.value) && PROJECT_ROUTE_NAMES.includes(String(route.name ?? '')),
)
/** 连续集相关路由统一高亮「作品」入口 */
const SERIES_ROUTE_NAMES = [
  'series-create',
  'series-detail',
  'series-episodes',
  'series-assets',
  'series-library',
  'series-import',
  'series-chapters',
  'series-entities',
  'series-scripts',
  'series-analysis',
  'series-final-videos',
  'series-continue',
  'episode-review',
]
/** 导演台为固定视口布局：页面级滚动条不滚动，改由页面内部面板各自滚动 */
const isFixedViewport = computed(() => route.name === 'director')

/** 全局导航入口：作品（含单集项目与系列）| 导演台 | 设置。导演台入口于 2026-11-25 恢复顶栏直达。
 *  任务中心已下线（2026-11-19）：任务进度改为在产出它的页面内联展示（分镜图/资产/剧本页自带进度），
 *  不再需要一个独立的全局任务列表页。 */
const topMenuOptions = [
  { label: '作品', key: 'projects' },
  { label: '导演台', key: 'director' },
  { label: '设置', key: 'settings' },
]

/** 作品页与项目内页面统一高亮「作品」入口 */
const activeKey = computed(() => {
  const name = String(route.name ?? '')
  if (isProjectPage.value || SERIES_ROUTE_NAMES.includes(name)) return 'projects'
  return name
})

function goMenu(key: string) {
  void router.push({ name: key })
}

/** 面包屑第二级：项目名（与各页面 ['project', id] 共用同一个 Query 缓存，不重复请求） */
const projectQuery = useQuery({
  queryKey: computed(() => ['project', projectId.value]),
  queryFn: () => getProject(projectId.value!),
  enabled: computed(() => isProjectPage.value),
})
const projectName = computed(() => projectQuery.data.value?.name ?? '')
/** 单集项目所属连续集：用于顶部「返回系列」入口（普通项目返回 null，不显示） */
const projectSeriesQuery = useQuery({
  queryKey: computed(() => ['project-series-context', projectId.value]),
  queryFn: () => getProjectSeriesContext(projectId.value!),
  enabled: computed(() => isProjectPage.value),
  staleTime: 60_000,
})
const projectSeries = computed(() => projectSeriesQuery.data.value ?? null)
const currentEpisodeNumber = computed(() => projectSeries.value?.episode_number ?? 0)
const totalEpisodes = computed(() =>
  Math.max(projectSeries.value?.total_episodes ?? 0, currentEpisodeNumber.value),
)
const prevEpisode = computed(() => projectSeries.value?.prev_episode ?? null)
const nextEpisode = computed(() => projectSeries.value?.next_episode ?? null)

function padEpisode(value: number) {
  return String(value).padStart(2, '0')
}

function episodeNavTitle(ep: ProjectSeriesEpisodeLink | null, direction: 'prev' | 'next') {
  if (!ep) return direction === 'prev' ? '已是第一集' : '已是最后一集'
  const prefix = direction === 'prev' ? '返回上一集' : '返回下一集'
  const name = `第 ${ep.episode_number} 集${ep.episode_title ? ` · ${ep.episode_title}` : ''}`
  return ep.project_id ? `${prefix}：${name}` : `${prefix}：${name}（尚未创建项目，前往提交剧本）`
}

function episodeNavAria(ep: ProjectSeriesEpisodeLink | null, direction: 'prev' | 'next') {
  const prefix = direction === 'prev' ? '返回上一集' : '返回下一集'
  if (!ep) return `${prefix}（${direction === 'prev' ? '已是第一集' : '已是最后一集'}）`
  const name = `第 ${ep.episode_number} 集${ep.episode_title ? `，${ep.episode_title}` : ''}`
  return ep.project_id ? `${prefix}：${name}` : `${prefix}：${name}，尚未创建项目`
}

/** 切换相邻剧集：有工作空间时保持当前制作步骤，否则进入该集的剧本提交/解析入口 */
function goEpisode(ep: ProjectSeriesEpisodeLink | null) {
  const ctx = projectSeries.value
  if (!ep || !ctx) return
  const routeName = String(route.name ?? '')
  if (ep.project_id && PROJECT_ROUTE_NAMES.includes(routeName)) {
    void router.push({ name: routeName, params: { id: ep.project_id } })
    return
  }
  void router.push({ name: 'series-episode', params: { id: ctx.series_id, episodeId: ep.episode_id } })
}

function goProjects() {
  if (isProjectPage.value) void router.push('/')
}
function goSeriesBack() {
  const ctx = projectSeries.value
  if (!ctx?.series_id) return
  void router.push({ name: 'series-episodes', params: { id: ctx.series_id } })
}

// ── 顶栏 ComfyUI 快捷入口 ──
// 语义：把「设置页里配好的 ComfyUI 实例地址」变成一次点击可达的外部链接。
// 布局与视觉参照左侧品牌按钮（图标 + 文字同基线并排），但它是全局辅助入口，
// 按 DESIGN.md 第 8 节必须低于主 CTA：--bg-elevated + --border-strong 的次级按钮，
// 品牌色只出现在图标里，不做实心品牌填充。
const message = useMessage()
const instancesQuery = useQuery({
  queryKey: ['comfyui-instances'],
  queryFn: () => listComfyuiInstances(),
  // 设置页保存后会 invalidate 同一个 key，这里不需要轮询
  staleTime: 30_000,
})
/** 可打开的候选：只取「启用 + 地址非空」，并按地址去重 */
const comfyTargets = computed(() => {
  const seen = new Set<string>()
  const list: string[] = []
  for (const inst of instancesQuery.data.value ?? []) {
    const url = (inst.base_url ?? '').trim()
    if (!inst.enabled || !url || seen.has(url)) continue
    seen.add(url)
    list.push(url)
  }
  return list
})
/** 标记尺寸跟随主题与字号档：
 *  暖钨丝主题宽屏 18px / 窄屏 16px；电青主题沿用旧规格 宽屏 26px / 窄屏 20px。
 *  用 ref + medquery 读视口而不是给 SVG 加媒体查询——SVG 的 width/height 是属性，
 *  CSS 媒体查询改不了，只能由 JS 传值。 */
const smallViewport = ref(false)
let mq: MediaQueryList | null = null
const syncMarkSize = () => {
  smallViewport.value = window.matchMedia('(max-width: 480px)').matches
}
const markSize = computed(() => {
  if (isCyan.value) return smallViewport.value ? 20 : 26
  return smallViewport.value ? 16 : 18
})
onMounted(() => {
  syncMarkSize()
  mq = window.matchMedia('(max-width: 480px)')
  mq.addEventListener('change', syncMarkSize)
})
onUnmounted(() => mq?.removeEventListener('change', syncMarkSize))
const comfyCount = computed(() => comfyTargets.value.length)
/** 入口点击后的三种分支：0 个 → 提示弹窗；1 个 → 直接新标签页打开；多个 → 选择弹窗 */
const comfyModal = ref<'none' | 'choose' | null>(null)
/** 弹窗标题 id：给 role=dialog 提供可访问名 */
const COMFY_DIALOG_TITLE_ID = 'comfy-dialog-title'
/** 入口的可访问名与原生 title：把「点了会发生什么」说清楚，不依赖视觉推断 */
const comfyAriaLabel = computed(() => {
  if (comfyCount.value === 0) return '打开 ComfyUI（尚未配置实例）'
  if (comfyCount.value === 1) return `在新标签页打开 ${comfyTargets.value[0]}`
  return `打开 ComfyUI（共 ${comfyCount.value} 个可用实例，点击选择）`
})
const comfyEntryTitle = computed(() => {
  if (comfyCount.value === 0) return '尚未配置 ComfyUI 实例'
  if (comfyCount.value === 1) return `在新标签页打开 ${comfyTargets.value[0]}`
  return `选择要打开的 ComfyUI 实例（共 ${comfyCount.value} 个）`
})

/** 打开外部地址：新标签页，不接管当前工作台上下文。
 *  注意不能用 window.open(url, '_blank', 'noopener') —— 带 noopener 特性时规范要求返回 null，
 *  会被下面的判空误判成「被拦截」并弹出假警告。改为打开后手动断开 opener 引用。 */
function openComfy(url: string) {
  const target = /^https?:\/\//i.test(url) ? url : `http://${url}`
  const win = window.open(target, '_blank')
  if (!win) {
    message.warning('浏览器拦截了新标签页，请允许弹出窗口后重试')
    return
  }
  // 断开反向引用，效果等同 noopener，但不影响拿返回值
  try {
    win.opener = null
  } catch {
    /* 跨域时部分浏览器禁止赋值，忽略即可 */
  }
}

function onComfyClick() {
  // 首次查询未完成时结论不可靠，先不响应（模板上用 aria-busy 说明正在读取）
  if (instancesQuery.isLoading.value) return
  const list = comfyTargets.value
  // 零实例：先弹窗说明原因，用户确认后才跳转，避免点击瞬间页面被切走像误触
  if (!list.length) {
    comfyModal.value = 'none'
    return
  }
  // 单实例：没有「选择」这一步，直接在新标签页打开
  if (list.length === 1) {
    openComfy(list[0])
    return
  }
  // 多实例：弹窗让用户选，选中即打开
  comfyModal.value = 'choose'
}

/** 未配置时的确认动作：带上 tab 参数直接落在 ComfyUI 配置区，少一次翻找 */
function goComfySettings() {
  comfyModal.value = null
  void router.push({ name: 'settings', query: { tab: 'comfyui' } })
}

/** 多实例选择：选中即打开新标签页，并关闭弹窗 */
function chooseComfy(url: string) {
  comfyModal.value = null
  openComfy(url)
}


</script>

<template>
  <n-layout class="app-layout">
    <!-- 电青主题专用的顶部品牌渐变细线；暖钨丝主题隐藏 -->
    <div class="top-hairline" aria-hidden="true" />

    <header class="app-header">
      <div class="header-bar">
        <button type="button" class="brand" aria-label="返回作品列表" @click="router.push('/')">
          <img class="brand-mark" :src="brandLogo" alt="" />
          <span class="brand-name">Director Lab</span>
        </button>

        <nav class="top-nav" aria-label="主导航">
          <button
            v-for="item in topMenuOptions"
            :key="item.key"
            type="button"
            class="nav-item"
            :class="{ 'is-active': activeKey === item.key }"
            :aria-current="activeKey === item.key ? 'page' : undefined"
            @click="goMenu(item.key)"
          >
            {{ item.label }}
          </button>
        </nav>

        <!-- 右列只保留 ComfyUI 快捷入口（全局常驻辅助操作）。
             该列宽度不影响导航居中：左右两列都是 minmax(0,1fr)，严格等宽。 -->
        <div class="header-right">
          <button
            type="button"
            class="comfy-entry"
            :aria-label="comfyAriaLabel"
            :aria-haspopup="comfyCount > 1 ? 'dialog' : undefined"
            :title="comfyEntryTitle"
            @click="onComfyClick"
          >
            <ComfyUIMark :size="markSize" />
            <span class="comfy-label">Comfy<span class="comfy-label-accent">UI</span></span>
          </button>
        </div>
      </div>
    </header>
    <!-- 项目内页面：面包屑与返回系列收进顶栏下方的上下文条，
         不再与顶栏导航争抢右侧宽度，窄屏同样完整保留。 -->
    <nav v-if="isProjectPage" class="context-bar" aria-label="当前位置与剧集切换">
      <div class="context-bar-inner">
        <div class="crumb-trail">
          <button type="button" class="crumb-link" @click="goProjects()">作品</button>
          <template v-if="projectName">
            <span class="crumb-sep" aria-hidden="true">/</span>
            <span class="crumb-current" :title="projectName">{{ projectName }}</span>
          </template>
        </div>
        <div v-if="projectSeries" class="episode-nav" role="group" aria-label="切换剧集">
          <button
            type="button"
            class="episode-step is-prev"
            :disabled="!prevEpisode"
            :title="episodeNavTitle(prevEpisode, 'prev')"
            :aria-label="episodeNavAria(prevEpisode, 'prev')"
            @click="goEpisode(prevEpisode)"
          >
            <n-icon :component="ChevronBackOutline" :size="14" aria-hidden="true" />
            <span>返回上一集</span>
          </button>
          <span class="episode-counter" :title="`第 ${currentEpisodeNumber} 集，共 ${totalEpisodes} 集`">
            <span class="visually-hidden">第 {{ currentEpisodeNumber }} 集，共 {{ totalEpisodes }} 集</span>
            <span class="episode-counter-unit" aria-hidden="true">第</span>
            <span class="episode-counter-cur" aria-hidden="true">{{ padEpisode(currentEpisodeNumber) }}</span>
            <span class="episode-counter-sep" aria-hidden="true">/</span>
            <span class="episode-counter-total" aria-hidden="true">{{ padEpisode(totalEpisodes) }}</span>
            <span class="episode-counter-unit" aria-hidden="true">集</span>
          </span>
          <button
            type="button"
            class="episode-step is-next"
            :disabled="!nextEpisode"
            :title="episodeNavTitle(nextEpisode, 'next')"
            :aria-label="episodeNavAria(nextEpisode, 'next')"
            @click="goEpisode(nextEpisode)"
          >
            <span>返回下一集</span>
            <n-icon :component="ChevronForwardOutline" :size="14" aria-hidden="true" />
          </button>
        </div>
        <button
          v-if="projectSeries?.series_id"
          type="button"
          class="series-back"
          @click="goSeriesBack"
        >
          <n-icon :component="ArrowBackOutline" :size="15" aria-hidden="true" />
          返回连续集
        </button>
      </div>
    </nav>
    <!-- ComfyUI 弹窗：未配置提示与多实例选择共用一套外壳，标题/说明/主体按状态切换，
         两种状态都由同一次实例查询结果驱动，不额外发请求。 -->
    <n-modal
      :show="comfyModal !== null"
      :mask-closable="true"
      @update:show="(v: boolean) => { if (!v) comfyModal = null }"
    >
      <div
        class="comfy-dialog"
        role="dialog"
        aria-modal="true"
        :aria-labelledby="COMFY_DIALOG_TITLE_ID"
      >
        <div class="comfy-dialog-head">
          <ComfyUIMark :size="24" />
          <h2 :id="COMFY_DIALOG_TITLE_ID" class="comfy-dialog-title">
            {{ comfyModal === 'none' ? '尚未配置 ComfyUI' : '选择要打开的 ComfyUI' }}
          </h2>
        </div>
        <p class="comfy-dialog-desc">
          {{
            comfyModal === 'none'
              ? '顶栏入口会打开设置里配置的实例地址，当前还没有可用地址。'
              : `已配置 ${comfyCount} 个可用实例，选择后将在新标签页打开。`
          }}
        </p>
        <ul v-if="comfyModal === 'choose'" class="comfy-dialog-list">
          <li v-for="(url, i) in comfyTargets" :key="url">
            <button
              type="button"
              class="comfy-option"
              :aria-label="`在新标签页打开 ${url}`"
              @click="chooseComfy(url)"
            >
              <span class="comfy-option-index">{{ String(i + 1).padStart(2, '0') }}</span>
              <span class="comfy-option-url" :title="url">{{ url }}</span>
            </button>
          </li>
        </ul>
        <div class="comfy-dialog-actions">
          <button
            v-if="comfyModal === 'none'"
            type="button"
            class="comfy-btn is-primary"
            @click="goComfySettings"
          >
            前往设置
          </button>
          <button type="button" class="comfy-btn" @click="comfyModal = null">
            {{ comfyModal === 'none' ? '稍后再说' : '取消' }}
          </button>
        </div>
      </div>
    </n-modal>

    <n-layout-content class="app-content" :class="{ 'is-fixed': isFixedViewport }">
      <div
        class="content-body"
        :class="{ 'has-agent': isProjectPage, 'is-agent-docked': isAgentDocked }"
      >
        <ProjectProgressRail v-if="isProjectPage && projectId" :project-id="projectId" />
        <div class="content-main">
          <!-- 页面导航由左侧「制作流程」竖列承担（6 个步骤页各自独立成节点），不再重复挂载工作区竖列 -->
          <slot />
        </div>
        <DirectorAgentPanel v-if="route.name !== 'director'" />
      </div>
    </n-layout-content>
  </n-layout>
</template>

<style scoped>
.app-layout {
  height: 100vh;
  height: 100dvh;
  background: var(--bg-base);
}
/* 外壳纵向排布：顶栏 / 上下文条 / 可滚动内容区 */
.app-layout :deep(> .n-layout-scroll-container) {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* 调音台式平直顶栏：与左栏同为深一档的底，靠底部一条细线与工作区划分 */
.app-header {
  position: sticky;
  top: 0;
  z-index: 15;
  flex: 0 0 auto;
  padding: 0 var(--sp-6);
  background: var(--bg-sunken);
  border-bottom: 1px solid var(--border-subtle);
}

.header-bar {
  display: grid;
  /* 两翼严格等宽（minmax(0,1fr)），中列导航恒在几何中心 */
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: var(--sp-4);
  width: 100%;
  max-width: 1680px;
  height: var(--app-header-height);
  margin: 0 auto;
  min-width: 0;
}

.brand {
  display: flex;
  align-items: center;
  gap: 9px;
  min-height: 28px;
  min-width: 28px;
  flex-shrink: 0;
  justify-self: start;
  cursor: pointer;
  user-select: none;
  appearance: none;
  background: none;
  border: 0;
  padding: 0;
  color: inherit;
  font: inherit;
}

.brand-mark {
  width: 24px;
  height: 24px;
  display: block;
}

.brand-name {
  font-family: var(--font-display);
  font-size: 19px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 主导航：三个通道标签，无胶囊无底槽，激活项用一条钨丝下划线点亮 */
.top-nav {
  display: flex;
  align-items: stretch;
  justify-content: center;
  gap: var(--sp-1);
  justify-self: center;
  height: 100%;
  min-width: 0;
  overflow-x: auto;
  scrollbar-width: none;
}
.top-nav::-webkit-scrollbar {
  display: none;
}

.nav-item {
  position: relative;
  flex-shrink: 0;
  appearance: none;
  background: none;
  border: 0;
  padding: 0 16px;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 500;
  letter-spacing: 0.04em;
  color: var(--text-secondary);
  cursor: pointer;
  transition: color var(--transition-fast);
}

.nav-item::after {
  content: '';
  position: absolute;
  left: 50%;
  bottom: 0;
  width: 18px;
  height: 2px;
  border-radius: 1px;
  background: var(--brand-primary);
  transform: translateX(-50%) scaleX(0);
  transform-origin: center;
  transition: transform var(--transition-base);
}

.nav-item:hover {
  color: var(--text-primary);
}

.nav-item.is-active {
  color: var(--text-primary);
  font-weight: 600;
}

.nav-item.is-active::after {
  transform: translateX(-50%) scaleX(1);
}

.nav-item:focus-visible {
  outline: none;
  box-shadow: inset 0 -2px 0 var(--brand-hover);
}

/* 第三列：面包屑 + ComfyUI 入口右对齐并排 */
.header-right {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  justify-self: end;
  gap: var(--sp-3);
  min-width: 0;
}

/* 上下文条：顶栏之下的位置导航（作品 / 项目名 + 返回系列） */
.context-bar {
  flex: 0 0 auto;
  padding: 0 var(--sp-6);
  background: var(--bg-base);
  border-bottom: 1px solid var(--border-subtle);
}
.context-bar-inner {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  align-items: center;
  gap: var(--sp-4);
  width: 100%;
  max-width: 1680px;
  min-height: 42px;
  margin: 0 auto;
  min-width: 0;
}
.crumb-trail {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.crumb-link {
  appearance: none;
  flex: none;
  display: inline-flex;
  align-items: center;
  min-height: 28px;
  background: none;
  border: 0;
  padding: 0;
  font-family: inherit;
  font-size: 14px;
  color: var(--text-tertiary);
  cursor: pointer;
  transition: color var(--transition-fast);
  white-space: nowrap;
}
.crumb-link:hover {
  color: var(--brand-hover);
}
.crumb-link:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
  border-radius: var(--radius-sm);
}
.crumb-sep {
  color: var(--border-strong);
  font-size: 14px;
  flex: none;
}
.crumb-current {
  min-width: 0;
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.004em;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 连续集剧集切换：类似剪辑台的走带控制——上一集 / 集数读数 / 下一集，
   整组用一条细描边胶囊收口，避免三个独立按钮与「返回连续集」争夺注意力。 */
.episode-nav {
  display: inline-flex;
  align-items: stretch;
  flex: none;
  height: 30px;
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  overflow: hidden;
}
.episode-nav > * + * {
  border-left: 1px solid var(--border-subtle);
}
.episode-step {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 0 9px;
  font-family: inherit;
  font-size: 13px;
  line-height: 1;
  color: var(--text-secondary);
  background: transparent;
  border: 0;
  cursor: pointer;
  white-space: nowrap;
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast);
}
.episode-step.is-prev {
  padding-left: 6px;
}
.episode-step.is-next {
  padding-right: 6px;
}
.episode-step .n-icon {
  transition: transform var(--transition-fast);
}
.episode-step:hover:not(:disabled) {
  color: var(--brand-primary);
  background: var(--brand-soft);
}
.episode-step.is-prev:hover:not(:disabled) .n-icon {
  transform: translateX(-2px);
}
.episode-step.is-next:hover:not(:disabled) .n-icon {
  transform: translateX(2px);
}
.episode-step:active:not(:disabled) {
  color: var(--brand-hover);
}
.episode-step:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: -2px;
}
.episode-step:disabled {
  color: var(--text-disabled);
  cursor: not-allowed;
}
.episode-counter {
  display: inline-flex;
  align-items: baseline;
  justify-content: center;
  gap: 3px;
  min-width: 84px;
  padding: 0 9px;
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 28px;
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
  user-select: none;
}
.episode-counter-unit {
  font-family: var(--font-ui);
  font-size: 11px;
  color: var(--text-tertiary);
}
.episode-counter-cur {
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--brand-primary);
}
.episode-counter-sep {
  color: var(--text-tertiary);
  opacity: 0.6;
}

/* 返回系列：随上下文条右侧对齐的次级返回键，主色文字 + 描边不填充 */
.series-back {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex: none;
  height: 30px;
  padding: 0 12px 0 8px;
  font-family: inherit;
  font-size: 14px;
  color: var(--brand-primary);
  background: transparent;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  cursor: pointer;
  white-space: nowrap;
  transition:
    color var(--transition-fast),
    border-color var(--transition-fast),
    background-color var(--transition-fast);
}
.series-back:hover {
  color: var(--brand-hover);
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.series-back:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

/* ComfyUI 快捷入口：右侧外部设备的「接口键」，低一档的辅助控件。
   标记是顶栏唯一的小面积彩色填充；文字走 display 字体 */
.comfy-entry {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  appearance: none;
  height: 32px;
  padding: 0 11px 0 8px;
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  letter-spacing: 0.02em;
  line-height: 1;
  color: var(--text-primary);
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  cursor: pointer;
  white-space: nowrap;
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast),
    border-color var(--transition-fast);
}

.comfy-entry:hover {
  color: var(--text-primary);
  background: var(--bg-elevated);
  border-color: var(--brand-line);
}

.comfy-entry:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

.comfy-label-accent {
  color: var(--brand-primary);
}

/* ComfyUI 弹窗（未配置提示 / 多实例选择）：两种状态共用一套外壳。
   容器走 DESIGN 的弹窗档：--radius-xl 圆角 + --bg-elevated 底 + --border-strong 描边，
   阴影只用弹窗专属的 --shadow-lg；内部固定『标题 + 说明 + 列表/动作』三段，
   不引入第二套按钮或输入体系。 */
.comfy-dialog {
  width: 440px;
  max-width: calc(100vw - var(--sp-8));
  padding: var(--sp-5);
  background: var(--bg-elevated);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-lg);
}
.comfy-dialog-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.comfy-dialog-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 700;
  letter-spacing: -0.01em;
  line-height: 1.3;
  color: var(--text-primary);
}
.comfy-dialog-desc {
  margin: var(--sp-3) 0 0;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}
/* 列表上限 320px + 内部滚动：实例多时不把弹窗撑出视口 */
.comfy-dialog-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  max-height: 320px;
  margin: var(--sp-4) 0 0;
  padding: 0;
  overflow-y: auto;
  list-style: none;
}
.comfy-option {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  width: 100%;
  padding: var(--sp-2) var(--sp-3);
  font: inherit;
  text-align: left;
  color: var(--text-primary);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  cursor: pointer;
  transition: background var(--transition-fast), border-color var(--transition-fast);
}
.comfy-option:hover {
  background: var(--overlay-hover);
  border-color: var(--brand-line);
}
.comfy-option:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
/* 序号徽章沿用顶栏入口的分色语义：品牌色只出现在小面积标记上 */
.comfy-option-index {
  flex: none;
  padding: 0 var(--sp-1);
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 18px;
  color: var(--brand-primary);
  background: var(--brand-soft);
  border-radius: var(--radius-pill);
  box-shadow: inset 0 0 0 1px var(--brand-line);
}
.comfy-option-url {
  min-width: 0;
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 18px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.comfy-dialog-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
  margin-top: var(--sp-5);
}
.comfy-btn {
  padding: var(--sp-1) var(--sp-4);
  font-family: inherit;
  font-size: 13px;
  color: var(--text-primary);
  background: transparent;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  cursor: pointer;
  transition: background var(--transition-fast), border-color var(--transition-fast);
}
.comfy-btn:hover {
  border-color: var(--brand-primary);
}
.comfy-btn:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.comfy-btn.is-primary {
  color: var(--text-on-brand);
  background: var(--brand-primary);
  border-color: var(--brand-primary);
}

.app-content {
  background: var(--bg-base);
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
}

.content-body {
  display: flex;
  min-height: 100%;
  width: 100%;
  max-width: 1680px;
  margin: 0 auto;
}

.content-main {
  flex: 1 1 auto;
  min-width: 0;
  overflow-x: hidden;
}
/* 助手面板展开时：面板占据自身宽度，主内容只收缩可用部分，左侧轨道与起始位置保持不变 */
.content-body.is-agent-docked .content-main {
  transition: flex-basis var(--transition-base);
}
/* 非项目页内容区高度自适应：面板吸顶并限制在视口高度内，内部自行滚动。
   仅限宽屏——窄屏（<=768px）下面板是全屏浮层，由组件内的 position: fixed 接管；
   若此处不加媒体查询，本选择器的优先级会压过组件的窄屏规则，面板会退化成
   380px 宽的 sticky 块而不是全屏浮层。 */
@media (min-width: 769px) {
  .content-body:not(.has-agent) :deep(.agent-drawer) {
    position: sticky;
    top: 0;
    align-self: flex-start;
    height: calc(100dvh - var(--app-header-height, 56px));
  }
}
/* 右侧常驻 Agent 面板：内容区高度锁定，滚动交给 .content-main */
.content-body.has-agent {
  height: 100%;
  min-height: 0;
  overflow: hidden;
}
.content-body.has-agent .content-main {
  height: 100%;
  min-height: 0;
  overflow-y: auto;
}

.app-content.is-fixed {
  overflow: hidden;
}
.app-content.is-fixed .content-body {
  height: 100%;
  overflow: hidden;
}
.app-content.is-fixed .content-main {
  height: 100%;
  overflow: hidden;
}

@media (max-width: 768px) {
  .app-header {
    padding: 0 var(--sp-3);
  }
  .header-bar {
    gap: var(--sp-2);
    height: 52px;
  }
  /* 窄屏：品牌只留图标 */
  .brand-name {
    display: none;
  }
  .brand-mark {
    width: 22px;
    height: 22px;
  }
  .nav-item {
    padding: 0 11px;
    font-size: 15px;
  }
  .context-bar {
    padding: 0 var(--sp-3);
  }
  .context-bar-inner {
    gap: var(--sp-2);
  }
  .content-body {
    flex-direction: column;
  }
}

@media (max-width: 480px) {
  .nav-item {
    padding: 0 8px;
    font-size: 14.5px;
  }
  .comfy-entry {
    height: 30px;
    padding: 0 8px 0 6px;
    gap: 5px;
    font-size: 14px;
  }
  .comfy-dialog {
    padding: var(--sp-4);
  }
  .comfy-dialog-actions {
    flex-wrap: wrap;
  }
}
@media (max-width: 768px) {
  /* 上下文条改为两行：第一行面包屑 + 返回连续集，第二行剧集切换铺满整行 */
  .context-bar-inner {
    grid-template-columns: minmax(0, 1fr) auto;
    row-gap: 6px;
    padding: 6px 0;
  }
  .crumb-trail {
    grid-column: 1;
    grid-row: 1;
  }
  .series-back {
    grid-column: 2;
    grid-row: 1;
  }
  .episode-nav {
    grid-column: 1 / -1;
    grid-row: 2;
    width: 100%;
  }
  .episode-step {
    flex: 1;
    justify-content: center;
  }
  .episode-counter {
    flex: none;
  }
  .content-body.has-agent {
    height: auto;
    overflow: visible;
  }
  .content-body.has-agent .content-main {
    height: auto;
    overflow-y: visible;
  }
  /* 窄屏下助手为全屏浮层，不参与文档流占位 */
  .content-body.is-agent-docked .content-main {
    transition: none;
  }
}

/* ============================================================
   主题：电青 · 监看室（旧版外壳）
   顶栏从「平直调音台条」切回「悬浮胶囊 + 分段控件导航」，
   顶缘亮起品牌渐变发丝线；结构不变，仅样式分支。
   ============================================================ */
.top-hairline {
  display: none;
}
:root[data-theme='cyan'] .top-hairline {
  display: block;
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  height: 1px;
  z-index: 20;
  background: var(--brand-gradient-line);
  opacity: 0.55;
  pointer-events: none;
}
:root[data-theme='cyan'] .app-header {
  padding: 10px var(--sp-6) 0;
  background: linear-gradient(180deg, var(--bg-base) 62%, transparent 100%);
  border-bottom: none;
}
:root[data-theme='cyan'] .header-bar {
  max-width: 1440px;
  height: 52px;
  padding: 0 var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-xl);
  background: var(--bg-panel);
  box-shadow: var(--card-sheen);
}
:root[data-theme='cyan'] .brand-mark {
  width: 22px;
  height: 22px;
}
:root[data-theme='cyan'] .brand-name {
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 700;
  letter-spacing: -0.01em;
}
:root[data-theme='cyan'] .top-nav {
  align-items: center;
  gap: 2px;
  height: auto;
  padding: 4px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  background: var(--bg-sunken);
  overflow-x: auto;
  scrollbar-width: none;
}
:root[data-theme='cyan'] .top-nav::-webkit-scrollbar {
  display: none;
}
:root[data-theme='cyan'] .nav-item {
  height: 36px;
  padding: 0 22px;
  font-family: var(--font-display);
  font-size: 15.5px;
  font-weight: 500;
  letter-spacing: -0.005em;
  color: var(--text-secondary);
  border-radius: var(--radius-pill);
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast),
    box-shadow var(--transition-fast);
}
:root[data-theme='cyan'] .nav-item::after {
  display: none;
}
:root[data-theme='cyan'] .nav-item:hover {
  color: var(--text-primary);
  background: var(--overlay-hover);
}
:root[data-theme='cyan'] .nav-item.is-active {
  color: var(--brand-primary);
  background: var(--brand-soft);
  box-shadow: inset 0 0 0 1px var(--brand-line);
  font-weight: 600;
}
:root[data-theme='cyan'] .nav-item:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
:root[data-theme='cyan'] .comfy-entry {
  gap: 10px;
  height: 40px;
  padding: 0 var(--sp-4) 0 var(--sp-3);
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 700;
  letter-spacing: -0.02em;
  background: var(--bg-elevated);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-pill);
}
:root[data-theme='cyan'] .comfy-entry:hover {
  background: var(--overlay-hover);
  border-color: var(--brand-line);
  box-shadow: 0 0 0 1px var(--brand-line);
}

@media (max-width: 768px) {
  :root[data-theme='cyan'] .app-header {
    padding: 8px var(--sp-3) 0;
  }
  :root[data-theme='cyan'] .header-bar {
    gap: var(--sp-3);
    height: 48px;
    padding: 0 var(--sp-3);
  }
  :root[data-theme='cyan'] .brand-mark {
    width: 20px;
    height: 20px;
  }
  :root[data-theme='cyan'] .top-nav {
    padding: 3px;
  }
  :root[data-theme='cyan'] .nav-item {
    padding: 0 14px;
    height: 32px;
    font-size: 14.5px;
  }
}
@media (max-width: 480px) {
  :root[data-theme='cyan'] .nav-item {
    padding: 0 10px;
  }
  :root[data-theme='cyan'] .comfy-entry {
    height: 36px;
    padding: 0 7px 0 5px;
    gap: 5px;
    font-size: 13px;
    letter-spacing: -0.005em;
  }
}
</style>
