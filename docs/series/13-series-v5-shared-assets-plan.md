# Director-Lab 系列连续剧流程与公共资产重构执行计划（V5：V3 对账收敛 + 公共资产库落地）

> 目标仓库：director-lab
>
> V5 相对 V4 的核心变化：**先做 V3 对账，砍掉已落地部分；跨 Project 资产复用方案定稿为「受控引用 + 版本钉死」，放弃原生共享引用；新增证据防伪确定性校验；状态枚举收敛，复用 V3 已落地枚举；Phase 6 拆为三个阶段。**
>
> 本计划不再重复描述 V3 已实现的用户剧本提交、三路分析、四类确认、并行门禁机制（见 §1 对账表），只规划增量：**系列公共资产库（身份/变体/提案/跨集复用）+ 证据防伪 + 审核体验**。

---

## 0. 给 Coding Agent 的最高优先级要求

V4 的全部业务纪律继续有效，以下几条在 V5 中特别强调或修订：

1. **先对账，再动手。** V3 已落地 V4 计划的绝大部分内容（§1）。实施任何任务前，先查 `docs/series/12-series-v3-implementation-report.md` 与现有代码，确认目标能力不存在再新建；禁止重复实现已有服务。
2. **禁止重复建系统。** 不新建第二套分析任务体系、第二套提案机制、第二套生产链路。资产提案复用知识提案的「提案表 + 乐观锁 + 幂等键 + 顺序守卫」模式（AG-97）；执行状态复用 Task/Job；生产复用 Project。
3. **状态枚举收敛。** 不引入 V4 §4.1 的全套新枚举；复用 V3 已落地的五套枚举 + Task 执行状态 + 服务端聚合派生（§5）。
4. **AI 不创作、不续写、不改写剧本**；所有提取结果只进提案，用户确认前不得写正式数据。
5. **不按名称自动合并**任何身份（角色/场景/道具/人物档案）；同名、别名、相似描述都只是匹配候选。
6. **证据必须可验证。** 所有提案携带的原文证据（quote）入库前必须通过确定性子串校验（§7），禁止 LLM 编造证据静默通过。
7. **生产状态不参与剧情/知识/资产门禁**；`SeriesAsset` 生命周期变更不得追溯替换已完成集的历史引用。
8. **单用户操作负担控制。** 高置信无歧义匹配默认进入批量确认；歧义项必须逐条人工处理。

---

## 1. V3 已完成范围对账（V5 不重做）

依据 `docs/series/12-series-v3-implementation-report.md`、`docs/DECISIONS.md` AG-95~AG-105 与代码实测（2026-12-14）：

| V4 计划内容 | V3 落地情况 | V5 处理 |
|---|---|---|
| 双 ScriptVersion 映射（source_kind / project_script_version_id / content_hash / 同事务同 hash） | 已实现（AG-95），`series_script_versions` 已含全部字段 | 不重做 |
| 三路分析（project_parse / narrative / knowledge）独立失败重试 | 已实现（AG-96），`analysis_orchestrator` + `series_analysis_executor` | 不重做 |
| 知识提案 + base_bible_version 乐观锁 + 前序集顺序守卫 + 幂等键 | 已实现（AG-97），`series_knowledge_proposals` 表 + `knowledge_commit_service` | 不重做 |
| 剧情确认前序集顺序门禁（不看生产状态） | 已实现（AG-98），`confirm_script` 已带守卫 | 不重做 |
| 连续性 provisional / needs_recheck + 独立重检端点 | 已实现（AG-103），`POST /episodes/{id}/continuity/recheck` | 不重做 |
| 前端由后端 recommended_action 驱动 | 已实现（AG-99） | 不重做 |
| 系列创建只填名称、提交剧本只要正文、单集工作区、系列资料页 | 已实现，`SeriesCreateView` / `EpisodeScriptSubmitView` / `EpisodeWorkspaceView` / `SeriesKnowledgeView` | 不重做 |
| 状态枚举（SCRIPT_ANALYSIS_STATUS / EPISODE_NARRATIVE_STATUS / EPISODE_KNOWLEDGE_STATUS / KNOWLEDGE_PROPOSAL_STATUS / continuity 扩展） | 已落地并锁定测试 | **V5 复用，禁止再发明** |
| 资产映射基础：sync / candidates / bind / unbind + production-progress | 已实现（AG-104），`asset_mapping_service` + 5 个端点 | **V5 在此基础上升级，见 §2** |
| `SeriesAsset` / `EpisodeAssetRef` 基础关联（登记引用、钉版本、同名不合并） | 已实现 | **V5 扩展字段，不换表** |

**V5 的真正增量（V4 第 9 章尚未落地的部分）：**

1. `SeriesAsset` 当前只有 `series_id / asset_id / first_episode_id`：无规范名、别名、生命周期、资产类型、默认视觉版本指针。
2. 无视觉变体体系（换装 / 昼夜 / 损坏等）。
3. 无结构化资产提案：现有 `resolve_candidates` 只做名称候选提示，没有六动作分类（reuse / add_variant / create_shared / keep_episode_local / unresolved / ignore）、置信度、证据、提案审核流。
4. 无跨 Project 复用机制：`bind_asset` 在注册表层可跨 Project 绑定，但生成链路（prompt_compiler 等十几处 `asset.project_id != project_id` 硬校验）会拒绝，实际不可用。
5. 无资产库版本乐观锁（asset_library_version）。
6. 无系列资产库页面 / 待审核资产页面 / 资产详情页。
7. 无归档、合并 + 重定向。
8. 提案证据无防伪校验（知识提案同样缺）。

---

## 2. V5 目标范围与非目标

### 2.1 目标

1. 系列公共资产身份注册表升级：规范名、别名、类型、生命周期、默认视觉版本。
2. 视觉变体体系：同一身份下的换装 / 年龄 / 形态 / 昼夜 / 天气 / 损坏变体。
3. 结构化资产匹配提案：六动作分类 + 置信度 + 原文证据 + 审核流（复用知识提案模式）。
4. 跨 Project 复用：受控引用 + 版本钉死 + 媒体去重（§4），生成链路零改造。
5. 资产库版本乐观锁与 provisional / stale 重算（复用 AG-103 重检模式）。
6. 系列资产库页面、待审核页、资产详情页。
7. 归档与合并（含重定向与审计）。
8. 证据防伪校验（资产提案与知识提案统一执行）。

### 2.2 非目标（V5 明确不做）

- 不重做用户剧本提交、三路分析、四类确认、并行门禁（V3 已交付）。
- 不建设跨系列的全局资产库（reuse_scope 恒为 series_shared）。
- 不扩展 character / scene / prop 之外的公共资产类型。
- 不支持非线性时间线 / 倒叙确认顺序（沿用 AG-98）。
- 不做 AI 自动合并、自动归档、自动变体创建。
- 不修改 `SeriesContinueView` 旧续写页（保留兼容，新流程不用）。
- 不新建 `EpisodeAssetUsage` 新表：扩展既有 `EpisodeAssetRef`（该表已钉版本、已有 purge 清理链路）。

---

## 3. 数据模型变更（全部增量、可迁移）

### 3.1 `series_assets` 扩展（不换表）

新增列：

| 列 | 类型 | 说明 |
|---|---|---|
| `asset_type` | String(16) | character / scene / prop；从关联 Asset 回填 |
| `canonical_name` | String(200) | 系列内规范名；从 Asset.name 回填 |
| `aliases` | JSON | 别名数组，默认 `[]` |
| `description` | Text | 系列级说明（可选） |
| `lifecycle_status` | String(16) | `active` / `archived` / `merged`，默认 `active`。**V5 只三态**，不引入 needs_review |
| `canonical_asset_id` | String(32) → asset.id | 当前默认视觉资产（可空） |
| `canonical_asset_version` | Integer | 默认视觉资产版本（可空，与上行成对） |
| `last_seen_episode_id` | String(32) | 最近使用集（可空） |
| `merged_into_id` | String(32) → series_assets.id | 合并重定向目标（可空） |
| `updated_at` | DateTime | |

约束：`UniqueConstraint(series_id, asset_type, canonical_name)` 仅对 `lifecycle_status='active'` 生效（SQLite 用部分索引）；`merged_into_id` 仅当 `lifecycle_status='merged'` 时非空。

**注意**：`series_assets` 现有 `UniqueConstraint(series_id, asset_id)` 保留——同一底层 Asset 在一个系列内只登记一次；但「同一身份」今后以 SeriesAsset 行为准，不再隐含等于单个 Asset（变体可指向不同 Project 的 Asset）。

### 3.2 新表 `series_asset_variants`

视觉变体语义记录，不存媒体本体。

| 列 | 说明 |
|---|---|
| `id` | 主键 |
| `series_asset_id` | → series_assets.id |
| `variant_type` | 受控枚举：`outfit` / `age` / `form` / `environment` / `condition` / `lighting` / `weather` |
| `name` / `description` | 变体名与说明（如「校服」「夜晚」「战损」） |
| `source_episode_id` / `source_script_version_id` | 来源集与剧本版本 |
| `project_asset_id` / `asset_version` | 实际视觉资产引用（钉版本） |
| `is_default` | 同 series_asset 下至多一个 default（应用层保证） |
| `lifecycle_status` | `active` / `archived`；变体归档不影响基础 SeriesAsset |
| `created_at` / `updated_at` | |

### 3.3 新表 `series_asset_proposals`

复用知识提案（AG-97）模式：乐观锁 + 幂等键 + 状态五态。

| 列 | 说明 |
|---|---|
| `id` | 主键 |
| `series_id` / `episode_id` | 归属 |
| `series_script_version_id` / `project_script_version_id` / `content_hash` | 输入版本三元组 |
| `base_asset_library_version` | Integer，提案生成时的资产库版本（乐观锁） |
| `candidate_type` | character / scene / prop |
| `candidate_name` / `candidate_payload` | 识别名与结构化候选（JSON） |
| `target_series_asset_id` | 匹配目标（可空） |
| `proposed_action` | 六枚举：`reuse_existing` / `add_variant` / `create_shared` / `keep_episode_local` / `unresolved` / `ignore` |
| `confidence` | `high` / `medium` / `low`，只用于排序与批量确认门槛 |
| `reason` | 匹配理由（确定性服务生成） |
| `evidence_refs` | JSON 数组，每条含 `quote` + 定位；**入库前过子串校验（§7）** |
| `status` | 五态：`proposed` / `confirmed` / `rejected` / `stale` / `superseded`（与 KNOWLEDGE_PROPOSAL_STATUS 同构） |
| `reviewed_by` / `reviewed_at` / `decision_payload` | 审核记录 |
| `idempotency_key` | `(episode_id, idempotency_key)` 唯一 |

### 3.4 `episode_asset_refs` 扩展（不换表）

新增列：`variant_id`（可空 → series_asset_variants.id）、`script_version_id`（可空）、`content_hash`（可空）。既有 `asset_id + asset_version + usage_type + source` 语义不变。

### 3.5 `series` 表新增 `asset_library_version`

Integer，默认 1。任何 SeriesAsset / Variant 的**确认性**变更（创建 / 归档 / 合并 / 默认版本切换 / 提案确认落库）在同一事务内 +1。与 `state_version`（剧情）、Bible 版本（知识）互不混用，三者独立。

### 3.6 迁移与回填

- 只增不删，Alembic 迁移带 downgrade，迁移前备份 SQLite。
- `series_assets.asset_type / canonical_name` 从关联 Asset 回填；`lifecycle_status='active'`；`aliases=[]`。
- 历史 `episode_asset_refs` 新列置 NULL，不伪造来源。
- 迁移往返测试（upgrade → downgrade → upgrade）逐列断言。

---

## 4. 跨 Project 复用方案（定稿：受控引用 + 版本钉死）

### 4.1 放弃方案选型的原因

V4 §9.5 方案 1（原生共享引用，多 Project 直接引用同一 Asset 行）经代码审计否决：

- `Asset.project_id` NOT NULL，且 `(project_id, asset_type, name, version)` 有数据库唯一约束；
- 项目归属硬校验遍布全链路：`prompt_compiler`、`asset_review`、`regen_tools`、`dependency_mark`、`agent_tool_impls`、`pipeline_tools` 等十几处 `asset.project_id != project_id` 拒绝。这些校验是刻意的防跨项目污染保护，放开的风险远大于收益。

### 4.2 定稿方案：本地引用行 + 快照文件

目标 Project 使用系列资产时，创建一条**本 Project 的本地 Asset 行**（满足全部现有归属校验，生成链路零改造），规则如下：

1. **版本钉死**：本地行记录 `source_asset_id` + `source_asset_version` + `source_content_hash`（存 `input_snapshot` JSON 内，复用现有字段，不加新列）。创建后**不跟随**源资产后续版本；源资产升级只通过既有 `version_drift` 机制报告，不自动迁移。
2. **媒体快照复制**：本地行的 `file_path` 指向**复制出的快照文件**（文件名带源版本与 hash，如 `{name}_v{src_version}_{hash8}.{ext}`），**不共享活文件路径**。原因：现有体系是单版本原地覆盖语义（如 `storyboard_{n}_img` 重生成直接覆盖文件），共享活路径会导致源集重生成静默改掉其他集正在用的图。
3. **媒体去重**：复制前按 `源 file_path + 文件大小 + 内容 hash` 检测目标存储中是否已有同内容快照；命中则直接复用已有快照路径，不重复写盘。禁止无记录复制。
4. **审核隔离**：本地引用行 `review_status=NULL` 重新走本集审核；审核本地行不影响源资产的审核状态，反之亦然。
5. **防误改**：本地引用行 `input_snapshot` 标记 `linked_from_series_asset`，前端资产页对该标记显示「系列引用」徽章；重新生成该类资产时必须显式确认「将脱离系列引用并生成独立资产」。
6. **删除/归档安全**：源 SeriesAsset 归档或源 Project 删除时，历史集的快照文件与本地引用行不受影响（物理文件归目标 Project 目录管理）。

### 4.3 创建时机

- 提案确认动作为 `reuse_existing` / `add_variant` 且目标 Project 尚无对应本地引用行时，由 `SeriesAssetService` 在同一确认事务内创建本地引用行 + `EpisodeAssetRef`（含 variant_id）。
- 同一目标 Project 重复确认同一 SeriesAsset 同一版本：幂等返回已有本地行，不重复创建。
- 本地引用行也是普通 Asset，自然进入现有分镜 refs 解析、资产生成、依赖影响分析链路。

---

## 5. 状态机收敛（复用 V3，不新增维度）

1. **不新增 episode 级 `asset_matching_status` 存储列。** 单集资产匹配状态由本集 `series_asset_proposals` 集合 + 关联 Task 服务端聚合派生：
   - 无提案且未生成 → `not_started`；
   - 匹配 Task queued/running → `running`（直接读 Task 状态，不复制）；
   - 存在 `proposed` 提案 → `review`；
   - 全部 `confirmed/rejected` → `confirmed`；
   - `content_hash` 或 `base_asset_library_version` 落后于当前 → `stale`；
   - Task failed → `failed`。
   聚合逻辑写在查询服务，不落库，避免新增腐化字段。
2. **提案状态五态**复用 KNOWLEDGE_PROPOSAL_STATUS 同构枚举；`proposed_action` 是动作不是状态，两字段分离。
3. **SeriesAsset 生命周期三态**：`active` / `archived` / `merged`。不引入 V4 §4.1.6 的 `needs_review`（有补充资料时直接生成新提案，资产本身保持 active）。
4. **变体生命周期两态**：`active` / `archived`。
5. 所有状态转换集中在 Service；API 只接受命令式动作（confirm / reject / recheck / archive / merge / confirm-batch）；非法转换 409/422；前端渲染后端返回的 `allowed_actions[]`（沿用 AG-99）。
6. 关键动作记录 `changed_by` / `changed_at` / `reason` / `idempotency_key`；沿用现有审计模式，不为单字段造历史表。

---

## 6. 资产匹配服务（确定性，非 LLM）

### 6.1 输入

- 本集 ParseVersion / 分析结果中的角色、场景、道具候选（名称 + 场次定位 + 原文证据）；来源读取逻辑复用现有 `resolve_candidates` 的 narrative 抽取（AG-100）。
- 当前系列 `lifecycle_status='active'` 的 SeriesAsset 清单（canonical_name / aliases / description / asset_type）+ 变体。
- 已确认 SeriesBible 人物/地点知识（仅辅助证据，不替代 ID）。
- 历史 `episode_asset_refs`（使用频次、最近使用集）。
- 输入版本：`series_script_version_id` / `content_hash` / `base_asset_library_version` / `base_bible_version_id`。

### 6.2 打分与分类（确定性规则，可单测）

按序短路，命中即定：

1. 规范名/别名精确匹配（归一化大小写、空白、全半角）→ `reuse_existing`，confidence=high。
2. 规范名匹配但本集出现新视觉描述（新服装/新环境状态/损坏等，来自分析结果结构化字段）→ `add_variant`，confidence=high/medium。
3. 别名命中或 Bible 人物身份辅助命中 → `reuse_existing`，confidence=medium。
4. 模糊相似（编辑距离/包含关系）或一名多目标 → `unresolved`，confidence=low，候选列表全部附上。
5. 无匹配且满足公共资产标准（身份独立 / 跨集复用概率 / 剧情重要性，见 §6.3）→ `create_shared`。
6. 无匹配且不满足公共资产标准 → `keep_episode_local`。

**禁止**：字符串相等之外的任何自动合并；低置信度静默关联；把「可能再次出现」当事实。

### 6.3 公共资产准入标准（服务内规则）

- **角色**：在 Bible 已确认人物档案中存在，或在本集有多于 N 场（默认 2）出场且有身份描述 → 建议 create_shared；一次性路人/未命名群演 → keep_episode_local。
- **场景**：有稳定地点身份（名称指向地点而非镜头构图）→ create_shared；纯镜头环境/一次性布景 → keep_episode_local。
- **道具**：有独特身份或持续剧情意义（被命名、被争夺、跨场跟随）→ create_shared；通用消耗品 → keep_episode_local。
- 判定只产出建议与理由；用户可在审核时改判任何一条。

### 6.4 触发时机

- 「分析本集」三路任务完成后，作为 AnalysisRun 的后置确定性阶段自动执行（同 Task 新增 stage，不新建 LLM 任务）。
- 前序集资产提案确认导致 `asset_library_version` 变化后：找出后续集 `status='proposed'` 且 `base_asset_library_version` 落后的提案 → 标 `stale` → 重算匹配（只重算提案，不重跑解析、不重建资产、不重做分镜，沿用 AG-103 模式）。
- 已进入生产或已完成集的历史 `episode_asset_refs` 不受重算影响。

---

## 7. 证据防伪校验（资产提案与知识提案统一）

1. 所有提案入库前，逐条校验 `evidence_refs[].quote`：归一化空白后必须是其引用 `series_script_version.content` 的**子串**（或携带的字符区间命中）。
2. 校验失败的证据条目：丢弃该条 quote，`confidence` 降一级（low 不再降），并在提案 `reason` 中追加「证据校验未通过」标记；**不得静默通过，也不得整单拒绝**（其他有效证据仍可用）。
3. 无任何有效证据的 `reuse_existing` / `add_variant` 提案强制降为 `unresolved`。
4. 该校验为纯确定性函数，资产提案与知识提案共用同一实现；知识提案链路（V3 已上线）在本次补齐该校验并回归。

---

## 8. API 契约（在 series_v3 基础上增量扩展）

路径风格沿用 `backend/app/api/v1/series_v3.py`；以下为新语义清单，不要求机械照搬路径。

### 8.1 提案与匹配

- `GET /api/episodes/{episode_id}/asset-proposals`：本集提案列表（含动作、目标、置信度、理由、证据、状态、base_asset_library_version、allowed_actions）。**替代前端对现有 `/assets/candidates` 的消费**（旧端点保留兼容，内部改走提案数据）。
- `POST /api/episodes/{episode_id}/asset-proposals/{proposal_id}/confirm`：确认单条。携带 `expected_asset_library_version` + `content_hash` + `idempotency_key` + 可选 `decision_payload`（改选目标 / 改为单集临时 / 变体信息）。服务端校验版本、归属、幂等；确认动作按 §4.3 落库。
- `POST /api/episodes/{episode_id}/asset-proposals/{proposal_id}/reject`：拒绝并保留理由。
- `POST /api/episodes/{episode_id}/asset-proposals/confirm-batch`：批量确认。**白名单限制**：仅接受 `confidence=high` 且目标唯一无歧义的 `reuse_existing` / `keep_episode_local`；`unresolved` / `add_variant` / `create_shared` 含歧义项必须逐条。返回逐项成功/失败明细（沿用现有批量接口纪律）。
- `POST /api/episodes/{episode_id}/asset-proposals/recheck`：资产库版本更新后重算本集 stale 提案。

### 8.2 资产库

- `GET /api/series/{series_id}/assets`：分页 + 筛选（asset_type / 搜索 / 首现集 / 最近使用集 / lifecycle / 是否有图）。只统计已确认资产，提案不计入。
- `GET /api/series/{series_id}/assets/{asset_id}`：身份 + 别名 + 变体 + 默认视觉版本 + 出场记录 + 关联 Bible 人物（如有）。
- `GET /api/series/{series_id}/assets/{asset_id}/usages`：跨集使用记录（来自 episode_asset_refs + variant）。
- `GET /api/series/{series_id}/assets/review-summary`：待审核提案数按动作分组。
- `POST /api/series/{series_id}/assets/{asset_id}/archive`：归档；历史引用保留可解析。
- `POST /api/series/{series_id}/assets/merge`：用户显式合并。携带 source/target ID + `expected_asset_library_version` + 幂等键；先返回影响预览（受影响集数与引用数），确认后执行：source 标 `merged` + `merged_into_id`、引用重定向、审计记录；**旧 ID 永久可解析，不物理删除**。不提供任何 AI 自动 merge 入口。

### 8.3 工作台摘要扩展

`GET /api/series/{series_id}/workspace-summary` 增加 `shared_asset_counts`（characters / scenes / props / pending_proposals）与 `asset_library_version`；全部为真实查询；提案数不冒充已确认数。

### 8.4 错误与并发

- 版本不一致 → 409 `asset_library_version_conflict`；目标已归档/合并 → 409/422 + 重定向信息；content_hash 不匹配 → 409 `script_version_changed`。
- 四类确认（Project 解析 / 资产映射 / 剧情 / 知识）继续各自独立；任一失败不回滚其他（V3 已守此纪律）。

---

## 9. 前端页面

沿用 DESIGN.md / global.css / tokens.ts，不建第二套设计系统；遵守 check:colors / breakpoints / contrast 严格检查（存量失败项不属本次范围，新增代码必须过检）。

### 9.1 系列公共资产库页 `/series/:id/assets`

- 顶部：系列名 + 说明「确认后的角色、场景和道具可供本系列各集复用」。
- 一级分类 Tab：角色 / 场景 / 道具 + 「待审核(N)」入口（N 为真实提案数）。
- 筛选：名称/别名、首现集、最近使用集、是否有参考图。
- 卡片：主图（无图用统一空占位，不放假图）、规范名、类型、首现集、使用集数、变体数、lifecycle 状态。
- 空状态：「公共资产会随着剧集逐步积累」+ 返回本集审核入口；不提示手动补齐。

### 9.2 资产详情页 `/series/:id/assets/:assetId`

- 稳定身份：规范名、别名、类型、说明、lifecycle。
- 视觉变体列表：类型、名称、来源集、缩略图、是否默认。
- 出场记录：集数、使用版本、变体（链接回本集工作区）。
- 剧情状态只展示摘要链接，跳剧情连续性页；不把伤势/持有物写进资产身份。
- 操作：归档、编辑系列说明、设为默认变体；合并入口在列表页（需选两个资产出影响预览）。「生成/补充参考图」跳转既有 Project 资产工作流，不另造生成 API。

### 9.3 待审核页 `/series/:id/assets/review`（或资产库页 Tab）

- 按 proposed_action 分组：建议复用 / 新增公共资产 / 新增变体 / 单集临时 / 待确认。
- 每条：识别名、匹配目标、理由、置信度、原文证据（quote 高亮定位）、首现/再现信息。
- 操作：确认 / 改选目标 / 改判单集临时 / 标记不同实体 / 拒绝。
- 顶部「批量确认安全项」按钮：只覆盖 §8.1 白名单；歧义项必须逐条。

### 9.4 单集工作区「资产匹配」Tab 升级

- 数据源从 `/assets/candidates` 切换为 `/asset-proposals`。
- 展示匹配状态聚合徽标（服务端派生）、stale 提示与重算按钮。
- 与现有「分析结果 / 剧情连续性 / 系列知识」Tab 并列，不堆叠长页。

### 9.5 通用

- 状态双通道（颜色 + 文案），复用 StatusTag / EmptyState。
- 不展示 task_id / content_hash / asset ID 等工程数据（折叠进「技术详情」）。
- 断点只用 1100 / 768 / 480；无横向溢出；长文本可折行。

---

## 10. 门禁与重检规则（增量部分）

1. 资产提案的正式确认要求 `expected_asset_library_version` 一致 + 剧本 hash 一致 + 目标资产 active。
2. 前序集资产提案未确认时：后续集可正常提交剧本、跑三路分析、生成本集提案；提案照常可审核，但确认时若依赖的 `base_asset_library_version` 已落后则 409 要求 recheck——**不阻断分析，只约束确认顺序**。
3. 前序资产确认后：只重算受影响提案（§6.4），不重跑 Project 解析、不重建资产、不重做分镜。
4. 已进入生产的集：历史 `episode_asset_refs` 与本地引用行不受后续匹配套餐/变体/默认版本变更影响。
5. 资产维度的全部规则与剧情（state_version）、知识（bible 版本）门禁互相独立；任一维度的确认不冒充其他维度。

---

## 11. 分阶段实施计划

### Phase A：对账与契约冻结

1. 逐条核实 §1 对账表与现状代码（模型字段、端点、前端页面、测试），输出差异清单。
2. 冻结 §3 数据模型、§4 复用方案、§6 匹配规则、§8 API 契约；在 DECISIONS.md 登记新决策编号。
3. 验收：迁移草案 + 契约文档评审通过；不改动任何业务代码。

### Phase B：资产身份升级 + 提案主链路（原 6a）

1. Alembic 迁移：§3.1 / §3.3 / §3.4 / §3.5 + 回填。
2. `SeriesAssetService`：身份 CRUD、asset_library_version 维护、本地引用行创建（§4）。
3. 资产匹配服务（§6）+ 证据防伪校验（§7，知识提案链路同步补齐）。
4. 提案 API（§8.1）+ workspace-summary 扩展（§8.3）。
5. 前端：单集工作区「资产匹配」Tab 升级 + 待审核页最小版（§9.3 / §9.4）。
6. 验收（真实数据跑通）：
   - 第 1 集陆羽确认为公共角色后，第 2 集「陆羽」提案命中同一 SeriesAsset，`reuse_existing` 确认后目标 Project 出现本地引用行且可直接用于分镜生成；
   - 一次性水杯判为 `keep_episode_local`，不进公共库；
   - 同名不同人 → `unresolved`，用户标记「不同实体」后生成两个身份；
   - 版本落后确认返回 409，recheck 后恢复；
   - 证据 quote 被篡改时入库前被拦截降级。

### Phase C：变体体系 + 资产库页面（原 6b）

1. `series_asset_variants` 表 + 变体登记/默认切换/归档服务。
2. `add_variant` 提案确认流（换装 / 昼夜 / 损坏场景）。
3. 资产库页（§9.1）与详情页（§9.2）、出场记录。
4. 验收：
   - 第 2 集陆羽换装 → 同一身份下新增 outfit 变体，不新建身份、不覆盖旧图；
   - 学校教室白天/夜晚 → 同一地点身份两个 environment 变体；
   - 变体归档不影响基础身份与历史引用；
   - 默认变体切换不追溯替换已完成集的引用。

### Phase D：生命周期 + 合并（原 6c）

1. 归档（§8.2）与历史引用可解析保障。
2. 合并 + 重定向 + 影响预览 + 审计。
3. 媒体快照去重效率验证（同文件不重复写盘）。
4. 验收：
   - 合并两个身份后旧 ID 可解析、历史 usages 完整、审计可查；
   - 归档资产不参与新匹配但历史集可打开；
   - 同一源资产被 3 集复用时磁盘只有 1 份快照文件。

### Phase E：回归与 E2E

1. 后端全量 pytest + 系列专项；迁移往返。
2. 前端 vue-tsc / build / 单测；colors / breakpoints / contrast 严格检查（新增代码）。
3. 多视口（1440 / 1100 / 768 / 480 / 390）Playwright 验证资产库、详情、审核、工作区四页。
4. 3 集真实剧本端到端：提交 → 分析 → 提案审核 → 跨集复用 → 变体 → 归档/合并。
5. 状态机测试：合法/非法转换、幂等重复、并发 409、stale 重算、批量确认白名单。

---

## 12. 验收矩阵（增量部分）

| 场景 | 前端表现 | 后端必须保证 |
|---|---|---|
| 第 2 集出现已确认角色 | 提案显示复用目标与证据 | 命中同一 SeriesAsset ID，不按名称静默合并 |
| 确认复用 | 目标 Project 出现可用资产 | 本地引用行版本钉死 + 快照文件，不跟随源覆盖 |
| 角色换装 | 提示新增变体 | 同身份下新变体，旧视觉版本保留 |
| 一次性道具 | 建议单集临时 | 不创建 SeriesAsset |
| 同名不同人 | 待确认 + 多候选 | 保持 unresolved，不自动合并 |
| 前序资产未确认 | 本集提案可生成可审核 | 确认受版本约束，分析不被阻断 |
| 前序资产确认后 | 提示受影响提案重算 | 只重算提案，不重跑解析/分镜 |
| 资产库版本落后确认 | 提示刷新 | 409 asset_library_version_conflict |
| 批量确认 | 只覆盖高置信无歧义项 | 白名单外逐条拒绝，返回逐项明细 |
| 证据造假 | 提案标注证据未通过 | quote 子串校验失败即降级，不静默通过 |
| 合并身份 | 影响预览 + 审计 | 旧 ID 重定向可解析，历史引用不丢 |
| 归档资产 | 不再推荐 | 历史集引用与文件可正常打开 |
| 生产中的集 | 继续用原确认版本 | 匹配重算/默认变更不追溯替换 |

---

## 13. 交付纪律

沿用 V4 §15 全部纪律，补充：

1. 每个 Phase 交付：修改文件清单、API 样例、迁移说明、实际执行命令与结果；不允许编造通过。
2. 发现本计划与代码不一致：先查代码与测试，记录差异，选最小改动方案，在 DECISIONS.md 登记。
3. 禁止为跑通 UI 绕过版本锁/归属校验/证据校验。
4. 禁止把 SeriesAsset 当叙事人物档案、把 EpisodeAssetRef 当剧情状态、把 Project Asset ID 当人物身份 ID——三层边界维持 V4 §9.9 定义。

## V5 完成定义（DoD，增量）

1. 系列资产库有真实身份数据（规范名/别名/生命周期），页面计数全部来自已确认记录。
2. 每集资产候选以提案形式审核，六动作全覆盖，证据可回溯到剧本原文且通过防伪校验。
3. 跨 Project 复用通过本地引用行落地：生成链路零改造、版本钉死、媒体去重、历史集不被覆盖。
4. 变体体系覆盖角色换装、场景昼夜/天气、道具损坏三类典型场景。
5. 归档与合并带审计与重定向，旧引用永久可解析。
6. 资产库版本乐观锁与 stale 重算生效，与剧情/知识门禁互不干扰。
7. 全部新增代码通过严格 lint/类型/测试与多视口 E2E。
