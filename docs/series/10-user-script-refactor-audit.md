# 10 逐集用户剧本 + 自动世界观与人物档案（重构审计与数据契约）

> 本文件是「系列模块重构执行计划 v3」的 Phase 0 交付物：**基于当前 main 分支真实代码的审计结论**，
> 不是设计草案。凡与计划原文不一致处，均在此记录差异与采用的最小改动方案（计划 §15 要求）。
>
> 基线：`2421 passed, 0 failed`（2026-12-14，`backend/.venv/bin/python -m pytest -q`，19m22s）。
> Alembic head：`u1a2b3c4d5e5`（新增迁移接在其后）。

## 1. 现状核实（逐条对计划 §1.2 的复核）

| 计划原文 | 核实结果 | 证据 |
|---|---|---|
| 系列页围绕「续写」组织 | 成立 | `SeriesDetailView.vue` 主 CTA 为 `continueLabel`，调用 `goContinue()` → `series-continue` |
| `workflowSteps` 把「系列设定」固定为完成态 | 成立 | `SeriesDetailView.vue` 中 `status: 'finish'` 硬编码，注释自认「始终视为就绪」 |
| `episode_writing_service.generate_draft()` 生成剧本 | 成立 | 该函数 `script = raw.get("script")` 后落库为 `awaiting_review` |
| 续写 System Prompt 有固定题材假设 | 成立 | `episode_writing_service.py:27` 起「儿童成长类系列故事」 |
| `SeriesContinueView.vue` 展示大量 JSON | 成立 | 页面直接渲染 `context` 预览 JSON |
| 创建系列要求简介/题材/风格/世界观/人物 | 成立 | `SeriesCreateView.vue` 有 6 个非名称字段，其中 3 个写入 Bible |
| 单页堆叠剧集/Bible/连续性/剧情线/资产 | 成立 | `SeriesDetailView.vue` 5 个 tab + 流程轨 + 统计行 |
| `AgentSession` 无 `series_id` | 成立 | `app/models/agent.py` 只有 `project_id` |
| `SeriesEpisode.project_id` 可空，续写时才建 Project | 成立 | `continue_service.ensure_project()` 只在 `create_continue_task` 内调用 |
| 两套 ScriptVersion 未映射 | 成立 | `SeriesScriptVersion` 无任何指向 `script_version.id` 的字段 |
| Project `ScriptVersion` 不可变快照 | **部分成立** | `script_version` 表有唯一约束 `(project_id, version)`，但 `POST /script-versions` 是**覆盖式**：已有行直接改 `content_snapshot` 并 `version += 1`。真正的不可变边界在 `ParseVersion`（解析后锁稿） |
| `Job.project_id` 非空 | 成立 | `app/models/production.py:196` `nullable=False` |
| `/script-agent` 支持 `episode_start` | 成立 | `app/api/v1/script.py:372`，参数 `episode_start` 默认 1 |
| `confirm_parse_version` 与 `confirm_script` 是两个动作 | 成立 | 两个独立端点，前者 `ParseVersion`，后者 `StateCommitService` |
| `confirm_script` 自带事务与 `state_version` 自增 | 成立 | `state_commit_service.py:285` 内部 `db.commit()` |
| 续写任务前置关系「生成→验证→审核」 | 成立 | `series_executor.py` 四阶段 `context_building/writing/validating/awaiting_review` |
| 无世界观/人物档案的结构与提案 | 成立 | `SeriesBibleVersion.content` 是自由 JSON，无 schema、无提案表、无证据字段 |

### 1.1 计划未覆盖、实施必须处理的现状

1. **`POST /api/projects/{id}/script-versions` 是覆盖写**，`content_hash` 由服务端重算。系列提交若要「同事务写入 Project 快照且 hash 一致」，不能直接复用该端点（它会 `commit()` 并可能被解析锁稿拦下）。采用：系列入库时在**同一事务内直接插入** `ScriptVersion` 行（版本号取当前最大值 +1），hash 用同一算法 `sha256(text)`，绕开覆盖语义与锁稿语义，并在两处各存 hash 供校验。
2. **`Job.project_id` 非空**：三个分析子任务都必须绑定该集真实 Project，与计划 §6.5 一致。
3. **`ParseVersion` 的 `expected_episodes` / `completed_status`** 由 script_agent 按 `episode_start` 与批次数写入；单集 Project 传 `episode_start=1` 时天然是单集口径，无需改造执行器（已有 `episode_start` 幂等键）。
4. **`episode_writing_service` 的规范化函数可复用**：`_normalize_events` / `_normalize_state_changes` / `_normalize_plot_thread_updates` 与 `run_continuity_check` 与「生成剧本」无关，抽出复用可避免两套契约漂移。保留 `generate_draft` 以兼容历史续写任务（旧任务仍在 worker 队列中），但新流程不再调用。
5. **`series_script_versions.validation_result` 现被当作「事件候选」读取**（`confirm_script` 端点从 `validation["events"]` 取）。新流程把剧情分析结果写入同一字段的 `narrative` 子键，同时**保持 `events` 键位置不变**，避免破坏既有确认链路。

## 2. 数据映射（最终契约）

### 2.1 两套 ScriptVersion 的映射

```
用户提交正文
  └─ series_script_versions (不可变，version 递增)
       ├─ content               原文（唯一事实来源，分析只读）
       ├─ content_hash          sha256(原文)
       ├─ source_kind           user_provided / legacy_ai_generated / legacy_import / unknown
       ├─ project_script_version_id ──┐
       ├─ client_request_id      幂等键（同 episode 内唯一）
       └─ analysis_status        not_analyzed / analyzing / review / confirmed / failed / stale
                                    │
                                    ▼
                          script_version (Project 层，同事务插入，同 hash)
                                    │
                                    ├─ ParseVersion（script_agent 产物）
                                    └─ Job(script_agent, project_id=该集 Project)
```

约束（代码内强制）：
- 插入前校验 `sha256(series.content) == sha256(project.content_snapshot)`，不等则 `series_script_hash_mismatch` 400，且不建解析任务。
- 一个 `series_script_version` 最多映射一个 `project_script_version_id`（列级唯一索引）。
- 重新提交生成新版本，旧版本 `analysis_status` 置 `stale`，旧 ParseVersion 不改写。

### 2.2 三类数据边界

| 类别 | 载体 | 谁写 | 确认动作 |
|---|---|---|---|
| 系列稳定知识 | `series_bible_versions.content`（结构化 `worldbuilding` + `character_profiles`） | `knowledge_commit_service` | `POST .../knowledge-proposals/{id}/confirm` |
| 单集剧情事实 | `story_events` / `continuity_snapshots` / `plot_threads` | `state_commit_service` | `POST .../scripts/{id}/confirm` |
| 制作资产 | `asset` / `series_assets` / `episode_asset_refs` | 既有资产链路 | `confirm_parse_version` + 资产审核 |

### 2.3 新增状态字段（互不替代）

| 字段 | 位置 | 取值 |
|---|---|---|
| `project_parse_status` | **派生**（不落库） | 由 `Project.current_parse_version_id` + `ParseVersion.status` 推出：`not_started` / `analyzing` / `review` / `confirmed` / `failed` |
| `narrative_status` | `series_episodes.narrative_status` | `not_submitted` / `received` / `analyzing` / `analysis_review` / `confirmed` / `failed` / `stale` |
| `knowledge_status` | `series_episodes.knowledge_status` | `knowledge_not_started` / `knowledge_extracting` / `knowledge_review` / `knowledge_provisional` / `knowledge_confirmed` / `knowledge_failed` / `knowledge_stale` |
| `continuity_status` | 既有列，**扩展取值** | 追加 `provisional` / `needs_recheck`（原 `needs_review` 保留） |
| `production_status` | 既有列 | 不变 |

`script_status` 继续表示「系列剧本版本工作流」，与上述三者正交。

## 3. 任务依赖图

```
POST /episodes/{id}/analysis
  └─ Task(task_type=series_episode_analysis, project_id=该集 Project, series_id, episode_id)
       ├─ Stage project_parse  → Job(script_agent)        ← 既有执行器
       ├─ Stage narrative      → Job(series_narrative_agent)
       └─ Stage knowledge      → Job(series_knowledge_agent)
```

- 三阶段无 `depends_on`，并行可独立失败/重试。
- 阶段终态由既有 `bridge_job_event` 桥接（Job 事件 → Task 阶段），不需要新事件通道。
- 单子任务重试：`POST /episodes/{id}/analysis/retry`（body 带 `stage`），只重建该阶段 Job，其余阶段成功结果按 `content_hash` + `base_bible_version_id` 复用。
- 输入变化（新剧本版本或新激活 Bible）→ 受影响产物 `analysis_status=stale` / `knowledge_status=knowledge_stale`，不自动重跑。

## 4. API 契约（新增/变更）

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | `/api/series/{id}/workspace-summary` | 工作台摘要：计数、`recommended_action`、`attention_items`、知识状态 |
| GET | `/api/series/{id}/next-episode-number` | 已有 |
| POST | `/api/series/{id}/episodes/{eid}/script-versions` | 提交用户剧本（幂等 + 双写 + hash 校验） |
| GET | `/api/episodes/{eid}/scripts/current` | 当前用户版本（含 `project_script_version_id`、hash） |
| POST | `/api/episodes/{eid}/analysis` | 启动三子任务，返回 `task_id` + 三个 `job_ids` |
| GET | `/api/episodes/{eid}/analysis` | 三路结果 + 三态就绪/阻断原因 + 连续性状态 |
| POST | `/api/episodes/{eid}/analysis/retry` | 只重试指定子任务 |
| GET | `/api/series/{id}/knowledge` | 正式世界观分组 + 人物档案 + 版本 + 待审提案摘要 |
| GET | `/api/episodes/{eid}/knowledge-proposals` | 本集提案（Diff/证据/certainty/base 版本） |
| POST | `/api/episodes/{eid}/knowledge-proposals/{pid}/confirm` | 确认（`expected_bible_version_id` 乐观锁 + 顺序守卫 + 幂等） |
| POST | `/api/episodes/{eid}/knowledge-proposals/{pid}/reject` | 拒绝并留审计 |
| POST | `/api/episodes/{eid}/knowledge-proposals/recheck` | 前序 Bible 更新后重算 Diff |

## 5. 迁移草案（新增列/表，全部可空或带 server_default）

`series_script_versions`：`source_kind`、`project_script_version_id`（唯一索引）、`content_hash`、
`analysis_schema_version`、`analysis_status`、`source_filename`、`client_request_id`（`(episode_id, client_request_id)` 唯一索引）。

`series_episodes`：`narrative_status`、`knowledge_status`、`knowledge_proposal_id`、`latest_received_script_version_id`。

`series_bible_versions`：`schema_version`、`based_on_version_id`、`source_proposal_id`。

新表 `series_knowledge_proposals`：见 §6。

`task`：`series_id`、`episode_id`（可空 + 索引）。

历史数据回填：`source_kind` 由 `created_by` 推断——`episode_writing_agent` → `legacy_ai_generated`，
`user` → `legacy_import`（不猜成 `user_provided`，因为无法证明正文来自用户）。

## 6. 知识提案结构

```json
{
  "schema_version": "series_knowledge_v1",
  "base_bible_version_id": "sbv_...",
  "worldbuilding_proposals": [
    {"proposal_id": "wp_1", "field_path": "worldbuilding.world_rules.infection",
     "change_type": "add", "proposed_value": "…", "certainty": "explicit",
     "confidence_level": "high",
     "evidence_refs": [{"episode_id": "eps_…", "series_script_version_id": "ssv_…", "quote": "…"}]}
  ],
  "character_proposals": [
    {"proposal_id": "cp_1", "character_id": "spc_…", "match_candidate_id": null,
     "canonical_name": "…", "aliases": [], "role_candidate": "protagonist",
     "identity": "…", "appearance_baseline": "…", "costume_variants": [],
     "personality": [], "goals_and_motivation": [], "relationships": [],
     "affiliations": [], "abilities_and_limits": [],
     "certainty": "explicit", "confidence_level": "medium", "evidence_refs": []}
  ]
}
```

校验：`change_type ∈ {add, update, conflict}`、`certainty ∈ {explicit, inferred, unknown}`、
`confidence_level ∈ {high, medium, low}`、`field_path` 必须在白名单前缀内、`quote` 必须能在原文中
（去空白后）定位到，否则该条证据丢弃并把 `certainty` 降级为 `inferred`。

## 7. 与计划的差异记录

| 计划 | 实际采用 | 原因 |
|---|---|---|
| 建议新增 `SeriesScriptVersion.analysis_status` 枚举含 `superseded` | 采用 `stale` | 与既有 `script_status.superseded` 区分：前者是「分析产物过期」，后者是「剧本版本被替代」 |
| 计划称 Project `ScriptVersion` 不可变 | 实为覆盖写，不可变边界在 ParseVersion | 见 §1.1-1；系列链路直接插入新行，不复用覆盖端点 |
| 计划 §6.4 要求「同一 Task 下三个子任务」 | 采用统一 Task + 三 TaskStage，Job 绑定真实 Project | `Job.project_id` 非空，不能造空 Project |
| 计划 §3.1 建议 `EpisodeWorkspaceView` 新路由 | 采用 `/series/:id/episodes/:episodeId` + `/series/:id/episodes/new` | 与计划表格一致，保留 `/series/:id/continue` 兼容旧书签 |
