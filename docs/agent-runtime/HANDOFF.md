# Agent Runtime 升级 · 交接说明（HANDOFF）

> 本文件面向「接手这项工作的下一位编码 Agent / 用户」。目标是让接手者在 10 分钟内恢复现场，
> 不需要重读全部历史对话。最后更新：2026-11-30（Phase D 的 D0–D10 已完成，下一步 Phase E）。
> **本文件不记录任何密码、密钥或登录凭据。**

## 1. 从哪读起

按顺序读：

1. `docs/agent-runtime/plan/final-plan.md` —— 最终方案；**§五 硬性约束**必须逐条遵守。
2. `docs/agent-runtime/plan/README.md` —— 阶段顺序与门禁。
3. 当前阶段的提示词文件 `docs/agent-runtime/plan/phase-<x>-agent-prompts.md` 开头的「〇、通用上下文」。
4. `docs/agent-runtime/implementation-plan.md` —— 顶部「当前进度」+ 各任务勾选与提交号。
5. `docs/DECISIONS.md` §6「Agent 自主决定（待用户复核）」—— 所有 Agent 自行拍板的决定。

## 2. 工作方式

- 仓库：`/home/ubuntu/director-lab`，后端在 `backend/`（依赖用 `uv` / 已有 `.venv`），前端 `frontend/`。
- 直接在 `main` 上工作；**每个任务一次本地提交**，提交信息以任务号开头，正文含「改了什么 / 如何验证 / 遗留问题」。
- **不推送、不开 PR、不建 worktree。**
- 测试统一用 `cd backend && .venv/bin/python -m pytest -q ...`（非登录 shell 里 `uv` 可能不在 PATH）。
- 每个任务完成时，在同一次提交里更新 `docs/agent-runtime/implementation-plan.md`（勾选 + 提交号）。
- 每个阶段结束：填写该阶段「阶段完成记录」，并按约定格式汇报（阶段 / 提交列表 / 门禁 / 全量 pytest 对比 / 偏离与遗留 / 真实库核对 / 工作区 / 下一步）。

## 3. 自主执行规则

遇到问题自己解决：测试修不好就找根因；提示词与代码不符时以代码为准，选最保守、最符合 final-plan 原则的方案；
必要时可做最小范围外修改；迁移冲突要修到临时库上「升级 → 回退 → 再升级」都干净；
全量失败数不得多于基线，**不得删除、跳过或放宽已有测试**。

### 只有这 4 种情况必须停下

1. 真实库业务数据可能被修改。
2. 需要重启 / 停止 / 重载线上服务。
3. 需要推送到远端。
4. 需要修改服务器配置（`.env`、`data/runtime_settings.json` 等）。

## 4. 环境注意事项

- 线上服务 `director-lab-backend.service` **从该目录运行**（无 `--reload`，模块首次调用读磁盘代码；服务重启时 `app/main.py` 会自动 `alembic upgrade head`）。**不要重启服务**；`main` 上每次提交都必须能导入、测试通过。
- 新迁移只加可空列或新表，必须带 downgrade。
- 真实库 `backend/data/director_lab.db`：**绝不对它执行迁移或写操作**。核对方式只读：
  - `alembic_version` 的版本号；
  - `SELECT sql FROM sqlite_master ORDER BY name` 的结果哈希；
  - 主要业务表行数。
  - 主文件哈希无效（服务在写 WAL）。
- 测试只用临时库；A00/A00b 的守卫（`tests/test_test_isolation.py`、`tests/test_no_real_db_in_tests.py`、`tests/conftest.py`）不得放宽。
- ComfyUI 配置已被用户去掉，LLM 配置仍在；环境有 SOCKS 代理。
- 不打开 `agent_runtime_chat_enabled` 或全局审核开关；需要临时起前后端时用临时数据目录与非默认端口，结束后关闭。

## 5. 用户已做的决定

| 决策 | 内容 |
|---|---|
| 审核门禁 | 项目级开关（`project.settings["review_policy"]`），新项目默认开启、存量默认关闭 |
| Planner 是否用 LLM | 不用；计划由代码按真实进度生成，LLM 只解析目标 |
| `/api/agent/loop/run` | 保留为调试接口（默认关闭），前端不暴露 |
| 多用户权限 | 延后 |
| F5 | 照常运行真实 LLM 评测脚本，LLM 调用 ≤200 次，结果写入 `docs/agent-runtime/eval/` |
| F10 | 只做不依赖 ComfyUI 的部分；其余标「待恢复 ComfyUI 后执行」；Windows exe 打包标「待用户执行」；开关默认值保持关闭，只在 DECISIONS 写建议值 |
| E 阶段 | 做不到的截图 / 人工验收项标「待人工验收」 |
| F6 | 写好 `backend-checks.yml` 并在本地跑通；README 不加徽章 |

## 6. 中断后如何恢复

1. `cd /home/ubuntu/director-lab && git status --short && git log --oneline -20`。
2. 看 `docs/agent-runtime/implementation-plan.md` 顶部「当前进度」：当前阶段、下一个任务、最近提交、最近全量 pytest。
3. 若有未提交改动：先完整审阅 diff（是否属于某个任务、是否完整），补完或按任务提交，**不要直接丢弃**。
4. 若发现「另一个会话仍在写仓库」（文件 mtime 持续变化、有 pytest 进程不是自己起的）：
   先观察（每 60s 检查 `git status --porcelain` 与 mtime，连续 3 次无变化且无其 pytest 进程），再接手；
   超过 10 分钟仍在写，才考虑终止本机上那个会话的进程树（服务器上不要 kill 无关进程）。
5. 恢复后先跑一次相关测试再继续：
   `cd backend && .venv/bin/python -m pytest -q tests/test_agent_runtime_*.py`。

## 7. 当前状态

### Phase C · 状态驱动 Planner（**已完成**：C0 → C10，门禁 C9 全绿）

- 一句话：`/chat` 说清目标阶段后，Planner 按项目**真实进度**只补缺失单元；
  整条链路（解析 → 确认 → 资产 → 分镜图 → 视频 → 合成 → 导出）都走统一工具目录。
- 关键文件：
  - `backend/app/services/goal_spec.py`（GoalSpec：规则优先、LLM 兜底、Pydantic 校验）
  - `backend/app/services/production_dag.py`（阶段定义与 `StageState` 判定，只读）
  - `backend/app/services/planner.py`（`plan_for_goal`：前沿阶段展开 + `stage_expand` 占位）
  - `backend/app/services/agent_tool_catalog.py`（三套注册表的只读门面）
  - `backend/app/services/goal_budget.py`（目标级预算账本）
  - `backend/app/services/artifact_verifier.py`（产物级验证）
- 测试：`backend/tests/test_agent_phase_c_*.py`（137 passed）；门禁 `test_agent_phase_c_e2e.py`（11 passed）。
- 接手注意：
  1. Phase C 的 C0–C8 是**接手用户另一会话的未提交改动**后审阅修正的，修复内容见
     `docs/DECISIONS.md` AG-44 ~ AG-49；
  2. 期间发现另一 Trae 会话也在同一工作区写入（最后写入 2026-11-27 09:57:34），已确认停止；
     接手前务必先看 `git status` 与文件 mtime；
  3. `DLAB_AGENT_RUNTIME_CHAT_ENABLED` **仍未打开**（默认 false），真实渲染链路未验收（ComfyUI 未恢复）。

### Phase D · 人工审核门禁与版本绑定（**已完成**：D0 → D10）

- 已完成：D0 迁移（`d1a2b3c4e5f6`，asset 六个可空列 + 索引）、D1 review_policy（缺键=关闭、新项目默认开、
  草稿关）、D2 asset_review 服务与 `/api/projects/{id}/reviews*`、D3 资产门禁审核分支、D4 keyframe_gate
  （从 generate.py 迁出）、D5 Worker 兜底拦截、D6 Runtime 的 `review_gate` 步骤、
  D7 对话内审核（`chat_review`，`6e20875`）、D8 最小前端支持（`e5fe27b`）、
  D9 端到端场景测试（`32b696a`，10 个场景 10 passed，同时修复 6 处实现缺口）、
  D10 收尾（文档与决策记录，25 条旧用例冲突归零）。
- D8 关键文件：`frontend/src/api/reviews.ts`、`components/assets/{ReviewPanel,ReviewGateAlert}.vue`、
  `components/project/ReviewPolicyPanel.vue`（挂在剧本页风格配置抽屉）、
  `AssetDetailModal/AssetBatchToolbar/AssetStatusBar/AssetCard/ShotCard`、
  `views/project/{AssetsView,StoryboardImagesView,StoryboardView}.vue`；
  后端补充 `progress.py`（`reviewed`）与 `shots.py`（`review_status` / `review_stale`）。
- 测试：`tests/test_agent_phase_d_{migration,policy,review,assets_gate,gate,keyframes,worker_gate,runtime,chat_review,e2e}.py`（九个文件合计 67 passed，其中门禁 `_e2e` 10 passed）。
- 接手注意：
  1. D0–D5 是**接手 Trae 会话的未提交改动**后审阅修正的，修正内容见 `docs/DECISIONS.md` AG-52/AG-53 与 D6 记录；
  2. 全量 pytest 已在 D10 归零：**1830 passed / 0 failed**（492s）。原 25 failed 的根因是
     「新建项目默认开启审核」与 Phase C 时期旧用例冲突；处理方式是在 `tests/conftest.py` 把
     **测试环境**的 `DLAB_REVIEW_POLICY_NEW_PROJECT_DEFAULT` 设为 false（生产默认值仍为 true），
     `tests/test_agent_phase_d_policy.py` 在自己的夹具里显式设回 true，**没有删除、跳过或放宽任何断言**。
  3. `review_gate` 步骤的 `step_key` 用 sha1（不能用内置 `hash()`，逐进程随机化）；
  4. 审核开关**未对任何真实项目打开**，`agent_runtime_chat_enabled` 仍未打开；
  5. 前端无单测框架，D8 只过了 `vue-tsc`；开关开/关截图待人工验收。

### Phase B · 最小可用版本

- 状态：**已完成**（B0 → B11）
- 关键提交：B0 `f3d97e4`、B1 `4f75a3a`、B2 `66c3cd6`、B3 `e7ad13d`、B4 `8ffa690`、B5 `7ca4668`、
  B6 `76c6795`、B7 `84a47fb`、B8 `84cb666`、B9 `a75bafa`、B10 `0a25415`、B11（本提交）
- 门禁：`tests/test_agent_phase_b_e2e.py` 7 个场景全绿；Phase A 的 `test_p0_9_resume_has_caller`
  已从 `xfail` 转正并通过（断言固化「步骤标志位 + 兜底扫描」的真实实现）
- 全量 pytest：1625 passed / 0 failed（Phase A 末 1560 passed / 1 xfailed）
- 开关：`agent_runtime_chat_enabled` 默认 **false** 且线上未打开；关闭时 `/chat` 行为由黄金快照
  `tests/fixtures/chat_baseline_flag_off.json` 固化。**Phase C 完成前不要打开。**
- 遗留问题清单见 `implementation-plan.md` 的「Phase B 遗留问题汇总」（7 条，作为 Phase C/D 输入）。

#### B5 部署注意事项（重要）

- 线上 `director-lab-backend.service` 用 `uvicorn app.main:app` 启动，systemd 单元**未设置**
  `DLAB_WORKER_EMBEDDED`；`app/core/config.py` 默认 `worker_embedded=True`，
  即 **Worker 内嵌在 API 进程**，`run_worker` 随 lifespan 一起启动。
- 因此 B5 新增的 `agent-resume` 守护线程（`app/services/agent_resume.py`）**要等服务下次重启才生效**。
  本轮不重启服务（属于「必须停下」的 4 种情况之一），线程是否启动由部署方在下次重启时自然接管。
- `agent_resume_enabled` 默认 `True`；但 `agent_runtime_chat_enabled` 默认 `False`，
  `/chat` 不会创建 Goal，因此线程即使运行也遇不到任何带标记的步骤——
  `tests/test_agent_phase_b_resume_worker.py::test_chat_flag_off_means_no_marked_steps` 证明这一点。
- 线程每 2 秒 `process_marked`，每 30 秒 `sweep`；异常只记日志，不会让调度主循环退出；
  停止时 `run_worker` 置 stop_event 并 join ≤ 5 秒。

### Phase A · 止血与正确性

- 状态：**已完成**（A00 → A12b；A12b 为回归汇总与文档收尾）
- 关键提交：A00 `0eaac87`、A0 `63b624a`、A12a `f99b886`、A1 `5a54196`、A2 `654a785`、A3 `2223d14`、A4 `4c039a4`、A5 `a6b2348`、A6 `cace2f0`、A7 `e8c2f38`、A8 `8131b61`、A9 `ca0fe1c`、A10 `5e335b1`、A11 `3cc9490`、A12b（本提交）
- 门禁：`tests/test_agent_runtime_*.py` + `tests/test_agent_loop_api.py` 101 passed / 1 xfailed（P0-9 占位）
- 全量 pytest：1560 passed / 1 xfailed / 0 failed（基线 1445 passed / 1 failed）

### Phase E–F

- 状态：见 `implementation-plan.md` 顶部「当前进度」（F0–F8 已完成，F9/F10 待办；以该文件为准）。
- Phase E 前端工作台与 Phase F 的记忆 / 指标 / 评测 / 清理 / 运维文档均已落地，权威文档索引见 [README.md](README.md)。
- 历史资料与 Phase 0 旧稿已归档到 `docs/_archive/`（见 [../_archive/README.md](../_archive/README.md)），不再作为开发依据。