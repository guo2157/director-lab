# 导演台对话能力补全 · 交接说明（HANDOFF）

> 执行计划：《导演台对话能力补全计划.md》（用户只读附件，2026-12-19）
> 进度文件：`docs/agent/PROGRESS.md`
> 自主决定索引：`docs/DECISIONS.md`「导演台对话能力补全计划记录（2026-12-19）」AG-131 ~ AG-145
> 基线：`main@23938d4`

## 1. 已完成什么

| 阶段 | 提交 | 交付 |
| --- | --- | --- |
| Phase A 音色接入对话 | `f07eb5a` | `backend/app/services/agent_voice_tools.py`（`list_voice_profiles` / `list_available_speakers` / `request_voice_clone` / `run_voice_clone` / `request_custom_voice` / `run_custom_voice`）、`backend/app/services/chat/voice_handler.py`（领域 `voice`，对话即授权自动放行 `_approve_and_run_voice`，审批记录留痕）、`domain_router.py` 增 `voice`/`series` 领域、`intent_router.py` 领域白名单、`agent_tools.py` 注册与 `INTENT_TOOL_MAPPING` 追加 |
| Phase B 未接线工具补齐 + 文档修正 | `a633de8` | `batch_request_generate` 采用方案 B（保留循环调用单实体，工具描述与 `docs/API.md` 标注「预留 / 未来 Agent Runtime 批量场景专用」）；`domain_router.parse_style_update_request` + `agent.py::_try_style_update_request` 拦截自由文本风格修改，提交待审申请，批准后 execute 接口分流 `run_style_update`；`docs/API.md` 修正 `generate_request → GUIDE` 描述（区分公共资产自动放行与镜头级人工审批） |
| Phase C 系列续写接入对话 | `50e5926` | `backend/app/services/series_tools.py`（`continue_episode` 免审批、`batch_analysis_series` 免审批、`render_series_assets` 须审批）、`backend/app/services/chat/series_handler.py`（确定性状态机，不调 LLM）、`agent_tool_catalog.py` 第四来源 `series`、`agent.py` execute 接口分流 `render_series_assets`；短剧复用系列能力（Q4），不新增短剧专属接口 |
| Phase D 音乐 / MV 真机验收 | 无代码提交 | ComfyUI 当前不可用（`/api/health` → `comfyui=unreachable`），按计划标记「待恢复 ComfyUI 后执行」，未虚构验收、未改开关 |
| Phase E 异常处理加固 | `7dadf48` | `approvals.mark_task_execution_failed`（仅 approved 生效，置 `execution_failed`、`fail_task`、写审计消息）；`_approve_and_run_generate`/`_approve_and_run_voice` 执行失败调用补偿并回复「已批准但执行失败…可以说『重试』」；`_inflight_shot_job(db, shot_id, job_type)` 在镜头单实体与批量分镜入口前置去重，命中复用已有任务不建审批/Job |
| Phase F 收尾 | `6a0384a` | `docs/agent/PROGRESS.md`、本文件、`docs/DECISIONS.md` AG-138/AG-139、`docs/API.md` 第 8 节音频/BGM/音效受限现状说明（Q6） |
| RS1 剩余（统一挂起 + 取消/过期） | 见最新提交 | `backend/app/services/chat/pending.py`（`PendingRegistry` 四 provider 适配层）、`PendingCancelHandler`（priority 15）、`build_pending_hint` 走 registry、音乐阶段 TTL 过期、多挂起项清单/取消全部、开关 `agent_pending_unified`（默认 true）；测试 `backend/tests/test_chat_pending_registry.py` 12 例，定向回归 18 文件 **395 passed**、全部 `tests/test_chat*.py` **402 passed**（AG-141 ~ AG-145） |

## 2. 正在做什么 / 下一步

- 当前：计划内 Phase A–F 与后续 RS1（统一挂起/取消/过期）均完成并本地提交 `main`，**未 push、未开 PR**（由用户操作）。
- 下一步（按优先级）：
  1. 用户复核 `docs/DECISIONS.md` AG-131 ~ AG-145（均标注「Agent自主决定，待用户复核」）。
  2. ComfyUI 恢复后按 `docs/agent-media/real-gpu-acceptance.md` §3 补跑 MV 真机验收（重点 15s/10s 档位单段耗时与拼接），回填 `real-gpu-acceptance.md` §4 与 `docs/music/MV模块开发确认文档.md` §11；音乐 §11 未勾选项按既有 2026-12-10 实测记录回填。
  3. 验收通过后由用户决定是否打开 `DLAB_AGENT_MEDIA_CHAT_ENABLED`（Q2：代码默认保持 `false`，本次未打开）。
  4. Windows exe 打包：**待用户执行**（服务器环境无法完成，未尝试绕过）。
  5. Q10 跨会话并发写入保护、Q11 媒体任务主动推送、Q6 独立音频/BGM/音效资产治理：本次仅记录，未实现，建议后续独立计划。

## 3. 已知的坑 / 注意事项

- **本地开关持久化值与代码默认值不一致**：`config.py` 默认 `agent_media_chat_enabled=False`，但本地 `backend/data/runtime_settings.json` 中历史值 `agent_media_chat_enabled=true`、`music_tool_enabled=true`、`mv_tool_enabled=true`（本次未修改，按硬停规则不改配置文件）；排查「音乐/MV 对话是否生效」时以运行中 `get_settings()` 为准，勿只看代码默认值。
- **全量测试基线存量失败 3 条（已修复）**（与本次改动无关，未触碰对应文件/迁移）：`test_music_audio_content_type.py` 2 条（Python 3.12 `mimetypes` 对 `.wav` 返回 `audio/wav`，测试断言 `audio/x-wav`）→ 已改为接受 `audio/wav` 或 `audio/x-wav`；`test_series_novel_migration.py::test_upgrade_downgrade_and_backfill` 1 条（断言 alembic head `f5b6c7d8e9f0`，实测 `c9f2a4b8e6d1`）→ 已同步 `NEW_REVISION = "c9f2a4b8e6d1"`。修复后定向 8 passed（见 `docs/DECISIONS.md` AG-140）。后续新增 alembic 迁移时需同步 `NEW_REVISION`。
- **Phase E 状态语义**：`AgentConfirmation.status` 新增取值 `execution_failed`（`String(20)` 普通字段，无需迁移）。仅自动放行路径（`_approve_and_run_generate`/`_approve_and_run_voice`）失败时写入；手工审批 execute 接口失败仍保留「重置 `executed_at` 可重试」原语义。`mark_task_execution_failed` 只处理 `status=approved`，幂等；用户重说「重试」会按同入参新建 pending 审批（pending 幂等复用）。
- **系列目标解析顺序**：显式 `srs_` ID → 会话项目绑定剧集 → 文本中活跃系列名 → 唯一活跃系列；`render_series_assets` 未显式指定资产时自动选未出图且不在途的 active 资产，全部跳过时返回 `status=skipped` 不建 Job。`continue_episode` 创建的是统一 `Task`（`task_type=series_continue`）+ `series_agent` Job，不是 `AgentTask`。
- **Phase C 工具为独立注册表**：`SERIES_TOOL_REGISTRY` 不并入 `TOOL_REGISTRY`，由 `agent_tool_catalog` 作为 `series` 来源统一暴露；`render_series_assets` 批准后必须在 `agent.py` execute 接口按 `confirmation.tool_name` 分流，避免落入 `run_generate` fallback。
- **工作区无关未跟踪文件**：`assets/promo/*` 为任务无关文件，不要 `git add`；提交时只加 `docs/` 等本次相关文件。
- **测试命令**：后端 `cd backend && python -m pytest -q`（全量约 15 分钟，含 8 个打真实 LLM 网关的存量用例，需网关可用；无网关时对应用例可能变慢/失败，判断失败归属前先看是否与本次改动文件相关）；前端 `cd frontend && npx vue-tsc --noEmit`。
- **敏感信息**：本文件与 `PROGRESS.md`、提交说明、日志中严禁写入任何密码、密钥、token、登录凭据；当前文档仅记录路径、提交号、健康检查状态与配置布尔值。

## 4. 硬性约束速查

- 直接在仓库目录工作，不建 worktree/clone；每阶段本地提交 `main`，不 push、不开 PR。
- 仅在以下 4 种情况硬停：可能影响真实业务数据库、重启/停止线上服务、push 远端、修改 `.env` 或 `data/runtime_settings.json`（服务器配置）。
- 依赖 ComfyUI 不可用的步骤标记「待恢复 ComfyUI 后执行」；Windows exe 打包标记「待用户执行」；不得虚构验收。
- 自主决定统一写入 `docs/DECISIONS.md` 并标注「Agent自主决定，待用户复核」。

## 5. RefGen：参考图生图 / 参考图生视频独立调用（2026-12-21）

> 执行计划：《参考图生图_生视频 实现计划.md》（用户只读附件，2026-12-21）
> 基线：`main@5d348702a207f3c8189572c54556842faab53b98`
> 进度文件：`docs/agent/PROGRESS.md` 第 6 节；交付说明：`docs/agent/refgen-quick-video-delivery-20261221.md`
> 决策索引：`docs/DECISIONS.md`「参考图生图 / 参考图生视频独立调用记录（RefGen，2026-12-21）」（RefGen-Q1 ~ Q12、RG-01 ~ RG-12）

### 5.1 已完成什么

| 阶段 | 提交 | 交付 |
| --- | --- | --- |
| P0 无镜头 `generate_clip` 集成测试 + 链式事件防御 | `70fca48` | `executor.py` 链式尾帧/下一环整块仅对 `job.job_type == "generate_clip" and job.shot_id` 执行；`backend/tests/test_quick_clip_shotless.py` 验证无镜头任务 succeeded、clip Asset 文件非空、`job.result.assets`、无 `chain.*` JobEvent |
| P1 Ref2VA 能力声明确认 | `14e4946` | 确认 `wf_video_h3_ref2va_quality_5s/10s` 的 `capabilities.generation_modes` 已含 `reference_to_video`（无需改灌入）；`backend/tests/test_workflow_seeding.py` 锁定 9 槽 param 与 `ref_images.ref_image_0/1` |
| P2 对话快捷视频分支 | `a12b73c` | `agent.py`：`_wants_quick_generation` 视频/音频/管线分流、`_quick_image_attachments`、`_pick_quick_workflow(need_video)`、`_quick_video_reference_slots`、`_quick_video_params`、`_record_quick_generation`、`_try_quick_generate` 视频分支（`job_type=generate_clip`、`shot_id=None`）；`backend/tests/test_quick_video_generate.py` 6 例 |
| P3 前端按钮与附件转存 | `5ca5829` | `MessageStream.vue` + `ArtifactGallery.vue` 图片气泡「用这张图生成视频」；`agent.ts::registerAssetAsAttachment`；`DirectorConsoleView.vue::useImageForVideo` |
| P4 端到端验收 | `f58d626` | 真实 ComfyUI 不可用 → 标注「待恢复 ComfyUI 后执行」；`backend/tests/test_quick_video_mock_chain.py` mock 全链路 + `frontend/src/api/agent.test.ts` 2 例 |
| P5 文档与全量门禁 | 见最新提交 | `docs/agent/PROGRESS.md` 第 6 节、本文件第 5 节、`docs/agent/refgen-quick-video-delivery-20261221.md`、`docs/DECISIONS.md` RefGen 小节 |

### 5.2 当前状态 / 下一步

- 当前：RefGen P0–P5 已全部完成并本地提交 `main`；P4 真实端到端验收按约定标注「待恢复 ComfyUI 后执行」；未 push、未开 PR。
- 全量后端门禁：**2667 passed / 47 skipped / 133 warnings / 1164.32s (0:19:24)**（基线 `5d34870` 实测 2658 passed / 47 skipped / 133 warnings / 1996.01s）；前端 `npx vue-tsc --noEmit` 0、`npm test -- --run` 9 files / 106 tests passed。
- 下一步：
  1. 用户复核 `docs/DECISIONS.md` RefGen-Q1 ~ Q12 与 RG-01 ~ RG-12（RG-10 交互边界建议一并确认）。
  2. ComfyUI 恢复后按 `docs/agent/refgen-quick-video-delivery-20261221.md` §4 补跑真实「文生图 → 点击按钮转存 → 参考图生视频」端到端，回填 PROGRESS 第 6 节与交付说明。

### 5.3 已知的坑 / 注意事项

- 快捷视频分支要求文本含视频关键词（视频/短片/片段/动画）且带图片附件；「用这张图生成视频」按钮不会自动填文案，用户描述若不含这些词将走参考图生图分支（RG-10）。
- `_record_quick_generation` 只在当前事务 `flush`（不 commit），不要改成调用内部 commit 的 `approvals.create/resolve`（会破坏会话事务/seq 重试）；`request_key = f"agc:{confirmation.id}"` 去重依赖该记录。
- 无镜头 `generate_clip` 不注入 width/height/length，由 `_quick_video_params` 补齐（9:16→1088×1920、16:9→1920×1088、1:1→1088×1088，length 5s=124 / 10s=243）。
- 图片快捷生成消息实际由 `ArtifactGallery` 渲染，按钮两处（`MessageStream` 的 `asset-thumb` 与 `ArtifactGallery` 操作区）需保持同步。
- 工作区无关未跟踪文件 `assets/promo/*` 与根目录 `data/` 不要 `git add`。
