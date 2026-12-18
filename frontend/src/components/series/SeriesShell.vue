<script setup lang="ts">
import { computed, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NSpin } from 'naive-ui'
import { getSeriesFinalVideos, getSeriesLibrary, getWorkspaceSummary } from '@/api/seriesV3'
import type { WorkspaceSummary } from '@/types/seriesV3'

/**
 * 系列统一壳层：所有 /series/:id/* 页面共用。
 *
 * 只做三件事：
 * 1) 保留系列上下文（名称 / 状态 / 集数 / 进度 / 待审徽标），进入子页不丢；
 * 2) 提供系列级导航（剧集 / 公共资产），URL 驱动；
 * 3) 保证每页唯一 H1 由此处提供，业务页只用 H2 及以下。
 *
 * 数据仍来自后端 workspace-summary，不在这里推导任何业务状态。
 */
type ShellTab = 'production' | 'library' | 'episodes' | 'final'

const props = defineProps<{
  seriesId: string
  active: ShellTab
  /** 剧集页自带合并工具栏时关闭壳层统计行，避免同一组数字出现两次 */
  showStats?: boolean
}>()

const router = useRouter()
const queryClient = useQueryClient()

const query = useQuery<WorkspaceSummary>({
  queryKey: ['series-workspace', computed(() => props.seriesId)],
  queryFn: () => getWorkspaceSummary(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
  staleTime: 10_000,
})

const data = computed(() => query.data.value)
const seriesName = computed(() => data.value?.series_name ?? '连续集')
const isArchived = computed(() => data.value?.series_status === 'archived')

/** 分析 / 制作进行中时轻量轮询，保证壳层元信息不是死数据 */
const pollInterval = computed<number | false>(() => {
  const d = data.value
  if (!d) return false
  const running =
    (d.episode_counts.analysis_running ?? 0) + (d.episode_counts.production_running ?? 0)
  return running > 0 ? 5000 : false
})

const tabs = computed(() => {
  return [
    {
      key: 'production' as ShellTab,
      label: '制作流程',
      badge: 0,
      to: { name: 'series-import' },
    },
    {
      key: 'library' as ShellTab,
      label: '公共资产库',
      badge: 0,
      to: { name: 'series-library' },
    },
    {
      key: 'final' as ShellTab,
      label: '最终成片',
      badge: 0,
      to: { name: 'series-final-videos' },
    },
  ]
})

function tabActive(key: ShellTab) {
  if (key === props.active) return true
  if (props.active === 'episodes' && key === 'production') return true
  return false
}

const stats = computed(() => {
  const d = data.value
  if (!d) return []
  const total = d.episodes.length
  const submitted = d.episodes.filter((e) => e.series_script_version_id).length
  const toParse = d.episodes.filter(
    (e) => e.series_script_version_id && e.project_parse_status !== 'confirmed',
  ).length
  const producing = d.episode_counts.production_running ?? 0
  const done = d.episode_counts.production_completed ?? 0
  const assets =
    (d.shared_asset_counts?.characters ?? 0) +
    (d.shared_asset_counts?.scenes ?? 0) +
    (d.shared_asset_counts?.props ?? 0)
  // 指标即入口：点击直接去处理它的页面，不再单独写一段说明
  return [
    { key: 'episodes', label: '集数', value: String(total), to: 'series-episodes' as const },
    {
      key: 'submitted',
      label: '已提交剧本',
      value: `${submitted}/${total}`,
      to: 'series-episodes' as const,
    },
    { key: 'parse', label: '待解析', value: String(toParse), to: 'series-episodes' as const },
    {
      key: 'producing',
      label: '制作中',
      value: done ? `${producing} · 完成 ${done}` : String(producing),
      to: 'series-episodes' as const,
    },
    { key: 'assets', label: '公共资产库', value: String(assets), to: 'series-library' as const },
  ]
})

watch(
  pollInterval,
  (interval, _prev, onCleanup) => {
    // vue-query 的 refetchInterval 需要在 setup 期固定；这里用页面级定时器兜底
    if (!interval) return
    const timer = window.setInterval(() => void query.refetch(), interval)
    onCleanup(() => window.clearInterval(timer))
  },
  { immediate: true },
)

function goTab(tab: (typeof tabs.value)[number]) {
  if (tabActive(tab.key)) return
  void router.push({ ...tab.to, params: { id: props.seriesId } })
}

/** 悬停/聚焦标签时提前取数，点击时直接命中缓存，减少页面切换等待 */
function prefetchTab(tab: (typeof tabs.value)[number]) {
  if (tabActive(tab.key)) return
  if (tab.key === 'library') {
    void queryClient.prefetchQuery({
      queryKey: ['series-library', props.seriesId, 'character', ''],
      queryFn: () => getSeriesLibrary(props.seriesId, { asset_type: 'character' }),
      staleTime: 30_000,
    })
  } else if (tab.key === 'final') {
    void queryClient.prefetchQuery({
      queryKey: ['series-final-videos', props.seriesId],
      queryFn: () => getSeriesFinalVideos(props.seriesId),
      staleTime: 30_000,
    })
  }
}

function goStat(to: 'series-episodes' | 'series-library') {
  if (router.currentRoute.value.name === to) return
  void router.push({ name: to, params: { id: props.seriesId } })
}

function backToWorks() {
  void router.push({ name: 'projects' })
}
</script>

<template>
  <div class="series-shell">
    <n-spin :show="query.isFetching.value && !data">
      <header class="shell-head">
        <button type="button" class="back-link" @click="backToWorks">← 全部作品</button>
        <div class="head-row">
          <div class="head-main">
            <div class="title-row">
              <h1 :title="seriesName">{{ seriesName }}</h1>
              <span class="status-pill" :class="isArchived ? 'is-archived' : 'is-active'">
                {{ isArchived ? '已归档' : '进行中' }}
              </span>
            </div>
            <ul v-if="showStats !== false" class="stat-row" aria-label="连续集概况">
              <li v-for="s in stats" :key="s.key">
                <button type="button" class="stat" @click="goStat(s.to)">
                  <span class="stat-value">{{ s.value }}</span>
                  <span class="stat-label">{{ s.label }}</span>
                </button>
              </li>
            </ul>
          </div>
          <nav class="tab-nav" aria-label="连续集导航">
            <button
              v-for="tab in tabs"
              :key="tab.key"
              type="button"
              class="tab-link"
              :class="{ 'is-active': tabActive(tab.key) }"
              :aria-current="tabActive(tab.key) ? 'page' : undefined"
              @click="goTab(tab)"
              @mouseenter="prefetchTab(tab)"
              @focus="prefetchTab(tab)"
            >
              {{ tab.label }}
              <span v-if="tab.badge" class="tab-badge">{{ tab.badge }}</span>
            </button>
          </nav>
        </div>
      </header>

      <div class="shell-body">
        <slot />
      </div>
    </n-spin>
  </div>
</template>

<style scoped>
.series-shell {
  max-width: var(--page-max);
  margin: 0 auto;
  padding: var(--sp-6) var(--sp-8) var(--sp-16);
}
.shell-head {
  position: relative;
  padding-bottom: var(--sp-4);
  border-bottom: 1px solid var(--border-subtle);
}
/* 顶部薄雾：让系列页与项目页有共同「监看室」氛围，不引入新色值 */
.shell-head::before {
  content: '';
  position: absolute;
  inset: -24px 0 auto -24px;
  height: 180px;
  pointer-events: none;
  background: radial-gradient(
    60% 100% at 12% 0%,
    var(--brand-soft) 0%,
    transparent 70%
  );
  opacity: 0.7;
}
.back-link {
  padding: 0;
  margin-bottom: var(--sp-3);
  border: none;
  background: none;
  font-size: 12px;
  color: var(--text-tertiary);
  cursor: pointer;
  transition: color var(--transition-fast);
}
.back-link:hover {
  color: var(--brand-hover);
}
.head-row {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--sp-6);
  flex-wrap: wrap;
}
.head-main {
  flex: 1 1 520px;
  min-width: 0;
}
.title-row {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.title-row h1 {
  margin: 0;
  font-family: var(--font-display);
  font-size: 30px;
  line-height: 1.15;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}
.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border-radius: var(--radius-pill);
  border: 1px solid transparent;
  font-size: 11.5px;
  line-height: 17px;
  white-space: nowrap;
}
.status-pill::before {
  content: '';
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
}
.status-pill.is-active {
  color: var(--brand-hover);
  background: var(--brand-soft);
  border-color: var(--brand-line);
}
.status-pill.is-archived {
  color: var(--text-tertiary);
  background: var(--muted-soft);
  border-color: var(--muted-line);
}
.stat-row {
  display: flex;
  align-items: baseline;
  gap: var(--sp-5);
  flex-wrap: wrap;
  margin: var(--sp-4) 0 0;
  padding: 0;
  list-style: none;
}
.stat {
  display: flex;
  align-items: baseline;
  gap: 6px;
  padding: 0;
  border: none;
  background: none;
  cursor: pointer;
}
.stat-value {
  font-family: var(--font-mono);
  font-size: 18px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
  transition: color var(--transition-fast);
}
.stat-label {
  font-size: 12px;
  color: var(--text-tertiary);
  transition: color var(--transition-fast);
}
.stat:hover .stat-value {
  color: var(--brand-hover);
}
.stat:hover .stat-label {
  color: var(--brand-hover);
}
.stat:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 3px;
  border-radius: var(--radius-sm);
}
.tab-nav {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  flex-wrap: wrap;
}
.tab-link {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 14px;
  border: 1px solid transparent;
  border-radius: var(--radius-pill);
  background: none;
  font-size: 13px;
  color: var(--text-secondary);
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background var(--transition-fast),
    border-color var(--transition-fast);
}
.tab-link:hover {
  color: var(--text-primary);
  background: var(--overlay-hover);
}
.tab-link.is-active {
  color: var(--text-primary);
  background: var(--brand-soft);
  border-color: var(--brand-line);
  box-shadow: inset 0 -2px 0 var(--brand-primary);
}
.tab-link:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
}
.tab-badge {
  padding: 0 6px;
  border-radius: 999px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 16px;
  color: var(--text-on-brand);
  background: var(--state-warning);
}
.shell-body {
  margin-top: var(--sp-5);
  animation: shell-fade-up 0.32s var(--ease-out) both;
}
@keyframes shell-fade-up {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}
@media (prefers-reduced-motion: reduce) {
  .shell-body {
    animation: none;
  }
}
@media (max-width: 1100px) {
  .head-row {
    align-items: flex-start;
  }
  .tab-nav {
    width: 100%;
  }
}
@media (max-width: 768px) {
  .series-shell {
    padding: var(--sp-4) var(--sp-4) var(--sp-12);
  }
  .title-row h1 {
    font-size: 24px;
  }
  .stat-row {
    gap: var(--sp-4);
    row-gap: var(--sp-2);
  }
  .stat-value {
    font-size: 16px;
  }
  .tab-link {
    padding: 6px 11px;
    font-size: 12.5px;
  }
}
</style>
