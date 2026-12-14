# 14 系列 V5 实施报告：公共资产库与跨集复用

> 对应计划 `docs/series/13-series-v5-shared-assets-plan.md`。
> 本报告只记录**经工具实际执行并验证**的结果；未完成项与偏差在 §6 如实列出。

## 1. 范围

V3 已交付逐集用户剧本、三路分析、三类确认与并行门禁（见 `12-series-v3-implementation-report.md`）。
V5 只做增量：**系列公共资产库**——身份、视觉变体、匹配提案、跨 Project 复用、证据防伪、
归档/合并，以及对应的前端页面。V3 的三路分析、确认链路、状态枚举全部复用，未重写。

## 2. 代码规模（实测行数）

### 2.1 后端新增

| 文件 | 行数 | 说明 |
|------|------|------|
| `app/services/series/asset_library_service.py` | 1012 | 身份 CRUD、库版本、变体、本地引用行与媒体快照、归档/合并 |
| `app/services/series/asset_matching_service.py` | 1201 | 确定性匹配、六动作提案、确认/拒绝/批量/重算 |
| `alembic/versions/w1a2b3c4d5e7_series_asset_library.py` | 193 | 增量迁移 + 身份字段回填 |
| `app/models/series_asset.py`（重写） | 267 | 身份 / 变体 / 提案 / 每集引用 |

### 2.2 后端改动

| 文件 | 改动 |
|------|------|
| `app/models/series.py` | `Series.asset_library_version`（乐观锁） |
| `app/models/ids.py` | `series_asset_variant_id` / `series_asset_proposal_id` |
| `app/services/errors.py` | 9 个资产库错误码（含 `asset_library_version_conflict`） |
| `app/services/series/asset_registry_service.py` | 登记时补齐身份字段；`commit` 可组合 |
| `app/services/series/asset_mapping_service.py` | `sync` 走身份登记并推进库版本；`bind` 记新建身份 |
| `app/services/series/workspace_summary_service.py` | `shared_asset_counts`、`asset_library_version`、资产待审计数与 attention |
| `app/services/series/context_builder_service.py` | 上下文只取 `active` 身份（归档/合并不推荐） |
| `app/worker/series_analysis_executor.py` | 分析成功后自动执行确定性匹配（失败不影响分析结果） |
| `app/api/v1/series.py` | `/assets` 保持兼容形状；`/episodes/{id}/workspace` 增加资产使用关系 |
| `app/api/v1/series_v3.py` | 17 个新端点（资产库 10 + 提案 7） |

### 2.3 后端测试

| 文件 | 行数 | 用例数 |
|------|------|--------|
| `tests/test_series_v5_asset_library.py` | 635 | 10 |
| `tests/test_series_v5_migration.py` | 183 | 2 |

### 2.4 前端

| 文件 | 行数 | 说明 |
|------|------|------|
| `views/series/SeriesAssetLibraryView.vue` | 631 | 资产库（角色/场景/道具/待审核 + 合并） |
| `views/series/SeriesAssetDetailView.vue` | 570 | 身份 + 变体 + 出场记录 |
| `views/series/EpisodeWorkspaceView.vue` | 2179 | 「资产」Tab 升级为提案审核 |
| `api/seriesV3.ts` | 444 | 17 个 API 封装 |
| `types/seriesV3.ts` | 540 | 提案/身份/变体/使用记录类型 |

## 3. 数据模型变更

### 3.1 新增列

- `series`：`asset_library_version`（默认 1，与 `state_version` / Bible 版本独立）。
- `series_assets`：`asset_type`、`canonical_name`、`aliases`、`description`、
  `lifecycle_status`、`canonical_asset_id`、`canonical_asset_version`、
  `last_seen_episode_id`、`merged_into_id`、`updated_at`。
- `episode_asset_refs`：`variant_id`、`script_version_id`、`content_hash`。

### 3.2 新增表

- `series_asset_variants`：变体类型（outfit/age/form/environment/condition/lighting/weather）、
  来源集与剧本版本、`project_asset_id + asset_version`（钉版本）、`is_default`、两态生命周期。
- `series_asset_proposals`：六动作 + 置信度 + 证据 + `base_asset_library_version` 乐观锁 +
  幂等键唯一 + 审核记录。

### 3.3 回填

历史 `series_assets` 的 `asset_type` / `canonical_name` / `canonical_asset_id` /
`canonical_asset_version` 从关联 `asset` 行回填（事实，不猜测）；`lifecycle_status='active'`；
历史 `episode_asset_refs` 新列留空，不伪造来源。

## 4. 关键实现决策

见 `docs/DECISIONS.md` AG-106 ~ AG-112，摘要：

| 编号 | 决策 |
|------|------|
| AG-106 | 跨 Project 复用 = 本地引用行 + 媒体快照复制 + 确定性文件名去重；不放开 `Asset.project_id` |
| AG-107 | 提案确认后同事务重算本集未决策提案，避免兄弟提案被乐观锁误判过期 |
| AG-108 | `series_assets` 不建同名唯一索引（历史同名数据会让迁移失败）；同名拦截只在显式新建 |
| AG-109 | 匹配是确定性后置步骤：不新增 TaskStage、不新增 LLM 任务，失败不回滚分析结果 |
| AG-110 | 候选证据从原文按行截取；原文找不到证据的候选一律降级 `unresolved` |
| AG-111 | 资产匹配不进 `recommended_action`，只进 `attention_items`（它不是生产门禁） |
| AG-112 | `GET /series/{id}/assets` 保持原形状，新增 `GET /series/{id}/asset-library` 承载富响应 |

## 5. 验收结果（实测）

| 项 | 命令 | 结果 |
|------|------|------|
| V5 资产库端到端 | `python -m pytest tests/test_series_v5_asset_library.py -q` | **10 passed** |
| V5 迁移往返与回填 | `python -m pytest tests/test_series_v5_migration.py -q` | **2 passed** |
| 系列 V3 回归 | `python -m pytest tests/test_series_v3_e2e.py -q` | **29 passed** |
| 后端全量回归 | `python -m pytest -q -p no:cacheprovider` | **2471 passed, 2 failed**（1320s）。2 个失败均在 `tests/test_music_audio_content_type.py`：Python 3.12 的 `mimetypes` 对 `.wav` 返回 `audio/wav`，测试仍断言 `audio/x-wav`，属存量环境差异，与本次改动无关（音乐模块未触碰） |
| 前端类型检查 | `npx vue-tsc -b` | exit 0 |
| 前端构建 | `npm run build` | ✓ built |
| 前端单测 | `npm test` | **104 passed**（8 files） |
| 硬编码颜色 / 断点 / 对比度 | `node scripts/check-colors.mjs` / `check-breakpoints.mjs` / `check-contrast.mjs` | 新增文件无违规；对比度令牌全部 ≥ 4.5:1 |
| 正式库迁移 | `python -m alembic upgrade head` | `v1a2b3c4d5e6` → `w1a2b3c4d5e7` |
| 正式库备份 | 迁移前复制 | `backend/data/backup/director_lab_before_v5_20261214.db`（14 MB） |
| 服务重启 | `uvicorn app.main:app --port 8000` | `/api/health` 200（`database: ok`、`worker: ok`） |
| 新端点注册 | `GET /openapi.json` | 17 个新路径全部在列 |

## 6. 与计划的偏差与遗留

| 项 | 状态 | 说明 |
|------|------|------|
| 匹配作为 TaskStage | 未按计划 | 计划 §6.4 写「同 Task 新增 stage」；实测 `schedule_ready_stages` 会启动无 Job 的阶段并永不完成，改为挂在三路 Job 成功路径末尾（AG-109）。任务卡仍由三路阶段表达 |
| `(series_id, asset_type, canonical_name)` 唯一索引 | 未建 | 历史同系列同名资产（不同集各自生成）会让迁移直接失败；改为服务层在显式新建时拦截（AG-108） |
| 批量确认白名单 | 略放宽 | 计划要求 `keep_episode_local` 也需 high 置信；实现允许该动作任意置信批量（它不写系列数据、无破坏性），复用仍要求 high + 唯一目标 |
| `GET /series/{id}/assets` 富响应 | 改路径 | 保留旧形状，新增 `/asset-library`（AG-112） |
| 资产合并审计表 | 未建 | 合并只写 `lifecycle_status='merged'` + `merged_into_id` + `updated_at` + 决策记录，按 §5.6 不为其单造历史表 |
| 资产库列表 N+1 | 已知 | `identity_payload` 每个身份单独查变体；单系列资产量级（数十条）可接受，后续分页加深时再批量优化 |
| 旧 `/assets/candidates` | 保留原实现 | 前端已切到 `/asset-proposals`；旧端点保持原行为（名称候选提示），未改为内部走提案数据，避免影响既有调用方 |
| Playwright 多视口 E2E | 未执行 | 新页面沿用既有断点与布局约束，颜色/断点/对比度脚本已过；浏览器级验证建议在有真实剧本数据后补跑 |
| 存量测试 2 条失败 | 非本次引入 | `test_music_audio_content_type` 断言 `audio/x-wav`，Python 3.12.10 的 `mimetypes.guess_type('a.wav')` 返回 `audio/wav`；本次未改音乐模块，属环境/版本差异，建议单独修正断言 |

## 7. 新增文档

- `docs/series/14-series-v5-implementation-report.md`：本文件
- `docs/DECISIONS.md`：AG-106 ~ AG-112
