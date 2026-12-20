# 导演台对话能力补全 · 进度文件（PROGRESS）

> 执行计划：《导演台对话能力补全计划.md》（用户只读附件，2026-12-19）
> 当前阶段：Phase A–F 已全部完成；《导演台对话能力补全计划》后续 RS1 剩余部分（统一挂起 + 取消/过期）已完成（2026-12-20，AG-141 ~ AG-145）
> 下一待执行任务：无（待用户复核 `docs/DECISIONS.md` AG-131 ~ AG-145；ComfyUI 恢复后补跑 MV 真机验收；RS2–RS6 待另启，`agent_chat_pipeline_v2` 默认 false）

## 1. 基线

- 实际基线 commit：`23938d4b0ca4da3562b896f5016dae057a5561cc`（`chore(release): 版本号统一到 1.0.1`，Phase A 开工前 HEAD）
- 基线核对：`git log -1 --format=%H` 实测；计划第四节关键文件与函数名（`agent.py::chat`、`agent_tools.py::TOOL_REGISTRY`、`intent_router.py`、`domain_router.py`、`agent_tool_catalog.py`、`config.py`）均存在，与计划「六、源码核验结果」一致。
- 基线测试（Phase F 全量实测，HEAD=`7dadf48` 时）：后端 `python -m pytest -q` → **2627 passed / 3 failed / 47 skipped（890.16s）**；前端 `npx vue-tsc --noEmit` → 退出码 0。
  - 3 个失败均为**基线存量问题**（本次改动未触碰对应文件与迁移，`git diff 23938d4 HEAD` 无相关变更）；**已于 2026-12-19 修复测试本身（见 `docs/DECISIONS.md` AG-140）**：
    1. `tests/test_music_audio_content_type.py::test_wav产物按后缀返回audio_x_wav`、`test_下载模式带附件文件名与正确后缀`：Python 3.12 `mimetypes` 对 `.wav` 返回 `audio/wav`，测试断言 `audio/x-wav`（历史记录见 `docs/series/14-series-v5-implementation-report.md`，属环境差异）。已改为接受 `audio/wav` 或 `audio/x-wav` 任一（两者均为浏览器可播 WAV 类型），用例更名为 `test_wav产物按后缀返回wav音频类型`。
    2. `tests/test_series_novel_migration.py::test_upgrade_downgrade_and_backfill`：断言 alembic head 为 `f5b6c7d8e9f0`，实测 `c9f2a4b8e6d1`（后续提交新增迁移后未同步该常量，基线存量）。已将 `NEW_REVISION` 同步为 `c9f2a4b8e6d1`，并注明新增迁移后需同步。
  - 修复后定向实测：`tests/test_music_audio_content_type.py` + `tests/test_series_novel_migration.py` → **8 passed**。
  - 本次新增测试 21 条（Phase A 7、B 5、C 5、E 4），全部通过；相对基线通过数 2606 → 2627（+21），失败数不变（3，均为基线存量）。

## 2. 阶段状态

| 阶段 | 状态 | 提交 | 说明 |
| --- | --- | --- | --- |
| Phase A 音色克隆 / 自定义音色接入对话 | 已完成 | `f07eb5a` | `agent_voice_tools.py`（6 工具）、`chat/voice_handler.py`、领域 `voice`、`_approve_and_run_voice` 自动放行、`docs/API.md` |
| Phase B 已注册未接线工具补齐 + 文档修正 | 已完成 | `a633de8` | `batch_request_generate` 方案 B（标注预留）；风格修改自由文本拦截 `request_style_update` + 批准后 `run_style_update`；`docs/API.md` 修正 `generate_request → GUIDE` 口径 |
| Phase C 系列续写 / 短剧复用接入对话 | 已完成 | `50e5926` | `series_tools.py`（3 工具）、`chat/series_handler.py`、`agent_tool_catalog` 第四来源 `series`、`render_series_assets` 须审批；短剧复用系列（Q4） |
| Phase D 音乐 / MV 真机验收 | **待恢复 ComfyUI 后执行** | 无代码提交（文档记录） | 只读健康检查 `comfyui=unreachable`，未虚构验收；详见第 3 节 |
| Phase E 审批-执行失败补偿 + 镜头级在途去重 | 已完成 | `7dadf48` | `approvals.mark_task_execution_failed`（`execution_failed` 状态）、`_inflight_shot_job` 前置去重 |
| Phase F 进度/交接文档 + 全量门禁 + 收尾 | 已完成 | `6a0384a` | 本文件、`docs/agent/HANDOFF.md`、`docs/DECISIONS.md` AG-138/AG-139、`docs/API.md` 音频受限说明（Q6） |

最新一次提交：`6a0384a docs(agent): 补齐导演台对话能力补全计划进度与交接文档`（本次提交仅文档，无代码改动；全量门禁结果见第 1 节）。

### 2.1 RS1 剩余部分（2026-12-20，AG-141 ~ AG-145）

- 计划：`docs/refactor/director_chat_turn_restructure_plan_v2.md` RS1；`agent_pending_unified`（默认 `true`，只门控 RS1 三项：过期、非答复放行、通用取消）。
- 实现：新增 `backend/app/services/chat/pending.py`（`PendingRegistry` 四 provider 与去重/多挂起项仲裁）；`build_pending_hint` 改走 registry；`PendingCancelHandler`（priority 15）复用 `video_workflow.is_cancel_request`；音乐阶段 `_updated_at` + TTL 过期；剧本确认卡取消时清 `script_draft`/`wait_revision` 阶段。
- 测试：新增 `backend/tests/test_chat_pending_registry.py` 12 例；定向回归 18 个测试文件 **395 passed / 1 warning / 0 failed（75.37s）**；全部 `tests/test_chat*.py` **402 passed / 1 warning / 0 failed（91.16s）**。
- 未做：RS2–RS6（使用 `agent_chat_pipeline_v2`，默认 `false`，需用户确认后才切默认）；未 push、未开 PR、未改真实数据库/服务/配置。

## 3. Phase D 记录（待恢复 ComfyUI 后执行）

### 3.1 只读检查证据（2026-12-19）

- `GET http://127.0.0.1:8000/api/health` → HTTP 200：`status=degraded`、`database=ok`、`comfyui=unreachable`、`worker=ok`、`disk=ok`、实例状态 `unreachable; enabled=True`。
- 配置读取（只读，未修改）：代码默认 `agent_media_chat_enabled=False`；本地持久化 `backend/data/runtime_settings.json` 中历史值 `agent_media_chat_enabled=true`、`music_tool_enabled=true`、`mv_tool_enabled=true`；`render_mock=False`；`comfyui_base_url` 已配置；`comfyui_instances_json` 未配置。**本次未修改开关或配置文件**，是否在生产打开媒体对话由用户决定（Q2）。
- 既有记录：`docs/agent-media/real-gpu-acceptance.md` 记载 2026-12-10 音乐真机验收已完成 2 次（隔离实例 `mus_cbfbb98deffe` 约 632 秒、60.03s mp3；生产 `mus_3ab921c65f95` 约 339 秒、约 31.4s）；MV 提交被磁盘门禁 507 拦下（3.7G < 5GB），15 秒档位在真机参数卡可用但单段耗时/拼接/成片未验证。`docs/music/音乐模块开发确认文档.md` §11 未勾选项、`docs/music/MV模块开发确认文档.md` §11 开放项保持原样。

### 3.2 ComfyUI 恢复后要做的事

按 `docs/agent-media/real-gpu-acceptance.md` §3 执行：接入确认（`/api/health` 变为 `comfyui: ok`）→ 音乐跑 1 次 → MV 跑 1 次（重点记录 15s 档位单段耗时、拼接耗时、成片参数）→ 截图 → 回填 `real-gpu-acceptance.md` §4 与 `docs/music/*开发确认文档.md` §11。验收通过后是否打开 `DLAB_AGENT_MEDIA_CHAT_ENABLED` 由用户决定。

## 4. 遗留 / 待用户事项

- **待用户执行**：Windows exe 打包（服务器环境无法完成，按计划标记「待用户执行」）。
- **Q2**：`DLAB_AGENT_MEDIA_CHAT_ENABLED` 代码默认保持 `false`；是否打开待用户决定（注意本地 `runtime_settings.json` 存在历史 `true` 值，见 3.1）。
- **Q10**：跨会话并发写入保护未新增（无行锁/乐观锁/互斥锁），仅记录风险，建议确认是否存在真实多会话并发场景后单独立项。
- **Q11**：媒体任务卡死仍为被动检测（用户下次交互时判定），无后台巡检与主动推送，建议与独立音频资产治理一并列入后续计划。
- **Q6**：独立音频 / BGM / 音效资产治理未新建，仅在 `docs/API.md` 第 8 节标注受限现状。
- **待用户复核**：`docs/DECISIONS.md` AG-131 ~ AG-145（均标注「Agent自主决定，待用户复核」）。

## 5. 约束遵守记录

- 未触碰真实业务数据库（测试均用临时 SQLite；健康检查为只读）。
- 未重启 / 停止任何线上服务；未修改 `.env` 或 `data/runtime_settings.json`。
- 未 push 远端、未开 PR；所有阶段本地提交在 `main`。
- 真实 LLM 调用：本次计划内未发起真实 LLM 评测/验收。
