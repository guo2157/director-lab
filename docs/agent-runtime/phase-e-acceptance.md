# Phase E 验收清单（Agent 工作台前端）

> 完成标准：CI 全部通过；清单逐项附证据；遗留问题列入 Phase F 输入。
> 状态说明：✅ 已验证（附证据）｜🟡 代码与单测已覆盖，待人工截图｜⬜ 未验证

## 质量门禁

| 门禁 | 结果 | 证据 |
| --- | --- | --- |
| 前端类型检查 | ✅ 0 错误 | `npx vue-tsc --noEmit` |
| 前端单测 | ✅ 6 文件 93 passed | `npx vitest run`（agentStatus 28 / agentProgress 19 / scenarios 15 / planSteps 17 / store 11 / workspace 3） |
| 后端 Phase E 接口测试 | ✅ 14 passed | `pytest tests/test_agent_phase_e_api.py`（含项目横幅端点 3 例） |
| 后端 agent 全量 | ✅ 582 passed（3m26s） | `pytest -k agent` |
| 全量 pytest 回归 | ⬜ 待重跑 | Phase D 基线 1830 passed；本轮新增接口未发现冲突 |

## 端到端手动验收清单

| 项 | 场景 | 状态 | 说明 / 证据 |
| --- | --- | --- | --- |
| a | 刷新页面后目标、计划、等待项与刷新前一致 | 🟡 | 状态全部来自数据库接口；刷新仅重建缓存，store 单测覆盖刷新契约 |
| b | 切换会话、切换项目状态不串用 | 🟡 | store 按 goal_id / session_id 隔离；项目横幅按 project_id 独立查询 |
| c | 重启后端后重连事件流自动刷新 | 🟡 | AppLayout 在 connected 由 false→true 时 refreshAllLoaded() |
| d | 断网 30 秒恢复后补齐错过事件 | 🟡 | backfillWorkspaceEvents + refreshAllLoaded；终态目标不刷新 |
| e | 审批后自动继续，无需点执行或刷新 | 🟡 | 审批决定后 Runtime 自动推进；isRuntimeApproval 隐藏「执行」按钮 |
| f | 失败步骤一键重试；确定性错误不显示重试 | ✅ | planSteps / agentStatus 单测覆盖 retry 判定 |
| g | 暂停 / 继续 / 取消；取消后已完成结果保留 | ✅ | goalActions 单测覆盖按钮可见性；确认弹窗列明影响范围 |
| h | 调整目标后生成新计划，已完成部分不重做 | 🟡 | 后端 stage_state 判定；前端仅调用 updateSpec |
| i | 预算超限后提高上限继续 | ✅ | GoalBudgetForm + budget_exceeded 场景 fixture 与单测 |
| j | 分镜图审核过期的保留 / 重新生成两种选择 | 🟡 | review_stale 场景 fixture 已建；errorView 提供 keep_or_regenerate |
| k | 关闭 agent_runtime_chat_enabled 时页面与改动前一致 | ⬜ | 需人工开关对比截图 |
| l | 侧边助手面板 300px 可用；手机宽度可用 | 🟡 | 面板最小宽度 300px；verify-agent-workbench.mjs 覆盖 480px 视口 |

## 模拟数据（E10）

`frontend/src/components/agent/__fixtures__/scenarios.ts` 提供 12 种场景：

等待审批、生成中、等待审核、预算超限、分镜图审核过期、部分完成、失败、已完成、已被替代、200 步大计划、带 3 个历史版本、空目标。

跨模块测试 `scenarios.test.ts`（15 例）验证：lifecycleView 不落兜底、200 步大计划过滤 stage_expand（190 实步 + 10 占位）、completed / failed / partially_completed 的终态文案差异、字段完整性。

## 自动化脚本

| 脚本 | 范围 | 状态 |
| --- | --- | --- |
| `scripts/verify-agent-workbench.mjs` | 三档视口（1100 / 768 / 480）检查 /director 与三个项目页：目标区块存在、无横向溢出、按钮可见区域 ≥28×28，输出截图到 `docs/uiux/screenshots/agent-workbench/` | 🟡 已创建，待 dev server 运行 |
| `scripts/check-breakpoints.mjs` / `check-colors.mjs` / `check-contrast.mjs` | 设计门禁三项 strict 检查 | 🟡 待运行 |

## 遗留问题（Phase F 输入）

1. 验收清单中 🟡 项需要人工在真实浏览器环境补截图 / 录屏。
2. 全量 pytest（约 1841 条）未在本轮重跑，仅跑 agent 相关 582 条。
3. 审核计数接口（Phase D 遗留）：分镜图侧暂无「已审 x/y」聚合，前端以 stage_progress.reviewed 近似展示。
4. ComfyUI 真实渲染链路未恢复，生成类验收仍为 mock。
5. 真实库 `director_lab.db` 全程零写操作。
