# Agent Runtime 数据模型设计

> 基于 Phase 0 审计结果，对齐现有数据模型
> 原则: 不重复存储项目业务状态; 仅补充 Agent Runtime 所需

---

## 一、新增表

### 1. agent_goal

Agent 用户目标持久化。每个目标对应一个用户级任务意图。

| 列名 | 类型 | 说明 |
|------|------|------|
| id | VARCHAR(32) PK | gol_xxx |
| session_id | VARCHAR(32) NOT NULL | 归属会话 |
| project_id | VARCHAR(32) | 目标项目(可空) |
| description | TEXT NOT NULL | 目标描述 |
| goal_type | VARCHAR(32) DEFAULT 'user_request' | 目标类型 |
| constraints | JSON | 约束(allow_/require_human_review等) |
| success_criteria | JSON | 可验证完成标准列表 |
| status | VARCHAR(16) DEFAULT 'active' | active/paused/completed/failed/cancelled |
| created_at | DATETIME NOT NULL | |
| updated_at | DATETIME NOT NULL | |

### 2. agent_plan

执行计划，每个 Goal 可有多个 Revision。

| 列名 | 类型 | 说明 |
|------|------|------|
| id | VARCHAR(32) PK | pln_xxx |
| goal_id | VARCHAR(32) NOT NULL | gol_xxx |
| revision | INTEGER DEFAULT 1 | 计划版本 |
| plan_json | JSON | 计划快照(含 steps 列表) |
| status | VARCHAR(16) DEFAULT 'active' | active/superseded/completed/failed |
| created_at | DATETIME NOT NULL | |
| updated_at | DATETIME NOT NULL | |

### 3. agent_plan_step

计划步骤（重构自现有 agent_plan_step 表，扩展字段）。

| 列名 | 类型 | 说明 |
|------|------|------|
| id | VARCHAR(32) PK | stp_xxx |
| plan_id | VARCHAR(32) NOT NULL | pln_xxx |
| step_index | INTEGER DEFAULT 0 | 步骤序号 |
| step_type | VARCHAR(16) DEFAULT 'tool_call' | tool_call/clarification/reply/wait_approval |
| tool_name | VARCHAR(64) | 工具名 |
| description | VARCHAR(500) | 步骤描述 |
| args | JSON | 工具参数 |
| depends_on | JSON | [step_id...] 依赖 |
| preconditions | JSON | [{type, key, expected}] |
| verification | JSON | [{type, check}] |
| requires_approval | BOOLEAN DEFAULT FALSE | 是否需要人工审批 |
| status | VARCHAR(20) DEFAULT 'pending' | pending/ready/running/waiting_job/waiting_approval/waiting_user/completed/failed/skipped/cancelled |
| retry_count | INTEGER DEFAULT 0 | 已重试次数 |
| max_retries | INTEGER DEFAULT 3 | 最大重试次数 |
| timeout_seconds | INTEGER DEFAULT 600 | 超时时间 |
| started_at | DATETIME | 开始时间 |
| completed_at | DATETIME | 完成时间 |
| result | JSON | 执行结果 |
| error_code | VARCHAR(48) | 错误码 |
| error_message | TEXT | 错误信息 |
| created_at | DATETIME NOT NULL | |
| updated_at | DATETIME NOT NULL | |

### 4. agent_execution_log

执行审计日志。

| 列名 | 类型 | 说明 |
|------|------|------|
| id | VARCHAR(32) PK | ael_xxx |
| goal_id | VARCHAR(32) | 关联 Goal |
| plan_id | VARCHAR(32) | 关联 Plan |
| step_id | VARCHAR(32) | 关联 Step |
| tool_name | VARCHAR(64) | 工具名 |
| input | JSON | 输入 |
| output | JSON | 输出 |
| status | VARCHAR(16) NOT NULL | started/succeeded/failed/timeout |
| error_code | VARCHAR(48) | 错误码 |
| error_message | TEXT | 错误信息 |
| started_at | DATETIME NOT NULL | 开始时间 |
| completed_at | DATETIME | 结束时间 |
| duration_ms | INTEGER | 耗时(ms) |
| created_at | DATETIME NOT NULL | |

### 5. agent_event

Agent Runtime 持久化事件(outbox)。

| 列名 | 类型 | 说明 |
|------|------|------|
| event_seq | INTEGER PK AUTOINCREMENT | 全局递增 |
| goal_id | VARCHAR(32) | 关联 Goal |
| plan_id | VARCHAR(32) | 关联 Plan |
| step_id | VARCHAR(32) | 关联 Step |
| task_id | VARCHAR(32) | agent_task.id |
| job_id | VARCHAR(32) | 关联 Job |
| event_type | VARCHAR(48) NOT NULL | agent.goal.created/plan.created/step.started等 |
| payload | JSON | 事件负载 |
| created_at | DATETIME NOT NULL | |

### 6. agent_verification

验证记录。

| 列名 | 类型 | 说明 |
|------|------|------|
| id | VARCHAR(32) PK | avf_xxx |
| step_id | VARCHAR(32) NOT NULL | 关联 Step |
| verification_type | VARCHAR(32) NOT NULL | state/artifact/business/quality/human |
| status | VARCHAR(16) NOT NULL | passed/failed/partial/needs_review |
| checks | JSON | [{name, status, details}] |
| issues | JSON | [{reason, suggestion}] |
| created_at | DATETIME NOT NULL | |

---

## 二、现有表改动

### agent_task 扩展

```sql
ALTER TABLE agent_task ADD COLUMN goal_id VARCHAR(32);
ALTER TABLE agent_task ADD COLUMN plan_id VARCHAR(32);
ALTER TABLE agent_task ADD COLUMN current_step_id VARCHAR(32);
ALTER TABLE agent_task ADD COLUMN lifecycle_state VARCHAR(32) DEFAULT 'created';
ALTER TABLE agent_task ADD COLUMN progress_snapshot JSON;
ALTER TABLE agent_task ADD COLUMN resume_state JSON;
ALTER TABLE agent_task ADD COLUMN failure_reason TEXT;
```

### agent_plan_step 重构

- 现有 agent_plan_step 字段保留
- Migration 增加 depends_on / preconditions / verification / retry_count / max_retries / timeout_seconds 列
- 旧数据通过 plan_id 为 NULL 与新逻辑区分

---

## 二·五、Phase C 对 plan_json / 步骤类型的扩展

`agent_plan.plan_json`（Phase B 已有 `description` / `project_id` / `created_at`）新增：

| 字段 | 说明 |
| --- | --- |
| `goal_spec` | 计划生成所用的 GoalSpec（`target_stage` / `scope` / `allow_regenerate` / `stop_before` / `budget` / `source`），可直接还原计划输入 |
| `target_stage` | 冗余一份目标阶段，便于按阶段检索 |
| `snapshot_versions` | 计划创建时的版本快照：`script_version_id`、`current_parse_version_id`，以及计划涉及实体的资产 id / 版本、镜头的分镜图 asset_id。执行产出型 / 高风险步骤前比对 |
| `frontier_stage` | 本次展开的前沿阶段（未满足下游要求的第一个阶段） |
| `remaining_count` | 超过 `agent_max_batch_steps` 时剩余未规划单元数（>0 表示本批完成后会生成新 revision 继续） |
| `already_complete` | 目标阶段已满足时为 `true`，计划只含一次只读确认步骤 |
| `clarification` | 计划因阻断原因 / 无可自动执行单元而只含澄清步骤时的原因文本 |

`agent_plan_step.step_type` 取值（Phase C 起）：

| 取值 | 含义 |
| --- | --- |
| `tool_call` | 默认：调用工具目录中的工具 |
| `track_job` | 跟踪在途 Job：`job_id` 直接写入，初始 `waiting_job`，不调用任何工具、不计入 Job 预算 |
| `stage_expand` | 占位：前置阶段完成后按当前真实状态重算计划（生成新 revision），不调用工具、不计 Replan 次数 |
| `clarification` | 需要用户处理（前置条件不满足 / 审批被拒 / Job 失败 / 预算超限），直接进入 `waiting_user` |

`agent_goal.constraints` 新增：

| 键 | 说明 |
| --- | --- |
| `goal_spec` | GoalSpec 的 JSON（目标指纹、成功标准都由它推导） |
| `budget_limits` | 接口调整后的预算上限 |
| `budget_usage` | 预算账本（jobs_created / llm_calls / steps_executed / tokens / started_at / job_ids / last_violation） |
| `expansion_count` | `stage_expand` 已展开次数（上限 20） |
| `completion_history` | 目标完成时间戳（复用同一 Goal 时保留历史） |

计划 revision 与 `parent_plan_id`：每次重规划（失败 / 展开 / 上游版本变化 / 用户改目标）递增 revision
并关联父计划，`agent.plan.created` 事件带 `parent_plan_id` 与 `reason`。

---

## 三、关系总览

```
agent_session (保持不变)
    │
agent_goal (新增) → goal_id 关联
    │
agent_plan (新增) → goal_id/plan_id 关联
    │
agent_plan_step (重构) → plan_id 关联
    │
    ├── agent_execution_log (新增)
    ├── agent_verification (新增)
    └── agent_event (新增)
            │
agent_task (扩展) → 已有 task/agent_confirmation 关联不变
    │
    ├── agent_confirmation (保持不变)
    └── task (统一编排层, 保持不变)
            │
        task_stage (保持不变)
            │
        job (生产执行层, 保持不变)
```

---

## 四、Migration 原则

1. 所有新增列为 NULLABLE，不阻塞现有数据
2. 使用 Alembic，保持版本链连续
3. 新表不依赖已有业务数据，初创可为空
4. agent_goal/agent_plan/agent_plan_step 仅在 Agent Runtime 初始化时启用
5. 现有 agent_plan_step 数据保留，新逻辑通过 plan_id 字段区分新旧
6. agent_event 复用现有 JobEvent 的 autoincrement seq 机制
7. 所有 Migration 在 Phase 1 完成后才进入生产，Phase 0 仅设计不执行

---

## 五、迁移历史（合并自原 migration-plan.md 与 current-architecture.md 的 Phase 0 版本）

> 本节由 F7 归档迁移时合并：原 `migration-plan.md`（Phase 0 设计稿）与 `docs/_archive/agent/current-architecture.md` 的早期内容已不作为开发依据，
> 以本节和 `implementation-plan.md` 的勾选记录为准。

### 5.1 原始 M1–M3 设计（2026-11-25 Phase 0）

| 阶段 | 对应 Phase | 范围 | 风险 |
|------|-----------|------|------|
| M1 | Phase 1 | 新增表 + agent_task 扩展 | 低（仅新增列 + 新表） |
| M2 | Phase 2 | agent_plan_step 重构 + agent_verification + agent_event | 中（改现有表结构） |
| M3 | Phase 4 | Human Gate 审核版本绑定字段 | 中（改业务表） |

- M1：新增 `agent_goal` / `agent_plan` / `agent_execution_log`；`agent_task` 扩展 `goal_id` / `plan_id` / `current_step_id` / `lifecycle_state` / `progress_snapshot` / `resume_state` / `failure_reason`，全部 NULLABLE。
- M2：`agent_plan_step` 扩展 `plan_id` / `description` / `depends_on` / `preconditions` / `verification` / `requires_approval` / `retry_count` / `max_retries` / `timeout_seconds` / `started_at` / `completed_at` / `error_message`；新增 `agent_event`、`agent_verification`。
- M3：审核版本绑定字段（Phase 4 设计阶段补充）。

### 5.2 实际落地（Phase A–F 完成后）

- 实际生效的 Alembic 迁移链与表结构以 `backend/alembic/versions/` 及 F6 CI 的 `migration` 任务（`upgrade head → downgrade base → upgrade head` + 单 head）为准；
- Phase A–F 新增的锁 / 恢复标记 / 记忆 / trace 等字段均已通过增量迁移落地；
- `migration-plan.md` 与 `current-architecture.md` 早期版本已在 F7 归档到 `docs/_archive/agent/`，如需查阅旧设计见归档目录，不再作为开发依据。
