# 系列 V3 接口契约（逐集用户剧本 + 自动世界观与人物档案）

> 与 `backend/app/api/v1/series_v3.py` 一一对应。错误格式沿用全局 `{"detail": {"code", "message"}}`。
> 旧 `/api/series` 接口全部保留，新流程只使用本文档中的接口。

## 0. 状态枚举

| 概念 | 字段 | 取值 |
|---|---|---|
| 剧本来源 | `series_script_versions.source_kind` | `user_provided` / `legacy_ai_generated` / `legacy_import` / `unknown` |
| 单集剧本分析 | `analysis_status` | `not_analyzed` / `analyzing` / `review` / `confirmed` / `failed` / `stale` |
| 剧情分析 | `series_episodes.narrative_status` | `not_submitted` / `received` / `analyzing` / `analysis_review` / `confirmed` / `failed` / `stale` |
| 系列知识 | `series_episodes.knowledge_status` | `knowledge_not_started` / `knowledge_extracting` / `knowledge_review` / `knowledge_provisional` / `knowledge_confirmed` / `knowledge_failed` / `knowledge_stale` |
| 连续性 | `continuity_status` | `not_checked` / `checking` / `consistent` / `warning` / `conflict` / `needs_review` / `provisional` / `needs_recheck` |
| 制作解析（派生，不落库） | `project_parse_status` | `not_started` / `analyzing` / `review` / `confirmed` |
| 知识提案 | `series_knowledge_proposals.status` | `proposed` / `confirmed` / `rejected` / `conflict` / `superseded` |

`script_status` 继续表示系列剧本版本工作流（`draft`/`awaiting_review`/`confirmed`/...），与上述四者正交。

## 1. 工作台摘要

`GET /api/series/{series_id}/workspace-summary`

```json
{
  "series_id": "srs_...",
  "series_name": "铜哨纪事",
  "series_status": "active",
  "next_episode_number": 2,
  "state_version": 2,
  "episode_counts": {
    "script_received": 1, "analysis_running": 0, "analysis_review": 1,
    "narrative_confirmed": 1, "knowledge_confirmed": 1,
    "production_running": 1, "production_completed": 0,
    "production_failed": 0, "analysis_failed": 0, "knowledge_failed": 0
  },
  "episodes": [{
    "episode_id": "eps_...", "episode_number": 1, "title": "雨夜",
    "script_status": "confirmed", "production_status": "running",
    "continuity_status": "warning",
    "narrative_status": "analysis_review", "knowledge_status": "knowledge_confirmed",
    "project_parse_status": "confirmed",
    "narrative_confirmed": true, "knowledge_confirmed": true,
    "pending_knowledge_proposals": 0,
    "series_script_version_id": "ssv_...", "content_hash": "...",
    "analysis_status": "review", "knowledge_is_provisional": false
  }],
  "knowledge": {
    "bible_version_id": "sbv_...", "bible_version": 2,
    "worldbuilding_dimensions": 2, "character_count": 2,
    "character_names": ["林夜", "陌生人"],
    "pending_proposals": 0, "status": "已确认"
  },
  "recommended_action": {"type": "start_production", "episode_id": "eps_...", "episode_number": 1, "label": "进入第 1 集制作"},
  "attention_items": [{"kind": "production_running", "episode_id": "eps_...", "episode_number": 1, "label": "第 1 集正在制作", "severity": "info"}],
  "active_production_jobs": [{"episode_id": "eps_...", "episode_number": 1, "production_status": "running", "project_id": "prj_..."}],
  "updated_at": "2026-12-14T16:00:00"
}
```

规则：
- 所有计数为真实查询结果，无数据返回 0，不返回伪造百分比。
- `recommended_action.type` ∈ `submit_script` / `analyze_episode` / `review_episode_analysis` / `confirm_episode_narrative` / `retry_analysis` / `start_production` / `none`。
- `attention_items` 可同时包含多集；`recommended_action` 只代表推荐，不阻止其他并行操作。
- `knowledge.character_count` 只统计**已确认**档案，AI 候选不计入。

## 2. 提交用户剧本

`POST /api/series/{series_id}/episodes/{episode_id}/script-versions` → 201

```json
{"content": "剧本正文", "title": "可选", "production_note": null,
 "client_request_id": "web-1734...", "source_filename": null}
```

返回：
```json
{"episode_id": "eps_...", "series_script_version_id": "ssv_...", "series_script_version": 1,
 "project_id": "prj_...", "project_script_version_id": "scv_...",
 "content_hash": "...", "project_content_hash": "...",
 "source_kind": "user_provided", "analysis_status": "not_analyzed",
 "narrative_status": "received", "script_status": "draft", "reused": false}
```

- 正文必填，上限 50000 字符（与 Project 剧本端点一致），空/超长返回 400。
- 首次提交自动为该集建立真实 Project；已存在则复用。
- 同一 `client_request_id` 重试返回同一结果（`reused: true`），不重复建版本/项目。
- 新版本到达时旧版本 `analysis_status` 置 `stale`，正文不被覆盖。
- 系列归档返回 409 `series_archived`。

`GET /api/episodes/{episode_id}/scripts/current` 返回当前用户版本（含 `hash_consistent`）。

## 3. 启动 / 查询 / 重试分析

`POST /api/episodes/{episode_id}/analysis` → 202

```json
{"series_script_version_id": null, "force": false}
```

返回：
```json
{"episode_id": "eps_...", "task_id": "tsk_...",
 "series_script_version_id": "ssv_...", "content_hash": "...",
 "project_script_version_id": "scv_...",
 "jobs": {"project_parse": "job_...", "narrative": "job_...", "knowledge": "job_..."},
 "reused": {"project_parse": false, "narrative": false, "knowledge": false},
 "stages": ["project_parse", "narrative", "knowledge"], "status": "queued"}
```

- 前置门禁：系列版本必须映射到同文同 hash 的 Project 版本，否则 400 `series_script_hash_mismatch`。
- 同集已有在途分析任务时返回 409 `series_analysis_in_progress`（`force: true` 可强制）。
- 已成功且输入 hash 未变的子任务直接复用（`reused: true`），不重复调用 LLM。

`GET /api/episodes/{episode_id}/analysis`

返回 `episode`（同 §1 单集视图）、`series_state_version`、`analysis`（含 `narrative` / `events` / `continuity`）、`knowledge_proposals`、`readiness`：

```json
{"readiness": {
  "project_parse": {"status": "review", "ready": true, "blockers": []},
  "narrative": {"status": "analysis_review", "ready": true, "confirmed": false, "blockers": []},
  "knowledge": {"status": "knowledge_review", "ready": true, "confirmed": false,
                "blockers": [], "is_provisional": false}}}
```

三类确认分别返回就绪度与阻断原因，不用单一布尔值冒充全部。

`POST /api/episodes/{episode_id}/analysis/retry` → 202，body `{"stage": "narrative", "series_script_version_id": null}`。只重建指定阶段，其余阶段成功结果保留。

## 4. 系列资料与知识提案

`GET /api/series/{series_id}/knowledge`：返回 `worldbuilding`（六维度分组，每项含 `value` / `certainty` / `confidence_level` / `evidence_refs`）、`character_profiles`、`versions`、`pending_proposals`、`dimensions`。

`GET /api/episodes/{episode_id}/knowledge-proposals`：本集全部提案 + `order_blockers`。

`GET /api/episodes/{episode_id}/knowledge-proposals/{proposal_id}`：单条提案详情（字段级 Diff + 证据）。

`POST .../knowledge-proposals/{proposal_id}/confirm`

```json
{"expected_bible_version_id": "sbv_...",
 "accepted_worldbuilding": ["wp_1"], "accepted_characters": ["cp_1"],
 "edits": {"worldbuilding": {"wp_1": {"proposed_value": "用户修订后的值"}},
           "characters": {"cp_1": {"identity": "守夜人首领"}}},
 "decision_note": "可选"}
```

成功返回新版本：
```json
{"proposal_id": "skp_...", "status": "confirmed",
 "bible_version_id": "sbv_...", "bible_version": 3,
 "based_on_version_id": "sbv_prev", "idempotent_replay": false,
 "changes": [{"field_path": "worldbuilding.era.modern_decay", "before": null, "after": {...}}],
 "change_summary": "第 1 集世界观/人物档案更新：世界观 2 项，人物 2 项"}
```

- `accepted_worldbuilding` / `accepted_characters` 为 `null` 表示全部接受；传数组表示只接受列出的条目。
- `expected_bible_version_id` 与当前激活版本不一致 → 409 `series_knowledge_base_conflict`。
- 前序集知识未确认 → 409 `series_episode_order_conflict`。
- 重复确认同一提案 → `idempotent_replay: true`，不重复建版本。
- 提案内容与现有设定完全一致 → 不产生空版本，返回 `note`。

`POST .../knowledge-proposals/{proposal_id}/reject` body `{"reason": "..."}`：保留审计记录，正式资料不变，本集 `knowledge_status` 回到 `knowledge_not_started`。

`POST .../knowledge-proposals/recheck`：前序 Bible 更新后重算基准版本差异，**只重跑知识合并，不重跑制作解析**。

## 5. 三类确认边界

| 确认 | 接口 | 写入 | 门禁 |
|---|---|---|---|
| 制作解析 | 既有 `POST /api/projects/{pid}/parse-versions/{vid}/confirm` | Project 场景/角色/道具/镜头 | ParseVersion 乐观锁 |
| 系列剧情 | 既有 `POST /api/episodes/{eid}/scripts/{sid}/confirm` | `story_events` / `continuity_snapshots` / `plot_threads` / `state_version` | `expected_series_state_version` 乐观锁 + **前序集顺序守卫** |
| 系列知识 | `POST .../knowledge-proposals/{pid}/confirm` | 新 `series_bible_versions` | `expected_bible_version_id` 乐观锁 + 前序知识顺序守卫 |

三者互不冒充，任一成功不代表其他两项成功。可提供「依次确认」辅助操作，但必须逐个调用各自接口并展示部分成功/失败。

## 6. 并行规则（不是门禁）

- 第 N 集视频 `queued` / `running` / `failed` / `cancelled` / `completed` 都不影响第 N+1 集提交剧本与启动分析。
- 第 N 集剧情未确认时，第 N+1 集仍可保存剧本、完成制作解析与知识候选提取；跨集连续性为 `provisional`、知识为 `knowledge_provisional`，不得显示为「一致」。
- 前序剧情确认后：后续 `provisional` 剧集重跑连续性检查；前序 Bible 更新后：后续知识提案重算 Diff。两者都不重复制作解析、不重建资产、不重做分镜。

## 7. 资产映射

`POST /api/episodes/{episode_id}/assets/resolve`

从本集**当前剧本版本**的分析结果提取实体名称（`validation_result.narrative.characters/scenes/props[].name`，兼容旧版顶层字符串数组），按名称在本系列已登记资产中查候选：

```json
{"episode_id": "eps_...", "script_version_id": "ssv_...",
 "candidates": {"林夜": [{"asset_id": "ast_...", "asset_type": "character", "current_version": 2, "name": "林夜"}],
                "铜哨": []},
 "note": "名称匹配仅为提示，同一角色必须由人工确认 Asset ID，禁止仅凭名称合并"}
```

纪律（`asset_registry_service`）：
- 名称匹配**只作提示**，`candidates` 为空表示本系列还没有同名资产，需要走既有资产创建流程。
- 同一角色在不同集必须由人工确认同一个 `asset_id`，禁止仅凭名称自动合并。
- 每集实际使用的资产版本记入 `episode_asset_refs.asset_version`，资产升级不污染历史集数。
- 系列共享通过 `series_assets` 关联实现，**不复制** `asset` 记录。

`POST /api/series/{series_id}/assets?asset_id=...&first_episode_id=...` 登记共享资产；
`GET /api/series/{series_id}/assets/{asset_id}/usage` 查使用历史；
`GET /api/episodes/{episode_id}/assets` 查本集实际使用的资产版本（含 `version_drift`）。

## 8. 连续性重检

`POST /api/episodes/{episode_id}/continuity/recheck`

前序集剧情确认后重检本集连续性。**只重检连续性**，不重跑制作解析、不重建资产、不重做分镜。

```json
{"episode_id": "eps_...", "rechecked": true, "continuity_status": "consistent",
 "provisional": false, "issue_count": 2, "blocked_by_episodes": [],
 "note": "仅重检连续性，未重跑制作解析、未重建资产与分镜"}
```

- 前序集仍未确认剧情 → `provisional: true`，`blocked_by_episodes` 列出待确认集。
- 本集尚无剧情分析结果 → `rechecked: false`，不改任何状态。

## 9. 资产映射与生产进度（Phase 6）

### 9.1 同步本集项目资产

`POST /api/episodes/{episode_id}/assets/sync`

把本集 Project 已产出的 `character` / `scene` / `prop` 登记为系列共享资产，并记录本集使用版本。

```json
{"episode_id": "eps_...", "project_id": "prj_...",
 "registered_series_assets": 3, "registered_episode_refs": 3,
 "skipped": 1, "total_project_assets": 4,
 "note": "只登记本集 Project 自有资产；同名资产不自动合并，跨集绑定需人工确认"}
```

- `skipped` 统计 `keyframe` / `clip` 等镜头级产物——它们不跨集共享。
- **只登记本 Project 自有的资产**，绝不按名称把两集资产并成一个。
- 幂等：重复调用 `registered_*` 均为 0。

### 9.2 候选查询

`GET /api/episodes/{episode_id}/assets/candidates`

```json
{"episode_id": "eps_...", "script_version_id": "ssv_...",
 "candidates": {"林夜": [{"asset_id": "ast_...", "name": "林夜", "asset_type": "character",
                        "version": 2, "match_reason": "name_equal", "requires_manual_confirm": true}]},
 "bound_names": [], "unresolved": ["林夜", "铜哨"],
 "note": "名称匹配仅为提示，同一角色必须由人工确认 Asset ID，禁止仅凭名称合并"}
```

名称来源为当前剧本版本分析结果（`narrative.characters/scenes/props[].name`，兼容旧版顶层字符串数组）。`unresolved` = 已识别但尚未绑定的实体。

### 9.3 人工绑定 / 撤销

`POST /api/episodes/{episode_id}/assets/bind` body `{"asset_id": "ast_...", "usage_type": "character", "is_required": true}`

这是「候选 → 正式」的**唯一入口**：只接受显式 `asset_id`，不做名称推断。若该资产尚未纳入系列，绑定动作即代表用户显式确认纳入。

`DELETE /api/episodes/{episode_id}/assets/{asset_id}`

只删 `manual_confirm` 来源的引用；`project_sync` 来源代表真实产出，不允许通过此接口删除。

### 9.4 生产进度

`GET /api/series/{series_id}/production-progress`

```json
{"series_id": "srs_...", "episodes": [{
   "episode_id": "eps_...", "episode_number": 1, "title": "雨夜",
   "project_id": "prj_...", "production_status": "running",
   "shot_total": 12, "shot_with_video": 5, "asset_count": 8, "video_ratio": 0.417}],
 "note": "只反映生产维度；剧情确认与知识状态见 workspace-summary"}
```

- `video_ratio` 在无镜头时为 `null`，**不返回 0** 冒充「未开始」。
- 本接口只读生产维度，不触碰 `narrative_status` / `knowledge_status` / `script_status` / `state_version`。
