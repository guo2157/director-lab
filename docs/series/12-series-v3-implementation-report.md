# 12 系列 V3 实施报告：逐集用户剧本 + 自动世界观与人物档案

> 对应计划 `Director-Lab系列模块重构执行计划_v3_自动世界观与人物档案版.md`。
> 本报告只记录**经工具实际验证**的结果，未完成项在 §6 如实列出。

## 1. 重构目标

把「系列」模块从「AI 续写 + 单页堆叠」改为「用户逐集提供剧本 + AI 只做三路分析 + 三类独立确认」。

核心纪律：

1. **AI 不创作、不续写、不改写剧本正文**。用户原文是唯一事实来源，分析结果不得回写 `content`。
2. **状态正交**：`narrative_status` / `knowledge_status` / `script_status` / `production_status` 互不替代。
3. **生产状态绝不参与**「能否提交 / 分析下一集」的判断。
4. **Agent 只能写提案**，正式 Bible 必须经用户确认创建。
5. **不伪造进度**，所有计数为真实查询。

## 2. 代码规模（实测行数）

### 2.1 后端新增

| 文件 | 行数 |
|------|------|
| `app/api/v1/series_v3.py` | 423 |
| `app/services/series/knowledge_commit_service.py` | 560 |
| `app/services/series/episode_analysis_service.py` | 412 |
| `app/services/series/workspace_summary_service.py` | 357 |
| `app/services/series/knowledge_schema.py` | 286 |
| `app/services/series/analysis_orchestrator.py` | 268 |
| `app/services/series/script_submission_service.py` | 256 |
| `app/services/series/asset_mapping_service.py` | 339 |
| `app/worker/series_analysis_executor.py` | 289 |
| `app/services/series/knowledge_extraction_service.py` | 146 |
| `alembic/versions/v1a2b3c4d5e6_series_user_script_and_knowledge.py` | 184 |
| **小计** | **3520** |

### 2.2 后端测试

| 文件 | 行数 | 用例数 |
|------|------|--------|
| `tests/test_series_v3_e2e.py` | 1192 | 29 |
| `tests/test_series_script_submission.py` | 230 | 10 |
| **小计** | **1422** | **39** |

### 2.3 前端

| 文件 | 行数 |
|------|------|
| `views/series/EpisodeWorkspaceView.vue` | 988 |
| `views/series/SeriesDetailView.vue`（重写） | 677 |
| `views/series/SeriesKnowledgeView.vue` | 511 |
| `types/seriesV3.ts` | 352 |
| `views/series/EpisodeScriptSubmitView.vue` | 287 |
| `views/series/SeriesCreateView.vue`（重写） | 133 |
| `api/seriesV3.ts` | 127 |
| `scripts/verify-series-v3.mjs` | 160 |
| **小计** | **3235** |

## 3. 数据模型变更

### 3.1 新增枚举

| 枚举 | 取值 |
|------|------|
| `SCRIPT_SOURCE_KIND` | `user_provided` / `legacy_ai_generated` / `legacy_import` / `unknown` |
| `SCRIPT_ANALYSIS_STATUS` | `not_analyzed` / `analyzing` / `review` / `confirmed` / `failed` / `stale` |
| `EPISODE_NARRATIVE_STATUS` | `not_submitted` / `received` / `analyzing` / `analysis_review` / `confirmed` / `failed` / `stale` |
| `EPISODE_KNOWLEDGE_STATUS` | `knowledge_not_started` / `knowledge_extracting` / `knowledge_review` / `knowledge_provisional` / `knowledge_confirmed` / `knowledge_failed` / `knowledge_stale` |
| `KNOWLEDGE_PROPOSAL_STATUS` | `proposed` / `confirmed` / `rejected` / `conflict` / `superseded` |

`EPISODE_CONTINUITY_STATUS` 增加 `provisional` / `needs_recheck`。

### 3.2 新增列

- `series_script_versions`：`source_kind`、`project_script_version_id`、`content_hash`、`analysis_schema_version`、`analysis_status`、`source_filename`、`client_request_id`（`(episode_id, client_request_id)` 唯一）
- `series_episodes`：`narrative_status`、`knowledge_status`、`knowledge_proposal_id`、`latest_received_script_version_id`、`continuity_status`
- `series_bible_versions`：`schema_version`、`based_on_version_id`、`source_proposal_id`
- `task`：`series_id`、`episode_id`（均 nullable + index）

### 3.3 新增表

`series_knowledge_proposals`：Agent 提取的知识候选，用户确认前不进入正式 Bible。

### 3.4 历史数据回填

`source_kind` 按 `created_by` 回填为 `legacy_ai_generated` / `legacy_import` / `unknown`，**绝不猜成 `user_provided`**（无法证明历史正文来自用户）。同时补算历史 `content_hash`。

## 4. 关键实现决策

详见 `docs/DECISIONS.md` AG-95 ~ AG-102。摘要：

| 编号 | 决策 |
|------|------|
| AG-95 | 系列与 Project 双写 `ScriptVersion`，同事务、同 hash；`project_script_version_id` + hash 一致才允许排解析任务 |
| AG-96 | 分析拆三子任务（`project_parse` / `narrative` / `knowledge`），独立失败与重试 |
| AG-97 | 知识走提案表 + `base_bible_version_id` 乐观锁 + 前序集顺序守卫 + 幂等键 |
| AG-98 | `confirm_script` 增加前序集顺序守卫，只拦剧本确认状态、不看视频生产状态 |
| AG-99 | 前端由后端 `recommended_action` 驱动，不复制优先级规则 |
| AG-100 | `resolve_episode_assets` 读取 V3 `narrative.*[].name`；补齐提示词注册表三处导入 |
| AG-101 | 前端轮询用独立 `ref` + `watch`，禁止在 `useQuery` 内引用 `query` 自身（TDZ 白屏） |
| AG-102 | 启动探活使用独立 `STARTUP_PROBE_TIMEOUT = 8.0` |
| AG-103 | 连续性重检独立端点，复用 `attach_continuity`，不重调 LLM |
| AG-104 | 资产映射四动作：sync 只登记本 Project 资产，绑定必须显式 `asset_id` |
| AG-105 | 生产进度无镜头时 `video_ratio` 返回 `null`，不返回 0 |

## 5. 验收结果（实测）

| 项 | 命令 | 结果 |
|------|------|------|
| 后端全量 | `pytest -q -p no:cacheprovider` | **2460 passed, 0 failed, EXIT=0**（基线 2421，净增 39） |
| 系列 + 注册表专项 | 7 个测试文件 | **84 passed** |
| 前端类型检查 | `npx vue-tsc -b` | exit 0 |
| 前端构建 | `npm run build` | ✓ built in 22.59s |
| 前端单测 | `npm test` | **104 passed**（8 files） |
| 真机多视口 E2E | `node scripts/verify-series-v3.mjs` | **20/20 全绿**（4 视口 × 5 页面） |
| Phase 6 资产映射 | `pytest -k "asset_sync or manual_bind or production_progress"` | **5 passed**（含同名不合并、不改剧情状态） |
| 3 集端到端 | `pytest -k "three_episode"` | **1 passed** |
| 对比度 | `npm run check:contrast:strict` | 全部令牌 ≥ 4.5:1 |
| 迁移往返 | 临时库 upgrade → downgrade → upgrade | 逐列断言通过 |
| 生产库迁移 | `alembic upgrade head` | `u1a2b3c4d5e6` → `v1a2b3c4d5e6` |
| 真实接口 | `GET /api/series/{id}/workspace-summary` | 200，`recommended: start_production` |
| 服务重启 | `systemctl restart` → health 200 | **17s**（改前约 2 分钟） |

多视口 E2E 覆盖 1440×900 / 1100×800 / 768×1024 / 390×844 × 5 个页面，断言：横向溢出 0、每页 H1 恰好 1 个、主 CTA 在首屏、无按钮被裁。

## 6. 遗留项

| 项 | 状态 | 说明 |
|------|------|------|
| `check:colors:strict` | 存量失败 | 16 处 hex 在 `ArtifactGallery.vue` / `MvToolView.vue` / `AssetCard.vue` 等既有文件，本次未触碰 |
| `check:breakpoints:strict` | 存量失败 | 3 处非标准断点（640 / 520 / 960），同上 |
| `SeriesContinueView` | 保留 | 旧续写页仍挂 `/series/:id/continue` 兼容旧书签，新流程不再使用 |
| 非线性时间线 | 不支持 | AG-98 守卫有意阻止跳集确认，V1 需按顺序提交 |
| Phase 6 资产映射 | 已完成 | sync / candidates / bind / unbind + production-progress 五个端点；同名不自动合并有测试锁定 |
| Phase 5-4 连续性重检 | 已完成 | `POST /episodes/{id}/continuity/recheck`，前序确认后可从 provisional 转正式 |
| 3 集端到端案例 | 已完成 | `test_three_episode_full_flow`，含第 1 集视频失败不阻断第 3 集 |
| `music_lyrics_writer` 顺序依赖 | 已修 | 补 `music_handler` 导入后 `test_prompt_registry` 单跑与全量均通过 |

## 7. 新增文档

- `docs/series/10-user-script-refactor-audit.md`：Phase 0 审计，逐条核实计划 §1.2 的 17 个问题 + 5 条补充发现
- `docs/series/11-series-v3-api.md`：接口契约（状态枚举、工作台摘要、剧本提交、三路分析、知识提案、资产映射）
- `docs/series/12-series-v3-implementation-report.md`：本文件
- `docs/DECISIONS.md`：AG-95 ~ AG-102
