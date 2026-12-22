# Agent Runtime 指标与评测口径

> 实现：[`backend/app/services/agent_metrics.py`](../../backend/app/services/agent_metrics.py) 与
> `GET /api/agent/metrics?project_id=&since=&until=`（F2/F3）。
> 本文档是 F7 收敛时补建的权威口径记录；如实现与本文不一致，以代码为准并同步更新本文。

## 1. 原则

- 指标只统计真实记录（SQL 聚合 `agent_goal` / `agent_plan` / `agent_plan_step` / `agent_execution_log`），**不估算、不补数**；
- 原始数据不足的指标明确标为「不可统计」，不编造口径；
- 接口只读，不写入、不修改任何业务数据；不记录敏感数据（API Key、令牌、完整剧本正文、模型隐藏推理内容）；
- 时间默认最近 30 天（`since` / `until` 显式传入时按区间过滤）。

## 2. 当前接口实际提供的指标（16 项，`build_metrics`）

| 分组 | 指标键 | 口径 |
|---|---|---|
| 目标（4） | `goals.total` | `agent_goal` 总行数 |
|  | `goals.active` | `lifecycle_state` 不在 `completed` / `failed` / `cancelled` 的目标数 |
|  | `goals.by_lifecycle` | 按 `lifecycle_state` 分组计数 |
|  | `goals.created_last_24h` | 最近 24 小时创建的 Goal 数 |
| 计划（2） | `plans.total` | `agent_plan` 总行数 |
|  | `plans.avg_revisions_per_goal` | 计划总数 ÷ 有计划的 Goal 数（无计划时为 `null`） |
| 步骤（4） | `steps.total` / `steps.succeeded` / `steps.failed` | `agent_plan_step` 行数及按 `status` 过滤计数 |
|  | `steps.success_rate_pct` | 成功步骤 ÷ 总步骤 × 100（总步骤为 0 时为 `null`） |
|  | `steps.avg_steps_per_goal` | 步骤总数 ÷ 有步骤的 Goal 数 |
| 执行日志 / LLM（4+） | `execution.total` | `agent_execution_log` 总行数 |
|  | `execution.avg_duration_ms` | `duration_ms` 非空的记录平均值（不统计无耗时的旧记录） |
|  | `execution.llm_calls_total` | 带 `llm_prompt_tokens` 的执行日志数（F1 计量） |
|  | `execution.llm_prompt_tokens_sum` / `llm_completion_tokens_sum` | token 求和（供应商未返回用量时不计入） |
|  | `execution.executed_last_24h` | 最近 24 小时有 `started_at` 的执行日志数 |
| 等待（2） | `waiting.waiting_steps` | 状态不在 `succeeded` / `failed` / `completed` / `skipped` 的步骤数 |
|  | `waiting.approval_steps` | `requires_approval=true` 且未终结的步骤数 |

`GET /api/agent/metrics` 的响应外层带 `range` 与 `computed_at`，页面（F3，`/agent-metrics` 看板）展示的卡片与分组表格由此派生。

## 3. 明确不可统计（不编造口径）

- **工具选择准确率**：需要人工标注真值，评测集见 `tests/eval/goal_spec_cases.yaml`（F5）与离线脚本 `backend/scripts/eval_goal_spec_live.py`，不进入指标接口；
- **模型费用**：自托管，无价格数据来源；
- **其他原始 Plan 指标**（工具调用数、每目标成本、端到端延迟分位等）：现有四张表缺少可靠字段或需额外埋点，**接口不提供这些字段**（响应中没有 `available` 之类的标注字段，见 `agent_metrics.py` 实际实现），原因仅在本节说明。

## 4. 评测

- **目标解析评测集**（F5）：`backend/tests/eval/goal_spec_cases.yaml`（94 条中文表述，覆盖口语化 / 错别字 / 多意图 / 否定 / 指代 / 越权 / 澄清 / 预算 / scope 等）；
  - 规则路径用例在 `tests/test_agent_phase_f_goal_eval.py` 中确定性校验；
  - 真实 LLM 评测为离线脚本 `backend/scripts/eval_goal_spec_live.py`，结果写入 `docs/agent-runtime/eval/goal_spec_eval_<日期>.md/.json`（**未在 CI 中运行**，不消耗模型调用）；
- **记忆挖掘守卫**：`tests/test_agent_phase_f_experience.py` 验证 Experience Miner 不依赖 LLM、不直接联网；
- 原始 Phase 0 Plan 的场景全集与回归清单由 F9 落地（见 `implementation-plan.md`）。
