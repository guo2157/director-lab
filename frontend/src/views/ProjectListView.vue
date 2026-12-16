<script setup lang="ts">
/**
 * 作品列表（首页）：头部统计与新建入口、配置引导、筛选排序、卡片网格。
 * 卡片 / 筛选条 / 新建弹窗已拆为子组件，本文件只保留页面编排与列表级操作。
 */
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NIcon, useMessage } from 'naive-ui'
import { FilmOutline, MusicalNotesOutline, VideocamOutline } from '@vicons/ionicons5'
import {
  archiveProject,
  deleteProject,
  getPurgePreview,
  listProjects,
  purgeProject,
} from '@/api/projects'
import type { PurgePreview } from '@/api/projects'
import { archiveSeries, listSeries, unarchiveSeries } from '@/api/series'
import { getSettings, listComfyuiInstances } from '@/api/settings'
import type { Project } from '@/types/project'
import type { SeriesListItem } from '@/types/series'
import EmptyState from '@/components/ui/EmptyState.vue'
import ErrorRetry from '@/components/ui/ErrorRetry.vue'
import SkeletonList from '@/components/ui/SkeletonList.vue'
import ProjectCard from '@/components/projects/ProjectCard.vue'
import SeriesCard from '@/components/projects/SeriesCard.vue'
import { useProjectCovers } from '@/components/projects/useProjectCovers'
import ProjectFilterBar from '@/components/projects/ProjectFilterBar.vue'
import type { StatusFilter } from '@/components/projects/ProjectFilterBar.vue'
import CreateProjectModal from '@/components/projects/CreateProjectModal.vue'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const router = useRouter()
const confirmDialog = useConfirmDialog()
const message = useMessage()
const queryClient = useQueryClient()

/* ---------- 配置状态（未配置时顶部引导横幅） ---------- */
const settingsQuery = useQuery({ queryKey: ['settings'], queryFn: () => getSettings() })
const instancesQuery = useQuery({ queryKey: ['comfyui-instances'], queryFn: () => listComfyuiInstances() })
const llmReady = computed(() => {
  const s: any = settingsQuery.data.value
  return Boolean(s && s.llm_base_url && s.llm_model && s.llm_api_key_set)
})
const comfyReady = computed(() => {
  const list = instancesQuery.data.value
  return Array.isArray(list) && list.some((i: any) => i.enabled)
})
const missingConfigs = computed(() => {
  const items: string[] = []
  if (!llmReady.value) items.push('语言模型')
  if (!comfyReady.value) items.push('ComfyUI')
  return items
})

/* ---------- 列表查询 ---------- */
const { data, isPending, isError, error, refetch } = useQuery({
  queryKey: ['projects', 'works-home'],
  // 作品首页只展示「独立单集项目」；属于连续集的单集只在对应连续集页面展示
  queryFn: () => listProjects({ page: 1, page_size: 100, exclude_series: true }),
})
const projects = computed(() => data.value?.items ?? [])
/**
 * 连续集（系列）列表：作品首页与单集项目并列展示，点开进入独立的连续集页面。
 * 封面与派生统计由后端一次性返回（cover_url / episode_count 等），前端不再逐条查资产。
 */
const seriesQuery = useQuery({
  queryKey: ['series-home'],
  queryFn: () => listSeries({ page: 1, page_size: 100 }),
})
const seriesItems = computed(() => seriesQuery.data.value?.items ?? [])
/**
 * 项目封面：从各项目已有资产里挑一张图（keyframe > scene > character）。
 * 未解析/未出图的项目拿不到封面，卡片自动回退到占位封面，不伪造图片。
 */
const projectCovers = useProjectCovers(computed(() => projects.value.map((p) => p.id)))
function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : '操作失败，请稍后重试'
}

/* ---------- 筛选 ----------
 * 排序轴已移除（2026-11-19）：只有「最近更新 / 名称」两个选项、默认就是最近更新，
 * 用户几乎不会切；而它占着工具栏右侧一整个分段控件的宽度。固定按 updated_at 倒序，
 * 与「最近更新」是同一结果，功能无损失。 */
const statusFilter = ref<StatusFilter>('all')
const counts = computed<Record<StatusFilter, number>>(() => ({
  all: projects.value.length + seriesItems.value.length,
  draft: projects.value.filter((p) => p.status === 'draft').length,
  active:
    projects.value.filter((p) => p.status === 'active').length +
    seriesItems.value.filter((s) => s.status === 'active').length,
  archived:
    projects.value.filter((p) => p.status === 'archived').length +
    seriesItems.value.filter((s) => s.status === 'archived').length,
}))
const filteredProjects = computed(() => {
  let list = projects.value
  if (statusFilter.value !== 'all') {
    list = list.filter((p) => p.status === statusFilter.value)
  }
  // 固定按更新时间倒序（原「最近更新」选项，现为唯一顺序）
  return [...list].sort((a, b) => new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime())
})
/** 连续集没有「草稿」状态：草稿筛选下整块隐藏，而不是显示一个永远为空的区块 */
const seriesSectionVisible = computed(() => statusFilter.value !== 'draft')
const filteredSeries = computed(() => {
  if (!seriesSectionVisible.value) return []
  let list = seriesItems.value
  if (statusFilter.value !== 'all') {
    list = list.filter((s) => s.status === statusFilter.value)
  }
  return [...list].sort((a, b) => new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime())
})
const hasAnyWork = computed(() => projects.value.length > 0 || seriesItems.value.length > 0)
/* 页头元信息与 isFiltering 已移除（2026-11-19）：
   - 「共 N 个作品」与筛选 chip 上的「全部 N」是同一个数，说两遍不提供新信息，
     规模感由 chips 的计数徽标承担；
   - 原来的 isFiltering 只服务于那句被删掉的副标题，空态判断走
     `filteredProjects.length === 0`，不需要额外布尔。 */
/* ---------- 列表级操作 ---------- */
function invalidateProjects() {
  void queryClient.invalidateQueries({ queryKey: ['projects'] })
}
const { mutate: mutateArchive } = useMutation({
  mutationFn: archiveProject,
  onSuccess: () => {
    message.success('作品已归档')
    invalidateProjects()
  },
  onError: (e) => message.error(errMsg(e)),
})
const { mutate: mutateDelete } = useMutation({
  mutationFn: (vars: { id: string; force?: boolean }) =>
    deleteProject(vars.id, { force: vars.force }),
  onSuccess: () => {
    message.success('作品已删除')
    invalidateProjects()
  },
  onError: (e) => message.error(errMsg(e)),
})
const { mutate: mutatePurge } = useMutation({
  mutationFn: (vars: { id: string; force?: boolean }) =>
    purgeProject(vars.id, { force: vars.force }),
  onSuccess: (res) => {
    const rows = Object.values(res?.deleted ?? {}).reduce((a, b) => a + b, 0)
    const files = res?.media?.removed ?? 0
    // 连带取消的任务数必须有回执：用户点删除时未必记得还有任务在跑
    const cancelled = res?.cancelled?.jobs ?? 0
    const head = cancelled
      ? `作品已彻底删除：取消 ${cancelled} 个在途任务、清理 ${rows} 条记录、${files} 个媒体文件`
      : `作品已彻底删除：清理 ${rows} 条记录、${files} 个媒体文件`
    message.success(head)
    invalidateProjects()
  },
  onError: (e) => message.error(errMsg(e)),
})

function goProject(id: string) {
  void router.push(`/project/${id}/script`)
}
function goSeries(id: string) {
  void router.push({ name: 'series-import', params: { id } })
}

/* ---------- 连续集卡片操作（归档 / 恢复） ---------- */
function invalidateSeries() {
  void queryClient.invalidateQueries({ queryKey: ['series-home'] })
}
const { mutate: mutateArchiveSeries } = useMutation({
  mutationFn: (id: string) => archiveSeries(id),
  onSuccess: () => {
    message.success('连续集已归档，历史资产与生产记录均保留')
    invalidateSeries()
  },
  onError: (e) => message.error(errMsg(e)),
})
const { mutate: mutateUnarchiveSeries } = useMutation({
  mutationFn: (id: string) => unarchiveSeries(id),
  onSuccess: () => {
    message.success('连续集已恢复')
    invalidateSeries()
  },
  onError: (e) => message.error(errMsg(e)),
})
function onSeriesCardAction(key: string, s: SeriesListItem) {
  if (key === 'archive') {
    confirmDialog({
      title: '归档连续集',
      message: `确认归档《${s.name}》？归档后不影响历史资产与已完成视频，但不能新建剧集。`,
      impact: [`连续集《${s.name}》`],
      confirmText: '归档',
      onConfirm: () => mutateArchiveSeries(s.id),
    })
  } else if (key === 'unarchive') {
    mutateUnarchiveSeries(s.id)
  }
}

function onCardAction(key: string, p: Project) {
  if (key === 'archive') {
    mutateArchive(p.id)
  } else if (key === 'delete') {
    void confirmDelete(p)
  } else if (key === 'purge') {
    void confirmPurge(p)
  }
}

/** 读取影响面预览：失败返回 null（不阻断删除，后端会在 force=true 时兜住取消逻辑） */
async function loadPreview(p: Project): Promise<PurgePreview | null> {
  try {
    return await getPurgePreview(p.id)
  } catch {
    return null
  }
}

async function confirmDelete(p: Project) {
  const preview = await loadPreview(p)
  const blocking = preview?.blocking_jobs ?? 0
  // 任务页入口已下线，「请先去任务页取消」是无法执行的指引：
  // 这里改为如实告知 + 用户确认后由服务端自动取消在途任务再删除。
  confirmDialog({
    title: '删除作品',
    message: blocking
      ? `作品「${p.name}」还有 ${blocking} 个进行中的任务。继续删除会先把这些任务自动取消，再删除作品（不可恢复）。`
      : `确定要删除作品「${p.name}」吗？删除后不可恢复。`,
    impact: [
      `作品「${p.name}」`,
      ...(blocking ? [`进行中的任务 ${blocking} 个（将被自动取消）`] : []),
    ],
    confirmText: '删除',
    onConfirm: () => {
      mutateDelete({ id: p.id, force: true })
    },
  })
}

async function confirmPurge(p: Project) {
  const preview = await loadPreview(p)
  if (!preview) {
    message.error('读取删除影响面失败，请稍后重试')
    return
  }
  const c = preview.counts
  const impact = [
    `场景 ${c.scenes} 个、镜头 ${c.shots} 个`,
    `资产 ${c.assets} 个（含分镜图、角色图、视频等媒体文件）`,
    `任务记录 ${c.jobs} 条`,
    `角色 ${c.characters} 个、道具 ${c.props} 个`,
    `剧本版本 ${c.script_versions} 个`,
    ...(preview.blocking_jobs
      ? [`进行中的任务 ${preview.blocking_jobs} 个（将被自动取消）`]
      : []),
  ]
  if (!preview.deletable) {
    confirmDialog({
      title: '作品还有任务在执行',
      message: `作品「${p.name}」还有 ${preview.blocking_jobs} 个进行中的任务（排队 / 运行 / 提交待确认 / 链式等待）。继续将先自动取消这些任务，再彻底删除作品及其全部内容，不可恢复。`,
      impact,
      confirmText: '取消任务并彻底删除',
      onConfirm: () => {
        mutatePurge({ id: p.id, force: true })
      },
    })
    return
  }
  confirmDialog({
    title: '彻底删除作品（不可恢复）',
    message: `即将永久删除作品「${p.name}」及其全部内容，数据库记录与磁盘上的媒体文件都会被清除，此操作无法撤销。`,
    impact,
    confirmText: '确认彻底删除',
    onConfirm: () => {
      mutatePurge({ id: p.id, force: true })
    },
  })
}

/* ---------- 新建弹窗 ---------- */
const createModalRef = ref<InstanceType<typeof CreateProjectModal> | null>(null)
function openCreateModal() {
  createModalRef.value?.open()
}
function onSeriesCreated(s: SeriesListItem) {
  void router.push({ name: 'series-import', params: { id: s.id } })
}
function clearFilters() {
  statusFilter.value = 'all'
}
</script>

<template>
  <section class="page project-list-page">
    <!-- 页标题不再重复顶栏已高亮的「作品」：顶栏胶囊就是本页的身份。
         H1 语义保留给读屏与文档大纲，视觉上不占位。 -->
    <h1 class="visually-hidden">作品</h1>

    <div v-if="missingConfigs.length" class="config-banner">
      <span class="banner-text">
        尚未完成 {{ missingConfigs.join('、') }} 配置，创建作品前请先完成配置
      </span>
      <n-button size="small" class="btn-brand" @click="router.push('/settings')">前往设置</n-button>
    </div>

    <!-- 错误 -->
    <ErrorRetry
      v-if="isError"
      title="作品列表加载失败"
      :message="errMsg(error)"
      @retry="refetch()"
    />

    <!-- 首次加载：卡片骨架，保持栅格形状避免布局跳动 -->
    <SkeletonList v-else-if="isPending" class="grid-skeleton" :rows="8" :columns="4" height="240px" />

    <template v-else>
      <!-- 空：还没有任何作品（单集与连续集都没有） -->
      <EmptyState
        v-if="!hasAnyWork"
        title="还没有作品"
        description="新建一个作品，从剧本、分镜到成片走一遍完整流程。"
        action-text="短剧创作"
        @action="openCreateModal()"
      >
        <button
          type="button"
          class="empty-music-btn empty-music-btn--music"
          @click="router.push('/music')"
        >
          <n-icon :component="MusicalNotesOutline" :size="15" />
          <span>或去音乐创作</span>
        </button>
        <button
          type="button"
          class="empty-music-btn empty-music-btn--mv"
          @click="router.push('/mv')"
        >
          <n-icon :component="VideocamOutline" :size="15" />
          <span>或去 MV 视频</span>
        </button>
      </EmptyState>

      <template v-else>
        <!-- 单行工具栏（2026-11-19）：状态筛选 + 工具入口 + 新建并排。
             左端筛选是「看哪些」，右端短剧创作/音乐创作是「造」，两组语义不同，
             中间靠 flex 弹性留白分隔，不需要额外分隔线。
             顺序固定：筛选（主轴，品牌色）→ 弹性留白 → 主 CTA → 音乐创作。 -->
        <div class="list-toolbar">
          <ProjectFilterBar v-model:status-filter="statusFilter" :counts="counts" />

          <button type="button" class="tool-entry tool-entry--music" @click="router.push('/music')">
            <n-icon :component="MusicalNotesOutline" :size="16" />
            <span class="tool-entry-text">音乐创作</span>
          </button>

          <button type="button" class="tool-entry tool-entry--mv" @click="router.push('/mv')">
            <n-icon :component="VideocamOutline" :size="16" />
            <span class="tool-entry-text">MV 视频</span>
          </button>

          <n-button class="btn-brand new-btn" @click="openCreateModal()">
            <n-icon :component="FilmOutline" :size="16" class="new-plus" />
            <span class="new-text">短剧创作</span>
          </n-button>
        </div>

        <!-- 连续集加载失败时就地提示，不阻断单集项目区块 -->
        <div v-if="seriesQuery.isError.value" class="section-error">
          <span>连续集加载失败：{{ errMsg(seriesQuery.error.value) }}</span>
          <n-button size="small" secondary @click="seriesQuery.refetch()">重试</n-button>
        </div>

        <!-- 一、单集项目：区块仅在存在卡片时渲染（没有单集项目就整块不出现） -->
        <section v-if="filteredProjects.length" class="work-section">
          <header class="section-head">
            <h2 class="section-title">单集项目</h2>
            <span class="section-count">{{ filteredProjects.length }}</span>
          </header>

          <div class="project-grid">
            <ProjectCard
              v-for="(p, idx) in filteredProjects"
              :key="p.id"
              :project="p"
              :index="idx"
              :cover-url="projectCovers[p.id] ?? ''"
              @open="goProject"
              @action="onCardAction"
            />
          </div>
        </section>

        <!-- 二、连续集项目：16:9 片盒卡，点开进入独立的连续集页面；无卡片时整块不出现 -->
        <section v-if="filteredSeries.length" class="work-section">
          <header class="section-head">
            <h2 class="section-title">连续集项目</h2>
            <span class="section-count">{{ filteredSeries.length }}</span>
          </header>

          <div class="series-grid">
            <SeriesCard
              v-for="(s, idx) in filteredSeries"
              :key="s.id"
              :series="s"
              :index="idx"
              :cover-url="s.cover_url ?? ''"
              @open="goSeries"
              @action="onSeriesCardAction"
            />
          </div>
        </section>

        <!-- 两类都有数据、但当前筛选结果为空 -->
        <EmptyState
          v-if="hasAnyWork && !filteredProjects.length && !filteredSeries.length"
          compact
          title="没有匹配的作品"
          description="换个筛选条件，或点击清除筛选。"
          action-text="清除筛选"
          @action="clearFilters"
        />
      </template>
    </template>

    <CreateProjectModal
      ref="createModalRef"
      @created="invalidateProjects"
      @created-series="onSeriesCreated"
    />
  </section>
</template>

<style scoped>
.project-list-page {
  min-height: calc(100vh - var(--app-header-height, 64px));
  padding: var(--sp-6) var(--sp-6) var(--sp-16);
  background: var(--bg-base);
  color: var(--text-primary);
}

/* ---------- 单行工具栏 ----------
   三行压成一行：状态筛选 + 搜索 + 新建并排。
   左侧筛选是「看哪些」（主轴，品牌色），右侧搜索/新建是「找」和「造」，
   中间用 flex: 1 的留白隔开，不画分隔线——分隔线会多出一条视觉噪音。

   高度：所有控件锁 36px，与顶栏导航项同高，页面顶部形成一条统一的
   控件带（原来搜索框 34px + chips 30px 高低不齐）。 */
.list-toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin: 0 0 var(--sp-5);
}
.list-toolbar > :first-child {
  min-width: 0;
}
/* 弹性留白：把搜索/新建推到右端，不占任何可见面积 */
.list-toolbar::after {
  content: '';
  flex: 1 1 0;
  order: 1;
  min-width: var(--sp-2);
}
/* ---------- 创作入口（音乐 / MV） ----------
   三个入口共用几何：36px 高、var(--radius) 圆角、13.5px 字号、
   6px 图标间距、16px 图标，保证工具栏控件带高度一致。
   短剧创作继续用 .btn-brand（品牌渐变填充）承担主 CTA；
   音乐 / MV 用各自主题色的暗底 + 轻描边，层级低于主 CTA。 */
.tool-entry {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 36px;
  padding: 0 14px;
  flex: 0 0 auto;
  font-family: var(--font-display);
  font-size: 13.5px;
  font-weight: 600;
  color: var(--entry-primary);
  background: var(--entry-surface);
  border: 1px solid var(--entry-line);
  border-radius: var(--radius);
  box-shadow: var(--card-sheen);
  position: relative;
  overflow: hidden;
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast),
    border-color var(--transition-fast),
    box-shadow var(--transition-fast),
    transform var(--transition-fast);
}
/* 主题色只通过局部变量注入，按钮结构与状态规则完全复用 */
.tool-entry--music {
  order: 3;
  --entry-primary: var(--entry-music-primary);
  --entry-surface: var(--entry-music-surface);
  --entry-surface-hover: var(--entry-music-surface-hover);
  --entry-line: var(--entry-music-line);
  --entry-glow: var(--entry-music-glow);
  --entry-gradient: var(--entry-music-gradient);
  --entry-on: var(--entry-music-on);
}
.tool-entry--mv {
  order: 4;
  --entry-primary: var(--entry-mv-primary);
  --entry-surface: var(--entry-mv-surface);
  --entry-surface-hover: var(--entry-mv-surface-hover);
  --entry-line: var(--entry-mv-line);
  --entry-glow: var(--entry-mv-glow);
  --entry-gradient: var(--entry-mv-gradient);
  --entry-on: var(--entry-mv-on);
}
/* Hover / 键盘聚焦：背景提亮、描边升到主题主色，加一层克制的轻微光晕 */
.tool-entry:hover:not(:disabled),
.tool-entry:focus-visible:not(:disabled) {
  background: var(--entry-surface-hover);
  border-color: var(--entry-primary);
  box-shadow: var(--card-sheen), 0 0 16px var(--entry-glow);
  transform: translateY(-1px);
}
/* hover 掠过的一次性高光，强化可点击反馈（非持续霓虹） */
.tool-entry::after {
  content: '';
  position: absolute;
  inset: 0;
  background: linear-gradient(110deg, transparent 30%, rgba(255, 255, 255, 0.18) 50%, transparent 70%);
  transform: translateX(-130%);
  pointer-events: none;
}
.tool-entry:hover:not(:disabled)::after {
  animation: tool-entry-shimmer 0.65s ease;
}
.tool-entry :deep(.n-icon) {
  position: relative;
  z-index: 1;
  flex: none;
  transition: transform var(--transition-base);
}
.tool-entry:hover:not(:disabled) :deep(.n-icon) {
  transform: scale(1.1);
}
.tool-entry-text {
  position: relative;
  z-index: 1;
  white-space: nowrap;
}
@keyframes tool-entry-shimmer {
  to { transform: translateX(130%); }
}
/* Active（按下）：主题色渐变填充，文字转为深色保证对比度 */
.tool-entry:active:not(:disabled) {
  background: var(--entry-gradient);
  border-color: transparent;
  color: var(--entry-on);
  box-shadow: none;
  transform: translateY(0);
}
.tool-entry:disabled {
  opacity: 0.45;
  cursor: not-allowed;
  box-shadow: none;
  transform: none;
}
.tool-entry:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}
.new-btn {
  order: 2;
  height: 36px;
  padding: 0 16px;
  flex: 0 0 auto;
  /* 与音乐 / MV 入口统一字号，三个按钮文字基线一致 */
  font-size: 13.5px;
}
/* gap 必须加在 .n-button__content 上，不能加在 .new-btn：
   Naive 把按钮内容包在 .n-button__content 里，外层 flex 的 gap 作用不到
   图标与文字之间（实测 gap 声明为 6px 但实际间距 0，加号紧贴文字）。 */
.new-btn :deep(.n-button__content) {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.new-plus {
  flex: none;
}
.new-text {
  white-space: nowrap;
}
/* 空列表时的音乐 / MV 入口：与工具栏入口共用主题令牌，
   保持「紫 = 音乐、蓝紫 = 影像」的识别，但用更小的胶囊形态，
   不抢空态主 CTA（短剧创作）。 */
.empty-music-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: var(--sp-1);
  padding: 6px 12px;
  font-family: var(--font-display);
  font-size: 13px;
  font-weight: 500;
  color: var(--entry-primary);
  background: var(--entry-surface);
  border: 1px solid var(--entry-line);
  border-radius: var(--radius-pill);
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background var(--transition-fast),
    border-color var(--transition-fast),
    box-shadow var(--transition-fast),
    transform var(--transition-fast);
}
.empty-music-btn--music {
  --entry-primary: var(--entry-music-primary);
  --entry-surface: var(--entry-music-surface);
  --entry-surface-hover: var(--entry-music-surface-hover);
  --entry-line: var(--entry-music-line);
  --entry-glow: var(--entry-music-glow);
}
.empty-music-btn--mv {
  --entry-primary: var(--entry-mv-primary);
  --entry-surface: var(--entry-mv-surface);
  --entry-surface-hover: var(--entry-mv-surface-hover);
  --entry-line: var(--entry-mv-line);
  --entry-glow: var(--entry-mv-glow);
}
.empty-music-btn:hover {
  background: var(--entry-surface-hover);
  border-color: var(--entry-primary);
  box-shadow: 0 0 12px var(--entry-glow);
  transform: translateY(-1px);
}
.empty-music-btn:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

/* ---------- 区块（单集项目 / 连续集项目） ---------- */
/* 两个区块共用同一套标题规格：16px 区块标题 + 等宽计数胶囊，
   连续集区块右侧多一个轻量「新建连续集」文字入口，不与主 CTA 抢权重。 */
.work-section + .work-section {
  margin-top: var(--sp-6);
}
.section-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin-bottom: var(--sp-3);
}
.section-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 600;
  line-height: 1.5;
  letter-spacing: -0.008em;
  color: var(--text-primary);
}
.section-count {
  padding: 0 7px;
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 18px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
}
.section-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--danger-line);
  border-radius: var(--radius-lg);
  background: var(--danger-soft);
  font-size: 13px;
  color: var(--danger-text);
}

/* 连续集栅格：列宽下限略大于作品卡（卡身更矮，靠宽度保证标题可读） */
.series-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(270px, 100%), 1fr));
  gap: var(--sp-4);
  align-items: stretch;
}

/* ---------- 配置横幅 ---------- */
.config-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  margin-bottom: var(--sp-5);
  border: 1px solid var(--warning-line);
  background: var(--warning-soft);
  border-radius: var(--radius-md);
}
.banner-text {
  font-size: 13px;
  color: var(--text-primary);
}

/* ---------- 栅格 ---------- */
/* 骨架与正式栅格同宽同列，避免加载完成时跳变 */
.grid-skeleton {
  grid-template-columns: repeat(auto-fill, minmax(min(250px, 100%), 1fr)) !important;
}
/* 列宽下限 250px：封面改为 3:4 后必须重新算列数。
   实测内容区宽 1392（1440 视口 − 左栏已由 .content-body 消化），
   250px 下限 → 5 列，卡宽 266、封面 355、卡高约 485，
   1440×900 下一屏可见 1.5 行（改前 4 列卡宽 336、封面 251 横版、卡高 381，
   一屏可见 1.8 行但封面是被横裁的竖图）。
   项目数不是 5 的倍数时最后一行会有空位 —— 这是数据量，不是布局缺陷；
   为了让 4 个项目刚好铺满而把卡宽拉到 336，封面会涨到 448，
   单卡 578 反而一屏只看得到一行。 */
.project-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(250px, 100%), 1fr));
  gap: var(--sp-4);
  align-items: stretch;
}

@media (max-width: 768px) {
  .project-list-page {
    padding: var(--sp-4) var(--sp-4) var(--sp-12);
  }
  /* 窄屏工具栏：筛选 chips 独占第一行（4 个 chip + 计数约 300px，
     和搜索框挤一行会把搜索压到不可用），搜索 + 新建第二行。
     chips 自身在窄屏改为单行横向滚动（见 ProjectFilterBar 内的媒体查询）。 */
  .list-toolbar {
    gap: var(--sp-2);
  }
  .list-toolbar::after {
    display: none;
  }
  .list-toolbar > :first-child {
    order: 0;
    flex: 1 1 100%;
    min-width: 0;
  }
  .new-btn {
    order: 2;
  }
  /* 窄屏必须双列，不能单列：封面改 3:4 后，390 视口单列卡宽 358 → 封面 477px，
     加信息区单卡约 610px，一屏只看得到 1 张 —— 列表页失去「横向比较」这个
     唯一的存在理由（实测改前单列时首屏只有 1.2 张卡）。
     双列后卡宽约 165、封面 220、单卡约 330，一屏可见 2.5 张。 */
  .project-grid,
  .grid-skeleton {
    grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
    gap: var(--sp-3);
  }
  /* 连续集卡：窄屏保持单列。16:9 封面在 165px 卡宽下只剩 93px 高，
     剧集数、状态与标题会挤成三行小字，失去「片盒」的可读性。 */
  .series-grid {
    grid-template-columns: 1fr;
    gap: var(--sp-3);
  }
  .work-section + .work-section {
    margin-top: var(--sp-6);
  }
}
</style>
