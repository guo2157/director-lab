# 更新日志（CHANGELOG）

本文件记录 Director-Lab 的用户可见变化。版本号遵循 `v主.次.补丁`（`MAJOR.MINOR.PATCH`）。
仓库此前没有 CHANGELOG（`VERSION` 文件停在 `1.0.3`），本条目为 Agent Runtime 升级完成后的首份发布说明（见 `docs/DECISIONS.md` AG-173）。

## 1.1.0 — 2026-12-22

Agent Runtime 升级（Phase A–F）完成：在导演台对话中引入由真实项目状态驱动的 Goal / Plan / Step 规划与恢复闭环，并补充人工审核门禁、Agent 工作台前端、记忆生命周期、执行追踪、LLM 计量、指标看板与评测集。

### 用户可见的变化

- **导演台对话接入 Agent Runtime**（`agent_runtime_chat_enabled`，默认关闭）：开启后，`/api/agent/{session_id}/chat` 会把用户意图解析为结构化 Goal（目标阶段 / 范围 / 约束），按"目标阶段 − 当前真实状态"生成确定性计划（计划由代码根据真实状态生成，LLM 只解析意图），只补缺失部分；支持暂停 / 继续 / 取消、重复请求幂等、范围校验与澄清追问。
- **计划执行与恢复闭环**：计划步骤通过统一的工具目录（51 个工具）和工具网关执行；产生 Job 的步骤进入"等待任务"并由 Worker 的 `agent-resume` 线程在任务终态后自动继续推进（不依赖 HTTP 请求、重启可恢复）；需审批的步骤自动生成审批卡片，裁决后自动执行且不重复执行合成 / 导出等非幂等工具。
- **人工审核门禁（项目级 `review_policy`）**：新项目默认开启"资产审核 + 分镜图审核"，存量项目默认关闭；支持审核版本绑定、审核过期、驳回与重新生成；通过项目设置接口查看 / 修改（从关到开需 `confirm=true`）。**视频审核本期未做。**
- **Agent 工作台前端**：GoalCard、计划步骤列表、等待用户 / 等待任务 / 等待审批入口、导演台侧栏与 Agent 运行统计页面；记忆抽屉（查看 / 编辑 / 过期 / 软删除项目记忆与偏好）。
- **目标级预算**：Job 数、LLM 调用数、墙钟时间、步骤数上限（可配置）；超限时暂停并给出"提高上限继续 / 到此为止"两个选择（`POST /api/agent/goals/{id}/budget`）。
- **执行追踪**：目标执行日志新增 trace 字段（触发来源、任务 ID、审批 ID、消息 ID、LLM tokens），`GET /api/agent/goals/{goal_id}/trace` 查询，日志脱敏。
- **LLM 计量与指标**：记录每次 LLM 调用的 token / 重试 / 耗时（供应商不返回用量时留空，不编造）；新增指标统计接口与 Agent 运行统计页面（16 项当前可统计指标，不可统计项在文档中说明原因）。
- **记忆生命周期**：项目 / 偏好 / 经验三类记忆支持过期、软删除、敏感内容拒绝、单条 500 字与注入上限；经验记忆只从确定性模式提炼且需用户确认；记忆不进入任何判定逻辑。
- **GoalSpec 评测集**：94 条离线评测用例与测例脚本（不消耗真实 LLM）。
- **运维与诊断**：新增只读优先的 `agent_doctor`（源码与 exe 均可用：`--agent-doctor`，`--fix` 才写库）；运维手册 `docs/agent-runtime/runbook.md`；后端 CI 工作流（含 nightly 定时任务）。

### 新的开关

| 开关 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `agent_runtime_chat_enabled` | `DLAB_AGENT_RUNTIME_CHAT_ENABLED` | `false` | 开启后 `/chat` 走 Agent Runtime；关闭时行为与接入前完全一致（黄金快照回归） |
| `review_policy_new_project_default` | `DLAB_REVIEW_POLICY_NEW_PROJECT_DEFAULT` | `true` | 新项目审核开关默认值；存量项目无 `review_policy` 键即视为关闭 |
| `agent_resume_enabled` | `DLAB_AGENT_RESUME_ENABLED` | `true` | Worker 的 `agent-resume` 线程（审批 / 审核 / 任务终态后自动继续） |
| `agent_loop_debug_enabled` | `DLAB_AGENT_LOOP_DEBUG_ENABLED` | `false` | 调试接口 `/api/agent/loop/*`，默认 404 |
| `agent_pending_unified` | `DLAB_AGENT_PENDING_UNIFIED` | `true` | 统一"等待处理"列表（离线任务 + Agent 审批 / 待审核） |
| 目标预算默认值 | `DLAB_AGENT_GOAL_MAX_JOBS` / `_MAX_LLM_CALLS` / `_MAX_WALL_SECONDS` / `_MAX_STEPS` | 200 / 50 / 86400 / 500 | 目标级预算上限 |

完整开关说明与关闭影响见 `docs/agent-runtime/runbook.md` §2。

### 升级注意事项

- **数据库迁移会自动执行**：启动时按 `alembic` 升级到最新 head（`g2a1b3c4d5e6` → 后续 Phase B–F 迁移，当前 head 见 `alembic heads`）。临时库已验证「升级 → 回退 → 再升级」干净。
- **存量项目审核默认关闭**：已有项目的资产 / 分镜图审核不自动开启，需手动在项目设置中开启（从关到开需 `confirm=true`）；新项目默认开启审核。
- **`agent_runtime_chat_enabled` 默认仍为 `false`**：升级后导演台对话行为不变；如需启用，请在完成真实环境验收（真实 ComfyUI + 真实 LLM）后再设置环境变量或 `backend/data/runtime_settings.json` 并重启。
- **旧版 exe 不含 `--agent-doctor`**：需要该入口请按当前源码用 `scripts/build_windows.ps1` 重新打包（`VERSION` 文件是否同步 bump 由发布时决定）。
- 真实库迁移：本次交付**未**对线上真实库执行迁移（按约束只读核对、测试用临时库）。
- 已知未完成项见 `docs/agent-runtime/final-acceptance.md` §六（视频审核未做、多用户权限延后、前端两项目设计门禁未通过、真实环境验收待恢复 ComfyUI 后执行、exe 打包待用户执行）。
