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
      // 系列入口直接落剧集页（剧集页不再有「下一步」大区块，操作入口在各集行内）。
      // 保留 name 兼容旧的 Agent 导航与历史链接。
      path: '/series/:id',
      name: 'series-detail',
      redirect: (to) => ({ name: 'series-episodes', params: { id: to.params.id } }),
      meta: { title: '连续集详情' },
    },
    {
      path: '/series/:id/import',
      name: 'series-import',
      component: () => import('../views/series/SeriesImportView.vue'),
      props: (route) => ({ seriesId: String(route.params.id ?? '') }),
      meta: { title: '导入与章节' },
    },
    {
      // 01 导入与 02 切章已合并为「导入与章节」页，保留旧路径重定向
      path: '/series/:id/chapters',
      name: 'series-chapters',
      redirect: (to) => ({ name: 'series-import', params: { id: to.params.id } }),
    },
    {
      // 实体表已并入「公共资产出图」页，保留旧路径重定向
      path: '/series/:id/entities',
      name: 'series-entities',
      redirect: (to) => ({ name: 'series-assets', params: { id: to.params.id } }),
    },
    {
      path: '/series/:id/scripts',
      name: 'series-scripts',
      component: () => import('../views/series/SeriesScriptsView.vue'),
      props: (route) => ({ seriesId: String(route.params.id ?? '') }),
      meta: { title: '剧本生成' },
    },
    {
      // 04 分析与 05 制作已合并为「分析与制作」页，保留旧路径重定向
      path: '/series/:id/analysis',
      name: 'series-analysis',
      redirect: (to) => ({ name: 'series-episodes', params: { id: to.params.id } }),
    },
    {
      // 剧集：批量分析 + 单集制作入口
      path: '/series/:id/episodes',
      name: 'series-episodes',
      component: () => import('../views/series/SeriesEpisodesView.vue'),
      props: (route) => ({ seriesId: String(route.params.id ?? '') }),
      meta: { title: '分析与制作' },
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
      // 最终成片：整部剧各集最终视频联播、下载与批量合成导出
      path: '/series/:id/final-videos',
      name: 'series-final-videos',
      component: () => import('../views/series/SeriesFinalVideosView.vue'),
      props: (route) => ({ seriesId: String(route.params.id ?? '') }),
      meta: { title: '最终成片' },
    },
    {
      // 世界观与人物页已下线（资料改为自动合入正式设定）：保留旧路径重定向，避免历史书签白屏
      path: '/series/:id/knowledge',
      redirect: { name: 'series-episodes' },
    },
    {
      // 03 公共资产出图：实体表 + 全部实体出图并存入公共资产库（进入分析与制作前的必须环节）
      path: '/series/:id/assets',
      name: 'series-assets',
      component: () => import('../views/series/SeriesAssetsView.vue'),
      props: (route) => ({ seriesId: String(route.params.id ?? '') }),
      meta: { title: '公共资产出图' },
    },
    {
      // 旧公共素材库只读入口保留
      path: '/series/:id/library',
      name: 'series-library',
      component: () => import('../views/series/SeriesAssetLibraryView.vue'),
      meta: { title: '连续集公共资产' },
    },
    {
      // 旧的资产出图页已合并进「公共资产出图」步骤页，保留旧路径重定向
      path: '/series/:id/entities/assets',
      redirect: (to) => ({ name: 'series-assets', params: { id: to.params.id } }),
    },
    {
      // 资产详情（身份/出场记录）已下线：公共素材改为列表内预览弹窗
      path: '/series/:id/assets/:assetId',
      redirect: (to) => ({ name: 'series-library', params: { id: to.params.id } }),
    },
    {
      // 旧续写页与剧集审核页已下线：新流程用户自己写剧本，不再有 AI 续写与剧情确认
      path: '/series/:id/continue',
      redirect: (to) => ({ name: 'series-episodes', params: { id: to.params.id } }),
    },
    {
      path: '/episodes/:id/review',
      redirect: { name: 'series-list' },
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
      path: '/voices',
      name: 'voice-library',
      component: () => import('../views/VoiceLibraryView.vue'),
      meta: { title: '音色库' },
    },
    {
      path: '/mv',
      name: 'mv',
      component: () => import('../modules/mv/MvVideoView.vue'),
      meta: { title: 'MV 视频' },
    },
    {
      path: '/digital',
      name: 'digital-human',
      component: () => import('../modules/mv/DigitalHumanView.vue'),
      meta: { title: '口播创作' },
    },
    {
      path: '/sing',
      name: 'singing-video',
      component: () => import('../modules/mv/SingingVideoView.vue'),
      meta: { title: '唱歌创作' },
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

// 新版本发布后，已打开旧页面的标签在此前点击懒加载路由会因旧 chunk 404 而无响应；
// 捕获动态导入失败并自动刷新到目标页面，避免看起来像按钮失效。
router.onError((error, to) => {
  const message = String((error as Error)?.message || error || '')
  if (!/dynamically imported module|Importing a module script failed|Loading chunk/i.test(message)) {
    return
  }
  const key = `dl:chunk-reload:${to.fullPath}`
  const last = Number(sessionStorage.getItem(key) || 0)
  if (Date.now() - last < 30000) return
  sessionStorage.setItem(key, String(Date.now()))
  window.location.assign(to.fullPath)
})

export default router
