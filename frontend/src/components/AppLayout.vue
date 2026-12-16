<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import logoUrl from '@/assets/logo.svg'
import { useRoute, useRouter } from 'vue-router'
import { NLayout, NLayoutContent, NModal, useMessage } from 'naive-ui'
import { useAgentStore } from '@/stores/agent'
import { useAgentGoalStore } from '@/stores/agentGoal'
import { useQuery } from '@tanstack/vue-query'
import { getProject } from '@/api/projects'
import { getProjectSeriesContext } from '@/api/seriesV3'
import { listComfyuiInstances } from '@/api/settings'
import { onWorkspaceEvent, startWorkspaceEvents, useWorkspaceEvents } from '@/composables/useWorkspaceEvents'
import { initContextRevision, setContextConflictHandler } from '@/services/workspaceNavigation'
import type { WorkspaceEvent } from '@/api/workspace'
import ProjectProgressRail from '@/components/ProjectProgressRail.vue'
import DirectorAgentPanel from '@/components/DirectorAgentPanel.vue'
import ComfyUIMark from '@/components/ComfyUIMark.vue'

const route = useRoute()
const router = useRouter()
const agent = useAgentStore()
const goalStore = useAgentGoalStore()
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
/** 标记尺寸跟随字号档：宽屏 26px，窄屏（<=480）20px。
 *  用 computed 读视口而不是给 SVG 加媒体查询——SVG 的 width/height 是属性，
 *  CSS 媒体查询改不了，只能由 JS 传值。 */
const markSize = ref(26)
let mq: MediaQueryList | null = null
const syncMarkSize = () => {
  // 与 CSS 的窄屏档严格对齐：>480 → 26，≤480 → 22
  markSize.value = window.matchMedia('(max-width: 480px)').matches ? 20 : 26
}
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
    <!-- 顶部品牌渐变细线：整页唯一常驻的装饰，标记「这是一个产品」 -->
    <div class="top-hairline" aria-hidden="true" />

    <header class="app-header">
      <div class="header-pill">
        <button type="button" class="brand" aria-label="返回作品列表" @click="router.push('/')">
          <img class="brand-mark" :src="logoUrl" alt="" />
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

        <!-- 第三列同时承载「面包屑」与「ComfyUI 快捷入口」。
             面包屑在窄屏隐藏，ComfyUI 入口始终保留（它是全局常驻辅助操作）。
             该列宽度不影响导航居中：左右两列都是 minmax(0,1fr)，严格等宽。 -->
        <div class="header-right">
          <div v-if="isProjectPage" class="crumb-bar">
            <button type="button" class="crumb-back" @click="goProjects()">作品</button>
            <template v-if="projectName">
              <span class="crumb-sep" aria-hidden="true">/</span>
              <span class="crumb-current">{{ projectName }}</span>
            </template>
            <template v-if="projectSeries?.series_id">
              <span class="crumb-sep" aria-hidden="true">/</span>
              <button type="button" class="crumb-back series-back" @click="goSeriesBack">
                返回系列
              </button>
            </template>
          </div>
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

/* 顶部渐变发丝线：贴在视口最上沿，1px */
.top-hairline {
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

/* 悬浮胶囊导航：与页面底色分离，靠边框 + 半透明底建立「浮在内容之上」 */
.app-header {
  position: sticky;
  top: 0;
  z-index: 15;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 10px var(--sp-6) 0;
  background: linear-gradient(180deg, var(--bg-base) 62%, transparent 100%);
}

.header-pill {
  position: relative;
  display: grid;
  /* 必须是 minmax(0, 1fr) 而不是 1fr：1fr 的隐含最小值是 auto（= 内容的
     min-content 宽度），窄屏下品牌名的固有宽度会把左列撑宽、右列被压窄，
     中列导航随之整体右移。实测 768 偏 2px、390 偏 27px。
     用 minmax(0, 1fr) 后两列严格等宽，导航恒在几何中心。 */
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: var(--sp-4);
  width: 100%;
  max-width: 1440px;
  height: 52px;
  /* 左右 padding 必须对称：grid 1fr auto 1fr 下不对称 padding 会把中列整体推偏
     （实测 左16/右8 时导航中心比胶囊中心偏右 4px） */
  padding: 0 var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-xl);
  background: var(--bg-panel);
  box-shadow: var(--card-sheen);
  min-width: 0;
}

.brand {
  display: flex;
  align-items: center;
  gap: 9px;
  min-height: 28px;
  flex-shrink: 0;
  justify-self: start;
  min-width: 0;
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
  width: 22px;
  height: 22px;
  display: block;
}

.brand-name {
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 700;
  letter-spacing: -0.01em;
  color: var(--text-primary);
  white-space: nowrap;
  /* 窄屏下品牌名不得顶破左列（左列已锁 minmax(0,1fr)），超长时省略 */
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 导航容器：只有两个入口时，两个裸胶囊会读成「一个按钮 + 一个标签」，
   未激活项几乎没有视觉重量。改为分段控件（轨道底 + 内嵌项），
   两项获得相同的面积，字号也才敢往上加。
   轨道走 --bg-sunken（比顶栏 --bg-panel 更深）而不是 --bg-elevated：
   分段控件的语义是「凹陷的槽」，比容器更亮的轨道会读成浮起的按钮块。 */
.top-nav {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 2px;
  justify-self: center;
  min-width: 0;
  padding: 4px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  background: var(--bg-sunken);
  overflow-x: auto;
  scrollbar-width: none;
}
.top-nav::-webkit-scrollbar {
  display: none;
}

/* 导航项：激活态 = 品牌 soft 底 + 品牌字 + 内描边（三重编码）。
   字号走 15.5px 档（DESIGN.md 3 节卡片标题档），不再用 13.5px 的界面微调档：
   顶栏是全局唯一常驻导航，13.5px 在 52px 胶囊里读起来像辅助文字。
   未激活字色用 --text-secondary：实测在 --bg-sunken 上 8.99:1（远超 AA 4.5），
   且比 --text-primary（18.59:1）低一档，不会和激活态的青字抢焦点。 */
.nav-item {
  position: relative;
  flex-shrink: 0;
  appearance: none;
  background: none;
  border: 0;
  padding: 0 22px;
  height: 36px;
  font-family: var(--font-display);
  font-size: 15.5px;
  font-weight: 500;
  letter-spacing: -0.005em;
  color: var(--text-secondary);
  border-radius: var(--radius-pill);
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast),
    box-shadow var(--transition-fast);
}

.nav-item:hover {
  color: var(--text-primary);
  background: var(--overlay-hover);
}

.nav-item.is-active {
  color: var(--brand-primary);
  background: var(--brand-soft);
  box-shadow: inset 0 0 0 1px var(--brand-line);
  font-weight: 600;
}

/* 第三列：面包屑 + ComfyUI 入口右对齐并排。
   grid 的右列仍由 .header-pill 的 minmax(0,1fr) 约束，这里只负责内部排布。 */
.header-right {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  justify-self: end;
  gap: var(--sp-3);
  min-width: 0;
}

/* 面包屑：保留原有的左侧分隔线与内缩，作为「导航 | 当前项目」的分界 */
.crumb-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 1;
  min-width: 0;
  max-width: 320px;
  padding-left: var(--sp-4);
  border-left: 1px solid var(--border-subtle);
}

/* ComfyUI 快捷入口（2026-11-24 重做）：从「通用网络图标 + 小字」升级为**真正的品牌入口**。
   版式仍与左侧品牌 lockup 同轴（同一 display 字体、图标 + 文字并排、同一水平基线），
   但作为品牌标记它允许比品牌名更醒目：
   · 字号 17px / 700 —— 比品牌名（15px）大一档，因为「ComfyUI」是要被认出来的外部工具名，
     不是内页标题；顶栏只此一处放大，不破坏层级
   · 文字分色：`Comfy` 走 --text-primary，`UI` 走 --brand-primary —— 复刻品牌渐变的双色语义，
     让这个按钮自己成为「彩色标记」，而不是靠整块品牌填充抢主 CTA
   · 标记 = 26px 品牌渐变圆角方块（ComfyUIMark 组件），是顶栏唯一的彩色填充，面积受控
   · 容器 40px 高（导航项 36px + 4px）：字号放大后 36px 会显拥挤，40px 让文字与标记都透气
   层级仍靠容器表达：--bg-elevated 底 + --border-strong 描边，不抢「作品/设置」的分段控件。 */
.comfy-entry {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
  appearance: none;
  height: 40px;
  padding: 0 var(--sp-4) 0 var(--sp-3);
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1;
  color: var(--text-primary);
  background: var(--bg-elevated);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-pill);
  cursor: pointer;
  white-space: nowrap;
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast),
    border-color var(--transition-fast),
    box-shadow var(--transition-fast);
}

/* 悬停：描边转为品牌色并带一层极淡光晕，与左侧 logo 的青色形成呼应，
   但不改变底色亮度（不越过导航激活态的视觉权重） */
.comfy-entry:hover {
  color: var(--text-primary);
  background: var(--overlay-hover);
  border-color: var(--brand-line);
  box-shadow: 0 0 0 1px var(--brand-line);
}

.comfy-entry:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

/* wordmark 的 `UI` 两字母走品牌色：这是「彩色」的全部来源，不再额外加整块品牌底 */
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

.crumb-back {
  appearance: none;
  background: none;
  border: 0;
  padding: 0;
  font-family: inherit;
  font-size: 12.5px;
  color: var(--text-tertiary);
  cursor: pointer;
  transition: color var(--transition-fast);
  white-space: nowrap;
}

.crumb-back:hover {
  color: var(--brand-primary);
}

.crumb-sep {
  color: var(--border-strong);
  font-size: 12px;
}

.crumb-current {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.app-content {
  background: var(--bg-base);
  height: calc(100vh - var(--app-header-height, 64px));
  height: calc(100dvh - var(--app-header-height, 64px));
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
    height: calc(100dvh - var(--app-header-height, 64px));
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
    padding: 8px var(--sp-3) 0;
  }
  .header-pill {
    gap: var(--sp-3);
    height: 48px;
    /* 窄屏必须左右对称：原 0 var(--sp-2) 0 var(--sp-3) 会让中列再偏 2px */
    padding: 0 var(--sp-3);
  }
  /* 窄屏：品牌只留图标。
     左列被 minmax(0,1fr) 锁成 96px（390 视口），而「图标 + Director Lab」
     需要 124px —— 保留文字必然溢出 28px，只能截成「Director La...」，
     比不显示更糟。图标本身已足够识别，且品牌区在手机上不是导航路径。 */
  .brand-name {
    display: none;
  }
  .brand-mark {
    width: 20px;
    height: 20px;
  }
  /* 窄屏导航：字号只降一档（15.5 → 14.5），不再掉到 13px。
     顶栏在手机上仍是唯一导航，13px 加窄 padding 会读成次要文字。 */
  .nav-item {
    padding: 0 14px;
    height: 32px;
    font-size: 14.5px;
  }
  .top-nav {
    padding: 3px;
  }
  .crumb-bar {
    display: none;
  }
  .content-body {
    flex-direction: column;
  }
}

/* 窄屏 ComfyUI 入口：**保留文字**（用户要求「要有文字 ComfyUI」，能不藏就不藏），
   靠缩字号 + 缩标记 + 从中列借空间来换，而不是把 wordmark 砍掉。断点只走标准档 480。
   空间账（实测）：.header-pill 内宽 = 视口 - 48px；右列 = (内宽 - 导航宽) / 2。
   · 480 视口：内宽 432，导航 112px → 右列 160px，宽松
   · 390 视口：内宽 342，导航 112px → 右列 115px，按钮 99px，余 16px ✓
   · 360 视口：内宽 312，导航 108px → 右列 102px，按钮 100px，余 2px ✓
   一档到底，不新增断点：导航内距 14→10、标记 22→20、按钮内距 10/7→7/5、间距 7→5，
   这些压缩在 480 及以上完全不生效，所以大屏观感一点没变。 */
@media (max-width: 480px) {
  .nav-item {
    padding: 0 10px;
  }
  .comfy-entry {
    height: 36px;
    padding: 0 7px 0 5px;
    gap: 5px;
    font-size: 13px;
    letter-spacing: -0.005em;
  }
  /* 弹窗在小屏收窄内距：440px 外壳靠 max-width 兜住，动作区允许换行 */
  .comfy-dialog {
    padding: var(--sp-4);
  }
  .comfy-dialog-actions {
    flex-wrap: wrap;
  }
}
/* 360 档（iPhone SE）：不新增断点，靠上面 480 块里的「极限压缩」兜住——
   导航内距 12px、按钮 13px 字号下，360 仍差 ~11px，所以按钮内距再收 2px、间距收 1px。
   这不是新断点，是同一档内的自适应下限；390 及以上看不出来（多出的 4px 变成安全余量）。 */
@media (max-width: 768px) {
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
</style>
