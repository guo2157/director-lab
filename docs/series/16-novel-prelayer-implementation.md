# 16 · 连续集小说前置层实现说明（series-novel）

> 执行计划与验收清单：`docs/series-novel/implementation-plan.md`；验收记录：`docs/series-novel/acceptance.md`；
> 决策与核实记录：`docs/DECISIONS.md` 末尾「连续集小说前置层重构记录（series-novel）」（AG-122 ~ AG-130）。

## 1. 目标与边界

在既有连续集（系列 / 单集项目 / 公共素材库 `series_library_assets`）之上增加一层「小说前置层」：

```
① 导入小说（txt/md；docx 需 python-docx）或手写章节
② 纯代码切章（预览、合并 / 拆分 / 改标题；新章节只追加到末尾）
③ 逐章 LLM 提取实体（标准名 / 别名 / 外形 / 本章摘要）→ 合并为系列文字实体表
④ 批量生成剧本：大纲先扩写 → 章节改写（adapt）→ 单集 normalize → 代码检查 → 最多 2 轮回灌
⑤ 确认保存（逐集或批量）：沿用 submit_user_script 写 SeriesScriptVersion + 项目 ScriptVersion
⑥ 批量分析（仅已确认集）：复用单集解析；解析确认后绑定实体表并按标准名+别名引入公共素材
⑦ 按实体 / 变体出图（排队、每个只出一次）→ 审核通过后才进公共库 → 各集写 EpisodeAssetRef 快照
⑧ 分镜 / 视频 / 配音 / 成片仍走既有单集页面与流程
```

单集流程、旧连续集（`source_kind=legacy_script`）与公共素材库行为保持兼容。

## 2. 数据模型（迁移）

| 迁移 | 内容 |
| --- | --- |
| `a0b1c2d3e4f5_series_novel_prelayer` | `series` 目标值 / 并发 / 梗概；`series_episodes` 章节字段与生成状态（历史集回填 `legacy_script/confirmed`）；`series_import_batches`；`series_script_drafts`；`series_assets.asset_id` 可空 + 文字实体字段 + 部分唯一索引 `uq_series_assets_text_identity`（回填历史有图身份 confirmed / approved） |
| `b0c1d2e3f4a5_series_entity_extraction` | `series_entity_merge_candidates`（精确合并记录 + 待确认候选 + 撤销快照）；`series_episodes.entity_extraction`；`series.book_summary` |
| `c0d1e2f3a4b5_series_entity_bindings` | `series_entity_bindings`（解析确认后项目实体↔系列实体绑定与 `skip_generation`） |

全部迁移在 SQLite 临时库验证 upgrade / downgrade 双向可跑（`tests/test_series_novel_migration.py`）。

## 3. 后端模块

| 模块 | 职责 |
| --- | --- |
| `services/series/chapter_import_service.py` | 解码（BOM / utf-8 / gb18030 / big5）、清洗审计、行首标题切章（卷层级、目录页丢弃、章号校验、短间距提示、超预算拆集建议）、内容类型识别、追加落库、章节修改 |
| `services/series/entity_extraction_service.py` | 逐章实体提取（单次只装一章）、精确合并/候选对（LLM same/different/unsure，不自动合并）、upsert 幂等、撤销合并、确认整表与全书梗概（map-reduce） |
| `services/series/context_budget.py` | 有效输入预算（模型能力探测 + 配置回落）、引号台词屏蔽命中实体、五级裁剪顺序、本章原文/H3 约束永不裁剪 |
| `services/series/script_checks.py` | 守恒（复用 `verify_normalize_output`，基准改写稿、别名先映射标准名）、格式、实体表（别名报错 / 表外候选）、预算（时长/镜头粗估 + 拆集建议）、造型行解析 |
| `services/series/script_generation_service.py` | 生成循环（adapt → normalize ×≤3 → 检查 → error 回灌；哈希未变即停）、手改只检查、上传先检查、确认保存 |
| `services/series/series_batch_job_service.py` | 系列批量 Job 框架：子项进度、并发上限 `min(series.gen_concurrency, llm_job_concurrency)`、429/5xx 指数退避最多 3 次、失败清单、只重跑失败、取消标志位 |
| `services/series/entity_asset_service.py` | 按实体/变体出图入队（只出一次）、候选版本登记（不写公共库）、审核通过写公共库与各集快照引用、新版本提示与批量同步 |
| `services/series/stale_service.py` | 仅章节原文或实体标准名/外形变化触发过期传播；已分析集只提示不改数据 |
| `worker/series_novel_executor.py` | job_type：`series_extract_entities` / `series_generate_scripts` / `series_check_scripts` / `series_batch_analysis` / `series_render_entities` / `series_sync_refs` |

关键防护：
- `script_writing` / `dialogue_audit` 把 `造型`、`场次`、`旁白` 等保留前缀排除出人物与对白抽取；`source_index` 将造型行归类为 `costume`；解析提示词与 `normalize_parse_output` 把造型行映射到该场相关镜头的 `start_state/end_state` 的 `costume` / `injury`；
- 新流程单集出图只登记候选版本，不自动写公共库；`legacy_script` 保留旧自动同步兼容；
- 审核通过接口支持实体或变体 id；变体入库名为 `标准名·变体名`，不改主形象。

## 4. 接口（`api/v1/series_v3.py`）

新增：
- 导入/切章：`POST /series/{sid}/chapters/preview`、`POST /series/{sid}/chapters/import`、`POST /series/{sid}/chapters`、`GET /series/{sid}/chapters/batches`、`PATCH /episodes/{eid}/chapter`
- 实体表：`POST /series/{sid}/entities/extract`、`GET /series/{sid}/entities`、`PATCH /series/{sid}/entities/{eid}`、`POST /series/{sid}/entities/merge-decisions`、`POST /series/{sid}/entities/merges/{mid}/undo`、`POST /series/{sid}/entities/confirm`、`PATCH /series/{sid}/settings/targets`
- 剧本：`POST /series/{sid}/scripts/generate`、`POST /series/{sid}/scripts/check`、`PUT /episodes/{eid}/script-draft`、`GET /episodes/{eid}/generation`、`POST /series/{sid}/scripts/confirm`
- 分析/资产/任务：`POST /series/{sid}/analysis/batch`、`POST /series/{sid}/assets/render`、`POST /series/{sid}/asset-library/{aid}/approve`、`POST /series/{sid}/episodes/sync-refs`、`GET /series/{sid}/jobs/{jid}`、`POST /series/{sid}/jobs/{jid}/retry-failed`、`POST /series/{sid}/jobs/{jid}/cancel`

原有 `scripts/precheck`、`scripts/split-submit`、`library/*`、`script-normalize` 保留兼容。

## 5. 前端（P6）

- 路由：`/series/:id/import|chapters|entities|scripts|analysis|assets`；旧公共素材库保留在 `/series/:id/library`；
- 组件：`SeriesProgressRail.vue`（7 步流程 + 计数 + 真 disabled 与 aria-label 锁定原因）、`BatchJobPanel.vue`、`EpisodeDetailDrawer.vue`（原文/剧本/检查、轮次与对比、手改只检查）；
- 视图：`SeriesImportView`、`SeriesChaptersView`、`SeriesEntitiesView`、`SeriesScriptsView`、`SeriesAnalysisView`、`SeriesEntityAssetsView`；
- `SeriesShell` 标签改为「制作 / 角色设定 / 公共资产」；单集项目面包屑追加「返回系列」；
- `scripts/verify-series-v3.mjs` 增加新路由冒烟；`npm run build` 通过，对比度检查通过。

## 6. 测试清单

- `test_series_novel_migration.py`（P1/P3/P5 迁移双向与回填）
- `test_series_chapter_import.py`（P2 切章全部边界用例、内容识别、追加末尾、目标值写入项目 settings）
- `test_series_entity_merge.py`（P3 精确合并、候选不自动合并、撤销、幂等、确认与全书梗概、实体 API）
- `test_series_context_budget.py`、`test_series_script_checks.py`、`test_series_generation_loop.py`（P4 预算裁剪顺序、四项检查、造型行、生成循环各分支、确认与分析关口、解析映射）
- `test_series_batch_jobs.py`、`test_series_library_approval.py`、`test_series_stale.py`（P5 并发/失败/重试失败/取消/429 重试/批量分析跳过、同名不覆盖审核入库与别名引入、过期传播）
