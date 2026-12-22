# Agent Runtime 文档索引

> 本目录是 Director-Lab Agent Runtime（Goal → Plan → Step → Job → 审批 / 审核 → 恢复）的**唯一权威文档目录**。
> 更早的审计、交付记录与 Phase 0 设计稿已归档到 `../_archive/`，不作为开发依据。

---

## 一、Runtime 是什么

Agent Runtime 把用户的一句目标变成可恢复、可审计的执行链路：

```
用户目标 (Goal)
  → 确定性 Planner 生成 Plan（含 Step 依赖、审批/审核门禁、预算限制）
  → Executor 通过工具网关调用工具、创建 Job 或等待审批/审核
  → Worker 执行 Job，产出经 Verifier 校验后才算成功
  → Agent Resume 线程在审批裁决 / 审核完成 / Job 终态后自动继续下一步
  → 全程写入 AgentExecutionLog（F0 trace 接口可查）
```

核心约束（硬性）：
- **工具只走网关**：Runtime / Planner / 执行器不得绕过工具网关直接调用工具函数。
- **Job 创建 ≠ 成功**：创建 Job 只是提交成功，必须等 Job 终态并校验产物后步骤才算成功。
- **审批按步骤绑定**：审批记录绑定具体 Step，裁决后才允许该步骤恢复，不得跨步骤复用或绕过。
- **Planner 由代码生成**：确定性规则，不调用 LLM 规划。
- **记忆不进入判定**：记忆只用于回复措辞与 GoalSpec 默认值提示，不进入 Planner / 门禁 / 审核 / Verifier。
- **不联网 / 不做 embedding**：记忆检索用本地规则与关键词，不引入外部服务，不记录敏感数据。

---

## 二、文档地图

| 文档 | 用途 |
|---|---|
| [target-architecture.md](target-architecture.md) | 目标架构：分层、组件、状态机、端到端数据流、工具网关 / 审批 / Planner / 记忆边界 |
| [data-model-design.md](data-model-design.md) | 数据模型与迁移历史（含原 migration-plan.md 合并的「五、迁移历史」一节） |
| [metrics.md](metrics.md) | 指标、计量与评测口径（F2/F3 指标定义与不可统计项、F5 评测集） |
| [runbook.md](runbook.md) | 运维与排障：开关一览、常见问题排查、trace 链路、agent_doctor |
| [implementation-plan.md](implementation-plan.md) | 各阶段（F0–F10）勾选记录与完成记录表（进度权威） |
| [scenario-matrix.md](scenario-matrix.md) | 原始 Plan 的 20 个场景与 29 项回归清单对照（F9） |
| [final-acceptance.md](final-acceptance.md) | 32 条最终验收逐条对照、全量回归与待人工/待 ComfyUI/待用户执行项（F10） |
| [HANDOFF.md](HANDOFF.md) | 交接说明 |
| [phase-e-acceptance.md](phase-e-acceptance.md) | Phase E 前端验收记录 |
| [plan/README.md](plan/README.md) | 最终 Plan 与 Phase A–F 编码 Agent 提示词（历史记录） |
| [../_archive/README.md](../_archive/README.md) | 历史资料（旧审计、交付记录、Phase 0 稿件，仅背景） |

---

## 三、开关（详细说明与关闭影响见 runbook.md）

| 开关 | 默认 | 作用 |
|---|---|---|
| `agent_runtime_chat_enabled` | 见 runbook | `/chat` 走 Agent Runtime 规划与恢复链路 |
| `agent_resume_enabled` | 见 runbook | 开启 agent-resume 线程（审批/审核/Job 终态后自动继续） |
| `agent_loop_debug_enabled` | 见 runbook | 输出 loop 调试信息（仅供排障） |
| 审核开关 | 见 runbook | Human Gate 审核绑定与门禁 |
| 预算默认值 | 见 runbook | 目标级 Job/LLM/时间/步骤预算上限 |

> 开关与默认值以 runbook.md 为准（F8 维护）；修改 `.env` / `runtime_settings.json` 前请先在 runbook 确认影响。

---

## 四、快速排障

```bash
# 运维诊断（默认只读，不修改任何数据）
python backend/scripts/agent_doctor.py
# 安全修复（仅补恢复标记 / 释放过期锁 / 回收超时 running 步骤；写 trigger=manual 执行日志）
python backend/scripts/agent_doctor.py --fix
```

打包 exe 环境用 `DirectorLab.exe --agent-doctor [--fix] [--hours N] [--json]`，详见 [runbook.md](runbook.md)。
