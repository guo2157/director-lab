# 15 系列模块 UI 重做（V6）：统一壳层 + 总览/剧集/单集工作台

> 目标：把系列模块从「几个功能页各自为战」重做成一个**有统一导航与视觉语言的制作台**。
> 不改变任何业务规则：状态仍来自后端真实数据（V3/V5 契约不变），只重做信息架构与呈现。

## 1. 现状问题

1. 每个系列子页面各自写 `← 返回连续集` 与自己的 H1，系列上下文（集数/进度/待办）进入子页就丢失。
2. 总览页把「信息条 / 下一步 / 剧集列表 / 待办」堆成四段，剧集以普通表格行呈现，看不出系列节奏。
3. 单集工作区把「阶段状态」塞在「分析结果」Tab 里，切到剧本或资产就看不到本集进度。
4. 提交剧本 / 世界观 / 资产库彼此没有导航关系，只能靠浏览器返回。
5. 创建系列页是普通表单，缺少「起一个片名」的仪式感。

## 2. 目标结构

### 2.1 系列壳层 `SeriesShell.vue`

所有 `/series/:id/*` 页面共用：

- 返回「全部作品」的轻量链接（不属于主流程，弱化）。
- H1 = 系列名（每页仍只有一个 H1，满足既有 E2E 断言）。
- 状态胶囊 + 元信息：集数、已确认剧情、制作中、公共资产、主要人物。
- 系列级 Tab（URL 驱动，不是页内 Tabs）：
  - 总览 `/series/:id`
  - 剧集 `/series/:id/episodes`（新增）
  - 世界观与人物 `/series/:id/knowledge`
  - 公共资产 `/series/:id/assets`
- 待审徽标：世界观（knowledge.pending_proposals）、公共资产（shared_asset_counts.pending_proposals）。
- 数据来源：`GET /series/:id/workspace-summary`（与总览页共用同一 queryKey，不重复请求）。

### 2.2 总览页重做

- 首屏：**下一步面板**（后端 `recommended_action`，唯一主 CTA，必须在首屏内）。
- 指标条：集数 / 已确认剧情 / 待审事项 / 制作中。
- 剧集轨道：每集一张行卡（集号、标题、四条状态芯片：剧本 / 剧情 / 资料 / 制作 + 待审角标），末尾一张虚线卡「提交第 N 集剧本」。
- 右栏（≥1100px）：待办事项、世界观摘要、公共资产摘要；<1100px 下沉为单列。
- 空系列：`EmptyState`「提交第 1 集剧本」单一入口。

### 2.3 剧集页（新增）`SeriesEpisodesView.vue`

- 列表 + 客户端筛选（全部 / 未提交 / 待分析 / 待确认 / 制作中 / 已完成）。
- 每行：集号与标题、剧本/剧情/资料/制作四列状态、资产待审数、操作（打开工作区 / 进入项目 / 提交剧本）。
- 空状态与「提交下一集剧本」入口。

### 2.4 单集工作区重做

- 套壳（Tab = 剧集），顶部改为「集控制台」：
  - 上一集 / 下一集 / 返回剧集列表；
  - 集号 + 标题（H2，H1 由壳层提供）；
  - 四步流程条；
  - 唯一主 CTA（下一步，保留现有 `nextStep` 逻辑）。
- 双栏：左侧 Tab（剧本 / 分析结果 / 资产 / 剧情连续性 / 视频制作），右侧「本集状态」栏：
  - 制作解析 / 剧情 / 世界观资料 / 资产匹配 四个状态行 + 快捷动作；
  - 进入项目工作台入口。
- 把原先埋在「分析结果」里的 readiness 区移到右栏，避免重复展示。
- <1100px 右栏折叠到 Tab 上方（横向状态条）。

### 2.5 世界观与人物 / 公共资产

- 去掉各自 H1 与返回链接，套壳后作为二级内容（区块标题用 H2）。
- 资产详情页：壳层（Tab = 公共资产）+ 面包屑「返回资产库」。

### 2.6 提交剧本页

- 套壳（Tab = 剧集）+ H2「提交第 N 集剧本」。
- 左：全宽正文编辑器 + 字数；右：提交说明（原文只读保存、AI 只分析、集号自动）。
- 保留原有：自动取下一集号、标题建议、提交后自动启动分析、幂等键。

### 2.7 创建系列页

- 居中「起一个片名」：大号输入 + 一句说明 + 单一主按钮；仍只填名称。

## 3. 视觉与交互约束

- 只用 `global.css` 令牌；不写 hex / rgba。
- 断点只用 1100 / 768 / 480。
- 每页一个 H1、一个主 CTA；状态双通道（颜色 + 文案）。
- 入场动画克制（卡片 0.4s 淡入上移，`prefers-reduced-motion` 关闭）。
- 不展示 task_id / content_hash 等工程数据。

## 4. 实施步骤

1. `components/series/SeriesShell.vue` + 路由新增 `/series/:id/episodes`。
2. `SeriesEpisodesView.vue`。
3. `SeriesDetailView.vue` 重写为总览。
4. `SeriesKnowledgeView.vue` / `SeriesAssetLibraryView.vue` / `SeriesAssetDetailView.vue` 接入壳层。
5. `EpisodeWorkspaceView.vue` 接入壳层 + 右栏重组。
6. `EpisodeScriptSubmitView.vue` / `SeriesCreateView.vue` 视觉重做。
7. 验证：`vue-tsc`、`npm run build`、`npm test`、颜色/断点/对比度脚本、浏览器多视口检查（1440 / 1100 / 768 / 390：无溢出、H1=1、主 CTA 首屏）。

## 5. 不做

- 不改后端接口与状态机；不新增业务状态。
- 不改项目工作台（`/project/:id/*`）的任何页面。
- 不改系列列表页的片盒卡（`SeriesCard.vue` 已完成）。

---

## 6. 实施结果（2026-12-14）

### 6.1 落地内容

| 项 | 文件 |
|---|---|
| 系列壳层（H1 / 状态 / 统计 / 系列 Tab / 待审徽标） | `frontend/src/components/series/SeriesShell.vue`（新增） |
| 剧集页（筛选 + 状态矩阵 + 提交入口） | `frontend/src/views/series/SeriesEpisodesView.vue`（新增） |
| 总览页重做（下一步 / 指标 / 剧集轨道 / 侧栏） | `frontend/src/views/series/SeriesDetailView.vue`（重写） |
| 单集工作区（集切换 + 双栏 + 右栏本集状态） | `frontend/src/views/series/EpisodeWorkspaceView.vue` |
| 世界观与人物 / 公共资产 / 资产详情套壳 | `SeriesKnowledgeView.vue`、`SeriesAssetLibraryView.vue`、`SeriesAssetDetailView.vue` |
| 提交剧本（壳层 + 编辑器 + 右侧说明） | `EpisodeScriptSubmitView.vue` |
| 新建系列（起片名卡片） | `SeriesCreateView.vue` |
| 路由 `/series/:id/episodes` | `frontend/src/router/index.ts` |
| 多视口验收脚本（Windows Chrome 路径 + 新页面） | `frontend/scripts/verify-series-v3.mjs` |

### 6.2 实测结果

| 项 | 命令 | 结果 |
|---|---|---|
| 类型检查 | `npx vue-tsc -b` | exit 0 |
| 构建 | `npm run build` | ✓ built in 9.26s |
| 前端单测 | `npm test` | 104 passed（8 files） |
| 多视口验收 | `node scripts/verify-series-v3.mjs http://localhost:5173 <seriesId>` | **全部通过**：7 个页面 × 4 视口（1440 / 1100 / 768 / 390），横向溢出 0、H1 恒为 1、按钮无裁切、总览主 CTA 首屏 |
| 单集工作区真机检查 | 浏览器打开第 1 集工作区 | H1=系列名（唯一）、集切换按钮、右栏三个状态块、Tab 切换均正常 |
| 颜色 / 断点 | `check-colors.mjs` / `check-breakpoints.mjs` | 新增文件无违规 |

### 6.3 与计划的偏差

| 项 | 说明 |
|---|---|
| 侧栏阻断原因 | readiness 区从「分析结果」移到右栏后，阻断原因以列表形式放在「本集分析」块底部，没有逐条挂在每个状态行下 |
| 空状态 | 剧集页与总览轨道的空状态复用 `EmptyState`，没有新增插画资源 |
| 截图目录 | 仍沿用 `docs/uiux/screenshots/series-v3`（脚本原有输出路径），未更名 |

