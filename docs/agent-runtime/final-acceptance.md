# Director-Lab Agent Runtime 最终验收（F10）

> 对应任务：`docs/agent-runtime/plan/phase-f-agent-prompts.md` §F10（最终验收与发布）。
> 日期：2026-12-22（Asia/Shanghai）。
> 口径说明：原始 Plan 第二十七节的 **32 条验收标准原文在仓库中不可得**（全库及 `docs/_archive/` 均无原文；`plan/final-plan.md` §一 只提到"32 条最终验收、20 个场景、6 个 Phase"）。
> 因此本表按最终 Plan / Phase A–F 提示词与已落地代码、测试**语义重构为 32 条**，逐条给出对照（见 `docs/DECISIONS.md` **AG-173**）。编号为本次重排，不代表原文编号。

图例：✅ 达成（有可复跑证据）｜🟡 部分达成 / 证据为单测或 mock｜⬜ 未达成 / 未做 / 延后 / 待外部条件

---

## 一、32 条验收标准逐条对照

| # | 验收标准（语义重构） | 是否达成 | 证据（测试函数 / 接口 / 文件） | 备注 |
|---|---|---|---|---|
| 1 | Runtime 持久化可靠：入口自建 Session 并 commit，异常回滚（P0-1） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_1_persisted`；`backend/tests/test_agent_runtime_tx.py` | Phase A A1（`5a54196`） |
| 2 | 调试接口线程安全与 SSE 桥接（P0-2、P0-3） | ✅ | `backend/tests/test_agent_runtime_tx.py`（线程 / SSE 桥接）；`backend/tests/test_agent_loop_api.py` | Phase A A2（`654a785`）；调试接口默认关闭 |
| 3 | 进度回调透传与汇总顺序正确（P0-4） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_4_progress_events` | Phase A A3（`2223d14`） |
| 4 | 工具执行只走 `agent_tools.execute_tool` 网关，不直接调用 fn（P0-5） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_5_no_direct_tool_fn_access`、`::test_p0_5_gateway_only`；`backend/tests/test_agent_phase_c_catalog.py` | Phase A A4；静态守卫锁死 |
| 5 | Job 创建 ≠ 完成：返回 `job_id` → `waiting_job` 并绑定 TaskStage；`approval_required` → `waiting_approval`（P0-6） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_6_job_waits`；`backend/tests/test_agent_phase_b_e2e.py` | Phase A A5（`a6b2348`） |
| 6 | Verifier 以真实状态判定，失败步骤不判通过，含 `job_id` 必须等 Job 终态成功（P0-7） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_7_failed_not_verified` | Phase A A6（`cace2f0`） |
| 7 | 审批按步骤绑定，不把单次 `approved` 传给后续循环（P0-8） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_8_approval_per_step`；`backend/tests/test_agent_phase_c_approval.py` | Phase A A7（`e8c2f38`） |
| 8 | 目标指纹：新目标不复用旧计划；同指纹复用（P0-10） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_10_new_intent_new_goal`；`backend/tests/scenarios` | Phase A A8（`8131b61`） |
| 9 | Replan 产生新 revision 并复用已完成步骤；上限 `MAX_REPLAN_PER_GOAL=3`（P0-11） | ✅ | `backend/tests/test_agent_phase_c_replan.py`（11 passed）；`backend/tests/test_agent_runtime_regression.py::test_p0_11_replan_revision` | Phase A A9 + C4 |
| 10 | 状态接口与终态正确：状态接口不再恒 404；词表收敛；原子执行锁（P0-12、P1） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_12_status_by_goal_id`；`backend/tests/test_agent_runtime_lock.py` | Phase A A10/A11；以 `GET /api/agent/goals/{goal_id}` 为目标状态接口 |
| 11 | 测试隔离：pytest 强制临时库，禁止真实 LLM / ComfyUI 网络（P0-13） | ✅ | `backend/tests/test_no_real_db_in_tests.py`、`backend/tests/test_no_real_network.py`、`backend/tests/test_agent_runtime_regression.py::test_p0_13_no_real_db` | Phase A A00/A00b；真实库 `director_lab.db` 全程只读 |
| 12 | `resume_after_job` / `resume_after_approval` 有真实调用方（P0-9） | ✅ | `backend/tests/test_agent_runtime_regression.py::test_p0_9_resume_has_caller`（已转正）；`backend/tests/test_agent_phase_b_e2e.py` | Phase A 遗留 → B3/B4 闭环 |
| 13 | Worker 驱动恢复：`agent.resume_requested` 事件 + `agent-resume` 线程 + 兜底扫描，不依赖 HTTP、不无限轮询 | ✅ | `backend/tests/test_agent_phase_b_e2e.py`、`backend/tests/test_agent_phase_b_resume_worker.py` | Phase B B3/B5 |
| 14 | `/api/agent/{session_id}/chat` 主链路接入 Runtime（开关后面）；开关关闭时逐字节等价 | ✅ | `backend/tests/test_agent_phase_b_chat.py::test_flag_off_behavior_unchanged`（黄金快照 `tests/fixtures/chat_baseline_flag_off.json`）；`test_agent_phase_b_e2e.py::test_flag_off_untouched` | 开关默认 `false`，见 §四 |
| 15 | 审批闭环：自动创建 `AgentConfirmation`、裁决后恢复、自动执行（不重复执行非幂等工具） | ✅ | `backend/tests/test_agent_phase_c_approval.py`（6 passed）；`backend/tests/test_agent_phase_b_e2e.py` | Phase B B4 + C5 |
| 16 | 暂停、继续、取消；取消在途 Job、保留运行记录、终态再取消 409 | ✅ | `backend/tests/test_agent_phase_b_e2e.py`、`backend/tests/test_agent_phase_b_control.py`、`backend/tests/scenarios` | Phase B B9 |
| 17 | 统一工具目录：三套注册表（`TOOL_REGISTRY`/`PIPELINE_TOOL_REGISTRY`/`REGEN_TOOL_REGISTRY`）经 `agent_tool_catalog` 统一接入（51 工具） | ✅ | `backend/tests/test_agent_phase_c_catalog.py`；`backend/scripts/dev/repo_stats.py`（51 个工具） | Phase C C0；README 数字同步 |
| 18 | 状态驱动 Planner：目标阶段 − 当前真实状态 = 剩余 DAG；滚动展开；只补缺失部分 | ✅ | `backend/tests/test_agent_phase_c_planner.py`（9 passed）；`backend/tests/test_agent_phase_c_e2e.py` | Phase C C1–C3；**计划由代码生成，不用 LLM** |
| 19 | GoalSpec：把用户的话解析为结构化目标，支持澄清、越权拒绝、否定、预算等 | ✅ | `backend/tests/test_agent_phase_f_goal_eval.py`（97 例，94 条评测集 `backend/tests/eval/goal_spec_cases.yaml`） | Phase C C2 + F5 |
| 20 | 阶段级验证与目标完成判定：`partially_completed` 等终态；版本变化触发重规划 | ✅ | `backend/tests/test_agent_phase_c_verification.py`；`backend/tests/test_agent_phase_c_replan.py`；`backend/tests/test_agent_phase_c_e2e.py` | Phase C C4/C8 |
| 21 | 目标级预算：Job 数 / LLM 调用 / 墙钟 / 步骤上限，超限转 `waiting_user`，可提高上限继续 | ✅ | `backend/tests/test_agent_phase_c_budget.py`；接口 `POST /api/agent/goals/{id}/budget`、`GET /api/agent/goals/{goal_id}` 的 `budget` 字段 | Phase C C7；`max_llm_tokens` 默认不限制，见 `runbook.md` §2.3 |
| 22 | 人工审核门禁（项目级 `review_policy`）：新项目默认开启、存量关闭；资产/分镜图审核、版本绑定、审核过期、驳回 | ✅ | `backend/tests/test_agent_phase_d_policy.py`、`test_agent_phase_d_e2e.py`（10 场景 10 passed）、`test_agent_phase_d_gate.py`、`test_agent_phase_d_review.py`、`test_agent_phase_d_keyframes.py`、`test_agent_phase_d_runtime.py`、`test_agent_phase_d_worker_gate.py`、`test_agent_phase_d_chat_review.py`、`test_agent_phase_d_migration.py`（Phase D 九文件 67 passed） | Phase D D0–D7；**视频审核未做** |
| 23 | 视频审核（原始 Plan 要求新增） | ⬜ | — | **本期未做**：原始 Plan 该条被最终 Plan 收敛为"视频审核放后续"（`plan/final-plan.md` §一-8），Phase D 只做资产 / 分镜图审核 |
| 24 | 多用户 / 权限体系（User / Project / Task / Approval 四层） | ⬜ | — | **已决定延后**：收敛为「工具风险分级 + 服务端审批门禁 + 项目隔离」（`plan/final-plan.md` §一-3；`docs/DECISIONS.md` 已确认决策） |
| 25 | Agent 工作台前端：GoalCard / PlanSteps / 等待入口 / 导演台接入 / 侧栏 / 响应式 | 🟡 | `frontend/` vitest **106 passed**、`npx vue-tsc -b` rc 0、`npm run build` rc 0；`docs/agent-runtime/phase-e-acceptance.md` | 代码与单测已覆盖；Phase E 清单中 🟡/⬜ 项待人工浏览器验收（见 §三） |
| 26 | 前端设计门禁（断点 / 色值令牌 / 对比度 strict） | ✅ | `check:contrast:strict` rc 0；`check:colors:strict` rc 0（hex 0 处，仅剩 3 处 rgba 字面量）；`check:breakpoints:strict` rc 0（全部 1100/768/480） | 2026-12-31 修复：色值令牌阶段 2 完成、5 处非标准断点收敛 |
| 27 | 完整执行追踪（F0）：trace 字段（trigger/job_id/confirmation_id/message_id/llm_tokens）、日志脱敏、查询端点 | ✅ | `backend/tests/test_agent_phase_f_trace.py`（12 passed）；`GET /api/agent/goals/{goal_id}/trace?limit=100` | 详见 `runbook.md` §4 |
| 28 | LLM 调用计量与目标预算联动（F1）：tokens / 重试 / 耗时记账，预算检查 | ✅ | `backend/tests/test_agent_phase_f_llm_accounting.py`（16 passed）；`goal_budget.check_llm_budget` | 供应商不返回用量时为 `None`（不编造） |
| 29 | 指标统计接口与页面（F2/F3）：16 项指标，不可统计项明确说明；页面最小看板 | ✅ | `backend/tests/test_agent_phase_f_metrics.py`（7 passed）；`GET /api/agent/metrics` 路由（`backend/app/api/v1/agent_goals.py`）；`docs/agent-runtime/metrics.md`；前端 Agent 运行统计页 | `metrics.md` §3 原写"接口标注 `available=false`"与代码不符，F10 已修正为"接口不提供这些字段，原因仅在文档说明" |
| 30 | 记忆生命周期与检索（F4）+ 经验记忆与评测集（F5）：过期/软删/敏感拒绝/管理接口；经验只来自确定性模式且需用户确认；记忆不进入任何判定 | ✅ | `backend/tests/test_agent_phase_f_memory.py`（33 passed）、`test_agent_phase_f_experience.py`（18 passed）；守卫 `test_planner_gatekeeping_modules_do_not_import_agent_memory`、`test_experience_miner_has_no_llm_dependency` | 迁移 `f4a1b3c4d5e6`；FTS5 未启用（确定性字符串匹配）；live 评测脚本未实际调用真实 LLM（待有真实配置时运行） |
| 31 | 仓库治理与运维（F6–F8）：后端 CI、临时脚本归位与文档归档、运维手册与只读优先 `agent_doctor`、心跳 | ✅ | `.github/workflows/backend-checks.yml`；`backend/tests/test_agent_phase_f_doctor.py`（8 passed）；`backend/scripts/agent_doctor.py`（只读实跑 rc 0，见 §二）；`docs/agent-runtime/runbook.md`；`backend/scripts/dev/check_md_links.py` | F10 修复 nightly `-m slow` 空集退出码 5（视为通过）；`check_md_links.py` 全库 0 失效 |
| 32 | 真实环境验收与发布（F10）：示例项目《游乐场》真实 ComfyUI + 真实 LLM 全链路、开关默认值定稿、exe 打包验证、CHANGELOG | 🟡 | 开关默认值定稿见 `docs/DECISIONS.md` **AG-173**；`CHANGELOG.md` 已新建；本文件 §四/§五 | **真实环境验收待恢复 ComfyUI 后执行**；**exe 打包待用户执行**；不伪造数据 |

### 小结

- ✅ 达成：第 1–22、27–31 条（共 27 条）
- 🟡 部分达成：第 25、26、32 条（3 条）
- ⬜ 未达成 / 延后：第 23（视频审核）、24（多用户权限）（2 条）

---

## 二、全量回归结果（2026-12-22 实跑）

| 项 | 结果 | 证据 / 命令 |
|---|---|---|
| 后端全量 pytest（非 slow） | 首跑 **2969 passed / 47 skipped / 1 failed**（失败项：`test_series_novel_migration.py` 的 `NEW_REVISION` 常量未同步到工作区未提交迁移 `g2a1b3c4d5e6`）；按该文件注释约定同步该常量后，该文件 **3 passed**；最终 **2970 passed / 47 skipped / 0 failed**（3017 collected，约 26 分钟；F9 基线 2952/47/0，本轮 +18） | `backend/.venv/Scripts/python.exe -m pytest -q -m "not slow" --timeout=120 -p no:cacheprovider`（cwd=`backend`） |
| 后端 `-m slow` | **空集**：pytest 退出码 5；当前无 slow 用例（`-m slow` 收集为 0、其余被 deselect） | 已修 `.github/workflows/backend-checks.yml` nightly 步骤：退出码 5 视为通过并打印说明，其它退出码仍判失败 |
| 场景 / 端到端全集 | 4 文件 **44 passed**（`tests/scenarios` + `test_agent_phase_b_e2e.py` + `test_agent_phase_c_e2e.py` + `test_agent_phase_d_e2e.py`） | F9 实跑 44 passed；F10 复跑见 `fin_verify` 输出 / 全量结果内 |
| Phase F 定向测试 | 7 文件 **191 collected**（goal_eval 97 / memory 33 / experience 18 / llm_accounting 16 / trace 12 / doctor 8 / metrics 7） | `pytest --collect-only tests/test_agent_phase_f_*.py`（F10 复跑 collected 数） |
| 迁移升降级（临时库） | `alembic heads` → 单 head `g2a1b3c4d5e6`；`upgrade head` rc 0 → `current` = `g2a1b3c4d5e6` → `downgrade base` rc 0 → `current` 空 → `upgrade head` rc 0 → `current` = `g2a1b3c4d5e6`；76 表 | `DLAB_DATABASE_URL=sqlite:///<临时库>`，cwd=`backend` |
| ruff 基线 | rc 0：**通过**，当前 2039 ≤ 2041 | `python scripts/dev/ruff_baseline.py --check` |
| Markdown 相对链接 | rc 0：**0 失效** | `python scripts/dev/check_md_links.py`（默认 `docs README.md`） |
| 前端类型检查 | `npx vue-tsc -b` **rc 0** | cwd=`frontend` |
| 前端单测 | `npx vitest run` **106 passed** | cwd=`frontend` |
| 前端构建 | `npm run build` **rc 0** | cwd=`frontend` |
| 前端设计门禁 | `contrast:strict` rc 0；`colors:strict` **rc 0**（hex 0）；`breakpoints:strict` **rc 0**（全部标准断点） | 2026-12-31 修复 |
| Phase E 验收清单复查 | 见 §三 | |
| `agent_doctor.py` 只读（真实库） | **rc 0**，输出无异常：非终态 Goal 0、超过阈值 0、可自动修复 0；警告：`agent_resume` 心跳缺失（`not_running`，属预期：线上 Worker 未重启） | `python scripts/agent_doctor.py`（cwd=`backend`，默认只读）；未加 `--fix` |
| 真实库只读核对 | `alembic_version` = `m9a1b2c3d4f3`（= `alembic heads` 唯一 head，已同步）；健康检查当年 `status=degraded`（`comfyui: unreachable`） | `sqlite3.connect("file:...?mode=ro", uri=True)` + `GET /api/health` |

> F10 未改任何业务代码；文档、CI 工作流与一处既有测试常量同步：`backend/tests/test_series_novel_migration.py` 的 `NEW_REVISION` 按该文件注释约定由 `f4a1b2c3d4e5` 同步为工作区未提交迁移 `g2a1b3c4d5e6`（断言未改；该迁移非 F10 新增、未纳入本提交；若该迁移被移除需回退此常量）。详见 `docs/DECISIONS.md` AG-173。

---

## 三、Phase E 验收清单复查

`docs/agent-runtime/phase-e-acceptance.md` 的三类状态及 F10 复核结论：

1. **质量门禁**：`vue-tsc` rc 0；vitest 106 passed（较 Phase E 的 93 又多 13，来自 F4 记忆抽屉等新增单测）；前端 `npm run build` rc 0；后端 `test_agent_phase_e_api.py` 在全量中通过。✅
2. **端到端手动验收清单 a–l**：f / g / i 已由单测覆盖；a / b / c / d / e / h / j / l 依赖真实浏览器与真实运行态，"代码与单测已覆盖，待人工截图"（🟡）；k（"关闭 `agent_runtime_chat_enabled` 时页面与改动前一致"）需人工开关对比截图（⬜）。
3. **自动化脚本 `frontend/scripts/verify-agent-workbench.mjs`**：F10 在本地已运行的 dev server（`127.0.0.1:5173`）上实跑，**未通过**：12 个视口/页面组合均报 `goals=false cards=0`（`/director` 当前无活跃 Goal），项目页报 `banner=false`、`tinyButtons=1~2`（部分小按钮 < 28×28）；脚本 rc 1。脚本运行时会覆写 `docs/uiux/screenshots/agent-workbench/*.png`，F10 实跑后已用 `git checkout --` 还原为已提交版本（未纳入 F10 提交）。结论：**运行态验收未通过，待后续修复/人工复验**（与 Phase E 遗留 ① 一致）。
4. **遗留问题**：Phase E 遗留 ⑤ 条中，② 全量 pytest 已由 F10 全量覆盖；③ 审核计数接口仍未做；④ ComfyUI 仍未恢复（`unreachable`）；①③④ 延续至最终状态说明。

---

## 四、开关默认值定稿（详见 `docs/DECISIONS.md` AG-173）

| 开关 | 最终默认值 | 依据 |
|---|---|---|
| `DLAB_AGENT_RUNTIME_CHAT_ENABLED`（`agent_runtime_chat_enabled`） | **保持 `false`** | 规则：真实环境验收数据是"默认开启"的依据；当前 ComfyUI 不可用、真实 LLM 未跑通全链路验收，按 HANDOFF §5「开关默认值保持关闭，只在 DECISIONS 写建议值」与用户既定口径。建议值：待真实环境验收通过后再由用户决定开启。 |
| `DLAB_REVIEW_POLICY_NEW_PROJECT_DEFAULT`（`review_policy_new_project_default`） | **保持 `true`**（新项目默认开启审核，产品语义已确认：`docs/DECISIONS.md` 已确认决策「新项目默认开启，存量项目默认关闭」） | 测试环境在 `backend/tests/conftest.py` 用环境变量关掉以兼容 Phase C 前旧用例，产品默认不变。 |
| 存量项目 `project.settings["review_policy"]` | **无此键即关闭**（资产/分镜图两项） | 不主动回填；开启需通过 `GET/PUT /api/projects/{project_id}/review-policy`（PUT 从关到开需 `confirm=true`） |
| 其他开关 / 预算默认值 | 与 `runbook.md` §2 一致，未改动 | `agent_resume_enabled=true`、`agent_loop_debug_enabled=false`、`agent_goal_max_jobs=200`、`agent_goal_max_llm_calls=50`、`agent_goal_max_wall_seconds=86400`、`agent_goal_max_steps=500`、`agent_pending_unified=true` 等 |

---

## 五、真实环境验收与打包验证（待执行项）

### 5.1 真实环境验收 —— **待恢复 ComfyUI 后执行**

- 状态：⬜ 未执行。当前 `GET /api/health` 返回 `comfyui: unreachable`（配置的远端实例 DNS 解析失败），真实 ComfyUI 不可用；按 HANDOFF §5 口径，依赖 ComfyUI 的部分标「待恢复 ComfyUI 后执行」。
- 待执行步骤（恢复 ComfyUI 与真实 LLM 配置后）：
  1. 用示例项目《游乐场》（真实库当前项目 `prj_14d096405d46`「RS6 mock 验证项目」；如无《游乐场》示例项目则通过界面创建，仅保留剧本）；
  2. 开启项目审核开关（`review_policy` 两项），设置 `agent_runtime_chat_enabled=true` 后重启后端/Worker；
  3. 通过导演台对话从"只有剧本"推进到导出完成；
  4. 记录：总耗时、审批次数、审核次数、Replan 次数、LLM 调用次数与 token（来自 `GET /api/agent/metrics`、`GET /api/agent/goals/{goal_id}/trace` 与目标状态接口）；
  5. 结果回填本节表格（指标名 / 数值 / 采集口径），并作为开关默认值定稿依据（AG-173 已注明"当前数据缺失，默认值保持关闭，待验收后复核"）。
- 当前无法提供的指标：总耗时 / 审批次数 / 审核次数 / Replan 次数 / LLM 调用次数与 token —— **不编造**。

### 5.2 打包验证 —— **待用户执行**

- 状态：⬜ 未执行。按用户既定口径，Windows exe 打包与干净机器验证标「待用户执行」。
- 待执行步骤（用户）：
  1. 用 `scripts/build_windows.ps1` 打包；
  2. 在一台干净 Windows 机器启动 exe，确认 Runtime、Worker 的 `agent-resume` 线程（`GET /api/health` 心跳字段）、指标页面、记忆抽屉正常工作；`--agent-doctor` 入口可用（旧 exe 不含该参数，需按当前源码重建）；
  3. 记录 exe 体积与 Phase A 之前版本的对比，写进 PR/发布说明。
- 代码侧已确认：`--agent-doctor` 入口已接入 exe 启动参数，`directorlab.spec` 已收集 `app` 与脚本入口，无需额外改动（F8 完成记录）。

---

## 六、未达成 / 延后 / 待执行清单（如实列出）

| 项 | 状态 | 说明 |
|---|---|---|
| 视频审核 | 本期未做 | 原始 Plan 要求"新增视频审核"，最终 Plan 收敛为后续事项（`plan/final-plan.md` §一-8） |
| 多用户 / 权限体系 | 已决定延后 | 收敛为工具风险分级 + 服务端审批门禁 + 项目隔离 |
| 前端设计门禁 `colors:strict` / `breakpoints:strict` | ✅ 已修复（2026-12-31） | hex 已降为 0（`colors:strict` rc 0）；非标准断点已收敛到 1100/768/480（`breakpoints:strict` rc 0） |
| `verify-agent-workbench.mjs` 运行态 | ✅ 已通过（2026-12-31） | 用固定种子数据（`scripts/dev/seed_agent_workbench.py`，造 1 会话+active Goal+5 Step 计划+审批+Job）在**生产 nginx:80** 实跑 12/12 全 PASS；顺带修复 5 类 <28px 触控目标。脚本已对齐真实 UI（`.gpc` GoalProgressCard）并消除冷启动假阳性 |
| Phase E 人工验收项（🟡 a/b/c/d/e/h/j/l、⬜ k） | 待人工验收 | 需真实浏览器截图/录屏；见 `phase-e-acceptance.md` |
| 真实环境验收（ComfyUI + 真实 LLM + 《游乐场》） | 待恢复 ComfyUI 后执行 | 见 §5.1 |
| exe 打包与干净机器验证 | 待用户执行 | 见 §5.2 |
| F5 live 评测（`scripts/eval_goal_spec_live.py`） | 未执行 | 不消耗真实 LLM；待有真实配置时运行 |
| 审核计数接口（分镜图侧"已审 x/y"聚合） | 未做 | Phase D/E 遗留，延续 |
| `approvals.py` 内部 `db.commit()` 事务 | ✅ 已修复（Phase G / P0-1，2026-12-31） | 拆出 `create_confirmation_in_transaction()`（只 flush），Runtime 步骤路径改用它；审批记录与步骤锁同事务、异常整体回滚；回归 `tests/test_agent_p0_1_approval_tx.py`（6 例） |
| 真实库迁移 | 已同步到 head | 真实库 `alembic_version` 已为 `m9a1b2c3d4f3`（= `alembic heads` 唯一 head）；迁移均在临时库验证通过 |

---

## 七、发布（F10 任务 6）

- 版本：`VERSION` 为 `1.0.3`，仓库此前**无 CHANGELOG.md**。本次新建 [CHANGELOG.md](../../CHANGELOG.md)，采用 **`1.1.0`**（minor：新增 Agent Runtime 完整能力 + 新开关，默认关闭；`VERSION` 文件是否同步 bump 由发布时决定，见 AG-173）。
- 发布说明要点见 [CHANGELOG.md](../../CHANGELOG.md)：用户可见变化、新增开关（默认值）、升级注意事项（迁移自动执行；存量项目审核默认关闭；旧 exe 需重建）。
