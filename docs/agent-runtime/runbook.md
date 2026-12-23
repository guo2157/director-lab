# Agent Runtime 运维与排障 Runbook（Phase F F8）

适用版本：Phase F（含 F8）。覆盖 Agent Runtime 的开关、预算默认值、常见卡点排查、
`agent_doctor` 安全修复、F0 trace 全链路查询与心跳检查。

> 原则：先只读定位，再按最小动作处理；不要直接手改 SQLite、审批状态、审核状态或
> `runtime_settings.json`。`agent_doctor --fix` 只做本文列明的安全修复，不改业务数据。

## 1. 快速入口

### 1.1 先体检（默认只读）

源码/开发环境（在 `backend/` 下）：

```powershell
python scripts/agent_doctor.py
python scripts/agent_doctor.py --hours 6 --json
```

打包 exe（当前源码构建的 `DirectorLab.exe`）：

```powershell
& "C:\path\to\DirectorLab.exe" --agent-doctor
& "C:\path\to\DirectorLab.exe" --agent-doctor --hours 6 --json
```

- 默认只读：只列出超过阈值（默认 6 小时）没有进展、且仍处于非终态
  （`active` / `paused`，不含 `completed` / `failed` / `cancelled` / `superseded`）的 Goal，
  以及每项的可能原因，**不写库、不写执行日志**。
- exe 模式下报告同时写入 `%APPDATA%\DirectorLab\logs\agent_doctor.log`
  （追加写入，带时间分隔）。exe 不会启动 Web 服务。
- 退出码：正常完成返回 0（有卡点也返回 0），参数/执行错误返回 1 或 2。
- 打包说明：`directorlab.spec` 通过 `collect_submodules("app")` 收集 `app`；
  doctor 核心在 `app/services/agent_doctor.py`，由 `app/desktop.py` 的
  `--agent-doctor` 入口调用，因此无需修改 spec 或把 `scripts/` 打进 exe。
  但旧版 exe 不包含该参数，需用当前源码重新构建后才能使用 exe 入口；源码环境可直接用
  `scripts/agent_doctor.py`。

### 1.2 安全修复

```powershell
python scripts/agent_doctor.py --fix
# 或
& "C:\path\to\DirectorLab.exe" --agent-doctor --fix
```

`--fix` 只执行以下动作，并逐项写入 `agent_execution_log`
（`trigger="manual"`、`tool_name="agent_doctor"`、`status="doctor_fix"`）：

1. 给 Job 已到终态（`succeeded` / `failed` / `cancelled` / `lost`）但仍停在
   `waiting_job` 且无恢复标记的步骤补 `resume_requested_at` / `resume_reason="sweep"`；
2. 给审批已裁决（非 `pending`）但仍停在 `waiting_approval` 且无恢复标记的步骤补
   `resume_requested_at` / `resume_reason="sweep"`；
3. 给审核已处理（全部通过，或出现驳回/过期）但仍停在 `waiting_approval` 的
   `review_gate` 步骤补 `resume_requested_at` / `resume_reason="review_changed"`；
4. 回收超时的 `running` 步骤（复用 Phase A/B 的 `reclaim_stale_steps`，阈值与 Worker
   sweep 一致：`max(步骤 timeout_seconds 或 1800, 1) × 2` 秒；未达该步骤重试上限时回到
   `pending` 并将 `retry_count + 1`，达到上限时按回收器原规则标 `failed`、`error_code="lock_timeout"`）；
5. 释放已过期的 `agent_goal.locked_until`（当前时间已超过锁过期时刻）。

`--fix` **不会**：调用 `tick` 推进目标、把步骤直接改成成功、改 Job 状态、改
`AgentConfirmation` 审批状态、改资产/分镜审核状态、删除数据（步骤失败仅可能来自上述
回收器的重试上限规则）。补完恢复标记后，由正常运行的
Worker `agent-resume` 线程（或下一次 sweep）认领推进；若 Worker 未运行，先恢复 Worker。

## 2. 开关与默认值一览

修改 `.env` 或环境变量后需重启后端/Worker 才生效；不要改
`backend/data/runtime_settings.json`。

### 2.1 运行开关

| 配置 | 默认值 | 作用 | 关闭/开启的影响 |
|---|---|---|---|
| `DLAB_AGENT_RUNTIME_CHAT_ENABLED` (`agent_runtime_chat_enabled`) | `false` | `/chat` 是否走 Agent Runtime 主链路（建 Goal / Plan / 执行日志） | `false`：沿用旧对话逻辑，不创建 Goal、不产生 Runtime trace；不会取消已有 Goal。`true`：新对话进入 Runtime。验收/生产按需开启。 |
| `DLAB_AGENT_RESUME_ENABLED` (`agent_resume_enabled`) | `true` | Worker 是否启动 `agent-resume` 线程（消费恢复标记、兜底 sweep） | `false`：步骤不会自动恢复，`agent_resume` 心跳停止更新；适合排障时临时停自动推进，但卡住步骤会一直等待。恢复后重启 Worker。 |
| `DLAB_AGENT_LOOP_DEBUG_ENABLED` (`agent_loop_debug_enabled`) | `false` | 是否开放调试接口 `POST /api/agent/loop/run` | `false`：接口返回 404；`true`：仅用于调试，前端不暴露；不影响正常 `/chat` 与 Worker。 |
| `DLAB_AGENT_PENDING_UNIFIED` (`agent_pending_unified`) | `true` | 挂起事项（视频工作流/音乐阶段）统一仲裁（过期、非答复放行、取消等） | `false`：退回旧路径逻辑；排障时先确认是否被临时关闭。 |
| `DLAB_AGENT_CHAT_PIPELINE_V2` (`agent_chat_pipeline_v2`) | `true` | 历史开关，仅作审计/兼容记录；v1 实现已删除，`/chat` 固定走 v2 | 改成 `false` 不会回退旧实现，排障时不要靠它“关掉 v2”。 |

### 2.2 人工审核开关

| 配置/位置 | 默认值 | 作用与关闭影响 |
|---|---|---|
| `DLAB_REVIEW_POLICY_NEW_PROJECT_DEFAULT` (`review_policy_new_project_default`) | `true` | 新建正式项目时写入 `project.settings["review_policy"]` 的初始值。只影响以后新建的项目。 |
| `project.settings["review_policy"]` 的 `asset_review` / `keyframe_review` | 存量项目**无此键时两项均视为关闭**；草稿项目固定关闭 | 项目级审核门禁。关闭时审核门禁不阻断生成，审核状态字段保留但不决定流转；开启时未审核通过的资产/分镜图会进入 `waiting_approval` 等审核。开启已有项目可先调 `GET/PUT /api/projects/{project_id}/review-policy`（PUT 从关到开需 `confirm=true`，先看影响数量）。 |
| `DLAB_REVIEW_MAX_ROUNDS` (`review_max_rounds`) | `3` | 同一实体最多自动重做的驳回轮数；超过后不再自动重做，交人工处理。 |
| `DLAB_SERIES_KNOWLEDGE_AUTO_CONFIRM` / `DLAB_SERIES_NARRATIVE_AUTO_CONFIRM` | `true` / `true` | 连续集世界观/人物、剧情分析完成后是否自动确认入账；关闭则停在待审核，由用户确认。 |

### 2.3 预算与运行阈值默认值

目标级预算账本位于 `agent_goal.constraints["budget_usage"]`，上限优先级：
`constraints["budget_limits"]`（接口/对话调整）> GoalSpec.budget > 以下 settings 默认值。
可通过 `POST /api/agent/goals/{goal_id}/budget` 调整（只允许提高，或不低于当前已用量）。

| 配置 | 默认值 | 说明 |
|---|---|---|
| `DLAB_AGENT_GOAL_MAX_JOBS` (`agent_goal_max_jobs`) | `200` | 目标内新建生成任务数上限（按 Job 去重计数）。 |
| `DLAB_AGENT_GOAL_MAX_LLM_CALLS` (`agent_goal_max_llm_calls`) | `50` | 目标解析 LLM 调用次数上限。 |
| `DLAB_AGENT_GOAL_MAX_WALL_SECONDS` (`agent_goal_max_wall_seconds`) | `86400`（24 小时） | 目标运行墙钟时长上限。 |
| `DLAB_AGENT_GOAL_MAX_STEPS` (`agent_goal_max_steps`) | `500` | 目标已执行步骤数上限。 |
| `max_llm_tokens`（可选预算项） | 不限制 | `llm_accounting.check_llm_budget(..., max_llm_tokens=None)` 默认不按 token 上限拦截；调用方显式传入时才生效。 |
| `DLAB_AGENT_MAX_STEPS_PER_TICK` | `10` | 单次 tick 最多推进步骤数。 |
| `DLAB_AGENT_TICK_TIMEOUT_SECONDS` | `60` | 单次 tick 墙钟上限（秒）。 |
| `DLAB_AGENT_CHAT_TOTAL_BUDGET_SECONDS` | `150` | 单次 `/chat` 总时间预算（秒）；必须小于前端超时，避免前端先超时而触发重复提交。 |
| `DLAB_AGENT_MAX_BATCH_STEPS` | `30` | 模板计划单批最多步骤数。 |
| `DLAB_AGENT_PENDING_TTL_HOURS` | `24` | 挂起事项有效期（小时）；审核确认卡同样沿用 24 小时。 |
| `DLAB_WORKER_HEARTBEAT_STALE_SECONDS` | `120` | 心跳过期判定阈值（秒），供 health/doctor 判断线程是否存活。 |
| 步骤超时（`EXECUTION_LOCK_TIMEOUT_SECONDS`） | `1800` | 步骤未显式设置 `timeout_seconds` 时的基准；`reclaim_stale_steps` 回收阈值为其 ×2（即 3600 秒）。 |
| Goal 锁 TTL（`GOAL_LOCK_TTL_SECONDS`） | `300` | 单次 tick 持有 `agent_goal.locked_until` 的时长；崩溃残留的过期锁由 doctor `--fix` 释放。 |

预算超限时 Runtime 会把目标停在 `waiting_user`，步骤 `error_code="budget_exceeded"`，
并给出「提高上限后继续 / 到此为止」；提高上限后由接口自动解除等待态并推进一次。

## 3. 心跳与健康检查

Worker 与 `agent-resume` 共用 `<data_dir>/worker_heartbeat` 文件，内容为 JSON：

```json
{"worker": 1766380000.0, "agent_resume": 1766380001.2}
```

- 值均为 epoch 秒；`worker` 由 Worker 主循环写入，`agent_resume` 由 `agent-resume`
  线程每轮循环顶部写入。写入采用临时文件 + `os.replace` 原子替换。
- 兼容旧版纯数字时间戳文件：读取时视为 `{"worker": <旧值>}`；旧文件在 Worker 写入后
  自动升级为 JSON。旧版本不会写 `agent_resume`，此时 doctor 会提示
  `agent_resume_not_running`，先确认 Worker 是否为当前版本。
- `GET /api/health` 返回 `worker_last_beat`（仍保留）与 `agent_resume_last_beat`；
  缺失为 `null`。心跳文件只存时间戳，不含敏感信息。
- 心跳只表示线程在跑，不代表队列健康；卡点仍以 `agent_doctor` 与 trace 为准。

## 4. 用 F0 trace 查看完整链路

接口：`GET /api/agent/goals/{goal_id}/trace?limit=100`

- `limit` 范围 `1..500`，默认 `100`；按 `started_at` 倒序返回。
- 返回 `{goal_id, count, limit, logs}`。每条日志含：
  `trigger`、`plan_id`、`step_id`、`tool_name`、`job_id`、`confirmation_id`、
  `message_id`、`status`、`error_code`/`error_message`、`input`/`output`、
  `started_at`/`completed_at`/`duration_ms`、`llm_prompt_tokens`/`llm_completion_tokens`。
- 返回前已脱敏；不要绕过接口直接查库导出原始入参。
- `trigger` 取值：`chat`（对话主链路）、`worker_resume`（resume 线程处理恢复标记）、
  `worker_sweep`（sweep / 崩溃重试）、`debug`（调试接口）、`manual`（人工/`agent_doctor` 修复）。
  doctor 写入的 `manual` 日志 `tool_name="agent_doctor"`，`input.action` 为具体动作：
  `mark_job_resume` / `mark_approval_resume` / `mark_review_resume` /
  `reclaim_stale_step` / `reclaim_failed` / `release_expired_lock`。

获取 Goal ID：

```powershell
$base = "http://127.0.0.1:8765"   # exe 默认；开发环境按实际端口
Invoke-RestMethod "$base/api/agent/<session_id>/goals?page=1&page_size=20"
# 或直接看 agent_doctor 输出的 Goal ID
```

查询 trace：

```powershell
Invoke-RestMethod "$base/api/agent/goals/<goal_id>/trace?limit=100" |
  ConvertTo-Json -Depth 8
```

排查顺序：先用 `logs[].trigger` 看最后是谁推进（`chat` 是否建了步骤、Worker 是否
处理过恢复标记、是否只有 `manual` 修复记录）；再看目标步骤关联的 `job_id` /
`confirmation_id`，对照 Job、审批、审核的当前状态；最后用 doctor 的只读结论交叉验证。
输入/输出已脱敏，但仍按内部运维资料保管。

## 5. 常见问题排查

### 5.1 卡在 `waiting_job`

**现象**：步骤长期 `waiting_job`，目标无新执行日志，用户看到任务未结束。

**检查什么**：
1. `python scripts/agent_doctor.py`（或 exe）：看原因码：
   - `job_terminal_step_waiting`：Job 已终态但步骤缺恢复标记（可修复）；
   - `job_not_terminal`：Job 仍在 queued/running，属正常等待，查 Job 自身执行情况；
   - `job_missing`：步骤关联的 Job 不存在，需人工核查；
   - `resume_marked_not_processed`：标记已打但 Worker 未认领，查 Worker/resume 心跳。
2. trace 查该步骤最近一次工具调用是否成功、`job_id` 是否存在；在任务/工作台查 Job 状态。
3. health 看 `worker_last_beat`、`agent_resume_last_beat` 是否在 120 秒内。

**怎么处理**：
- Job 仍在运行：等待或按任务系统常规方式处理 Job，不要重复触发同一步骤。
- Job 已终态且无恢复标记：运行 `agent_doctor.py --fix`，随后确认 Worker 在线；
  trace 应出现 `trigger="worker_resume"` 的后续日志。
- `job_missing` 或步骤状态与实际明显不符：保留现场，走人工排查/必要的步骤重试接口，不使用 doctor 强改。

### 5.2 卡在 `waiting_approval`

**现象**：步骤停在 `waiting_approval`，对话不再推进。

**检查什么**：
1. doctor 原因码：
   - `waiting_approval_pending` / `waiting_review_pending`：仍在等人工，属正常挂起；
   - `approval_resolved_step_waiting`：审批已批准/拒绝但步骤无恢复标记（可修复）；
   - `review_resolved_step_waiting`：`review_gate` 的资产/分镜审核已通过或已驳回/过期，
     但步骤无恢复标记（可修复）；
   - `resume_marked_not_processed`：标记已打，Worker 未处理；
   - `approval_missing` / `waiting_approval_unknown`：数据异常，需人工排查。
2. 用 `confirmation_id` 查询审批记录/审核状态：审批是否真的已裁决；审核目标资产是否
   `validity="current"`、`review_status` 是否已 `approved`/`rejected`。
3. 确认项目审核策略（`GET /api/projects/{project_id}/review-policy`）与 `waiting_user` 是否因
   其他原因等待。

**怎么处理**：
- 待人工审批/审核：引导用户在界面完成审批或审核，不要绕过状态直接改库。
- 已裁决/已审核但无标记：`agent_doctor.py --fix` 只补恢复标记，不改审批与审核状态，
  随后 Worker 推进；若推进后状态不符预期，查 trace 中 verifier 的结果。
- 审批卡片过期/挂起事项过期：按界面提示重新发起或按新请求处理；审核过期（资产已不是
  current）由 `review_gate` 流转失败/重规划，不要手工把过期资产改成 approved。

### 5.3 重复生成

**现象**：同一需求出现两个 Job / 重复出图 / 同一工具被调用两次。

**检查什么**：
1. trace 看是否存在两条相同工具、相近时间的执行日志，`trigger` 分别是什么
   （`chat` / `worker_resume` / `worker_sweep` / `manual`）。
2. doctor 看是否有 `step_running_timeout`、`goal_lock_expired`、`resume_marked_not_processed`、
   `crashed_tick`；超时步骤被回收后会重新执行，因此要求生成工具自身幂等。
3. 查看 Job 参数与 `agent_goal.constraints["budget_usage"].jobs_created` 是否异常增长；
   正常 `run_generate` 幂等、审批入参指纹幂等；检查是否存在前端超时重试或用户重复点击。
4. 检查 `agent_chat_total_budget_seconds` 是否小于前端超时（默认 150 秒），避免前端先超时
   而后端仍在执行导致重试。

**怎么处理**：
- 已多出的 Job：用任务取消/工作台取消入口取消冗余 Job，保留正确的一条；不要直接删库。
- 若是 `step_running_timeout` 引发：确认超时阈值是否过短（步骤 `timeout_seconds`），
  修复后观察 trace；必要时对生成类工具补幂等保护，但属于代码变更，不在运维时直接改。
- 若是恢复标记重复/卡住：先 `--fix` 让标记被正常消费，避免同一标记长期残留反复触发。

### 5.4 预算超限

**现象**：目标停在 `waiting_user`，步骤 `error_code="budget_exceeded"`，回复提示预算已用尽。

**检查什么**：
1. `GET /api/agent/goals/{goal_id}` 或 trace 查看 `constraints["budget_usage"]` 与有效上限；
   doctor 会给出 `budget_exceeded`。
2. 对照第 2.3 节四项默认值（jobs 200 / llm_calls 50 / wall_seconds 86400 / steps 500），
   以及是否通过 `budget_limits` 或 GoalSpec 设置过更低上限。
3. 区分正常超限与重复生成导致的 jobs/steps 异常增长。

**怎么处理**：
- 用户确认要继续：调用 `POST /api/agent/goals/{goal_id}/budget` 提高对应上限
  （字段 `max_jobs` / `max_llm_calls` / `max_wall_seconds` / `max_steps`），接口会解除
  因预算停下的步骤并推进一次。
- 用户选择结束：取消或按正常终态结束目标，不要用 doctor 处理预算。
- 若上限被误设过低或用量异常，先查 trace 确认用量来源，再决定是否调高上限。

### 5.5 审核过期

**现象**：`review_gate` 或审核卡长时间无进展；资产/分镜图被判过期、驳回或 `revision_required`
但步骤仍停在 `waiting_approval`。

**检查什么**：
1. doctor：`review_resolved_step_waiting`（可修复）或 `waiting_review_pending`（仍待审）。
2. 该步骤 `args["review_targets"]` 对应资产的 `validity` / `review_status`：
   - 资产已被新版本替换（`validity != "current"`）视为 `expired`；
   - 审核裁决为 `rejected` / `revision_required` / 全部 `approved` 时应恢复流转。
3. 挂起事项是否超过 `agent_pending_ttl_hours`（默认 24 小时）；过期后由统一挂起逻辑按
   过期处理，不沿用旧结论。

**怎么处理**：
- 无恢复标记：`agent_doctor.py --fix` 补 `resume_reason="review_changed"`，不改审核状态；
  由 Worker 继续执行/replan。
- 需要重新审核：从界面按当前版本重新提交审核；不要将过期资产手工改回 current。
- 确认是审核策略/流程问题而非卡死时，按审核面板正常操作，不使用 doctor。

### 5.6 Worker 重启后未继续

**现象**：Worker 重启（或打包 exe 重启）后，原本等待中的步骤没有恢复。

**检查什么**：
1. `GET /api/health`：`worker` 是否为 `ok`，`worker_last_beat`、`agent_resume_last_beat`
   是否新鲜（阈值 120 秒）；`agent_resume_last_beat` 为 `null` 说明 resume 线程未写心跳
   （未启动、旧版本或启动失败）。
2. 配置：`DLAB_AGENT_RESUME_ENABLED` 是否被设为 `false`；`DLAB_AGENT_RUNTIME_CHAT_ENABLED`
   是否影响该环境。
3. `agent_doctor.py`：看是否有 `agent_resume_not_running`、`resume_marked_not_processed`、
   `job_terminal_step_waiting` 等。
4. Worker 日志中搜索 `agent_resume`、`sweep`、异常栈；确认重启前是否留下过期 Goal 锁
   （doctor 原因 `goal_lock_expired`）。

**怎么处理**：
- 先确认 Worker 进程本身存活且心跳新鲜；必要时重启 Worker（本 runbook 不要求也不能
  重启线上服务，按现场流程执行）。
- 恢复 Worker 后运行 `agent_doctor.py` 只读确认；若只有缺标记/超时 running/过期锁，
  再运行 `--fix`，由 resume 线程认领。
- 若 `agent_resume` 心跳持续缺失：检查开关、Worker 版本和启动日志，不要只反复 `--fix`。
- 恢复后复跑 doctor：可修复项应归零；trace 应出现新的 `worker_resume` 或 `worker_sweep`
  记录，目标继续推进。

## 6. 修复后的验收与回滚边界

- 修复后复跑：`python scripts/agent_doctor.py`（只读）应不再报告可自动修复项；
  仍提示 `resume_marked_not_processed` / `agent_resume_not_running` 时，问题在 Worker
  未消费或未运行，而不是缺标记。
- 用 trace 核对 `manual` 日志与后续 `worker_resume` / `worker_sweep` 日志的先后关系。
- doctor 无破坏性回滚需求：它只增补恢复标记、回收超时 running 步骤、清空已过期的
  `locked_until`；不触碰 Job、审批、审核、产物等业务数据。若对某次修复有疑问，
  保留 `agent_doctor.log`、health 输出与 trace 结果交人工复核。
- doctor 不使用 LLM、不联网、不读取 `.env` 秘密值、不写 `runtime_settings.json`；
  执行日志入参只含 Goal/Plan/Step/Job/Confirmation 标识与动作，不含提示词或产物内容。
