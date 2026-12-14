import { createRouter, createWebHistory } from 'vue-router'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/director',
      name: 'director',
      component: () => import('../views/DirectorConsoleView.vue'),
      meta: { title: '导演台' },
    },
    {
      path: '/',
      name: 'projects',
      component: () => import('../views/ProjectListView.vue'),
      meta: { title: '项目' },
    },
    {
      path: '/project/:id/script',
      name: 'script',
      component: () => import('../views/project/ScriptView.vue'),
      meta: { title: '剧本' },
    },
    {
      path: '/project/:id/parse',
      name: 'parse',
      component: () => import('../views/project/ParseView.vue'),
      meta: { title: '解析' },
    },
    {
      path: '/project/:id/storyboard-images',
      name: 'storyboard-images',
      component: () => import('../views/project/StoryboardImagesView.vue'),
      meta: { title: '分镜图' },
    },
    {
      path: '/project/:id/storyboard',
      name: 'storyboard',
      component: () => import('../views/project/StoryboardView.vue'),
      meta: { title: '分镜看板' },
    },
    {
      path: '/project/:id/assets',
      name: 'assets',
      component: () => import('../views/project/AssetsView.vue'),
      meta: { title: '资产库' },
    },
    {
      path: '/project/:id/assets/impact',
      name: 'asset-impact',
      component: () => import('../views/project/AssetImpactView.vue'),
      meta: { title: '资产变更影响' },
    },
    {
      path: '/project/:id/compose',
      name: 'compose',
      component: () => import('../views/project/ComposeView.vue'),
      meta: { title: '合成与导出' },
    },
    {
      // 连续集列表已合并进作品首页（单集项目 / 连续集项目 两个区块）。
      // 保留 name 兼容旧的 Agent 导航与历史链接，直接落到作品首页。
      path: '/series',
      name: 'series-list',
      redirect: { name: 'projects' },
    },
    {
      path: '/series/create',
      name: 'series-create',
      component: () => import('../views/series/SeriesCreateView.vue'),
      meta: { title: '新建连续集' },
    },
    {
      path: '/series/:id',
      name: 'series-detail',
      component: () => import('../views/series/SeriesDetailView.vue'),
      meta: { title: '连续集详情' },
    },
    {
      // 剧集：系列内所有集的状态矩阵与入口
      path: '/series/:id/episodes',
      name: 'series-episodes',
      component: () => import('../views/series/SeriesEpisodesView.vue'),
      props: (route) => ({ seriesId: String(route.params.id ?? '') }),
      meta: { title: '剧集' },
    },
    {
      // 提交下一集用户剧本：必填只有正文（计划 §3.6）
      path: '/series/:id/episodes/new',
      name: 'series-episode-submit',
      component: () => import('../views/series/EpisodeScriptSubmitView.vue'),
      meta: { title: '提交剧本' },
    },
    {
      // 单集工作区：剧本 / 分析结果 / 剧情连续性 / 视频制作
      path: '/series/:id/episodes/:episodeId',
      name: 'series-episode',
      component: () => import('../views/series/EpisodeWorkspaceView.vue'),
      meta: { title: '单集工作区' },
    },
    {
      // 系列资料：已确认的世界观与主要人物档案
      path: '/series/:id/knowledge',
      name: 'series-knowledge',
      component: () => import('../views/series/SeriesKnowledgeView.vue'),
      meta: { title: '世界观与人物' },
    },
    {
      // 系列公共资产库：角色 / 场景 / 道具身份与跨集复用
      path: '/series/:id/assets',
      name: 'series-assets',
      component: () => import('../views/series/SeriesAssetLibraryView.vue'),
      meta: { title: '系列公共资产' },
    },
    {
      // 资产详情：稳定身份 + 视觉变体 + 出场记录
      path: '/series/:id/assets/:assetId',
      name: 'series-asset-detail',
      component: () => import('../views/series/SeriesAssetDetailView.vue'),
      meta: { title: '资产详情' },
    },
    {
      // 旧续写页保留兼容旧书签，不再用于新集剧本创建
      path: '/series/:id/continue',
      name: 'series-continue',
      component: () => import('../views/series/SeriesContinueView.vue'),
      meta: { title: '续写剧集（旧版）' },
    },
    {
      path: '/episodes/:id/review',
      name: 'episode-review',
      component: () => import('../views/series/EpisodeReviewView.vue'),
      meta: { title: '剧集审核' },
    },
    {
      // 任务中心已下线（2026-11-19）：任务进度改在产出页面内联展示。
      // 保留旧路径重定向，避免历史书签/外部链接直接白屏。
      path: '/jobs',
      redirect: { name: 'projects' },
    },
    {
      path: '/metrics',
      name: 'metrics',
      component: () => import('../views/project/MetricsDashboardView.vue'),
      meta: { title: '运行统计' },
    },
    {
      path: '/music',
      name: 'music',
      component: () => import('../modules/music/MusicToolView.vue'),
      meta: { title: '音乐创作' },
    },
    {
      path: '/mv',
      name: 'mv',
      component: () => import('../modules/mv/MvToolView.vue'),
      meta: { title: 'MV 视频' },
    },
    {
      path: '/settings',
      name: 'settings',
      component: () => import('../views/SettingsView.vue'),
      meta: { title: '设置' },
    },
  ],
})

router.afterEach((to) => {
  document.title = to.meta.title
    ? `${String(to.meta.title)} · Director Lab`
    : 'Director Lab 漫剧生产工作台'
})

export default router
