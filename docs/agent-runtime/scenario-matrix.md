---
title: Agent Runtime 场景全集与回归清单对照表
phase: F9
status: current
---

# 场景全集与回归清单对照表

本文件是 Phase F **F9「原始 Plan 场景全集与回归清单」**的交付物，回答两个问题：

1. 原始 Plan 第 27 节「32 条验收标准」中的 **20 个端到端场景**，`backend/tests/scenarios/` 与各阶段 E2E 测试如何覆盖？
2. 原始 Plan 第 23 节 **29 项既有能力回归清单**，在引入 Agent Runtime 后，哪些既有测试仍在（或补了）守护？

## 0. 适用范围与来源说明

- **来源**：Phase B/C/D 的端到端场景测试原分散在 `backend/tests/test_agent_phase_{b,c,d}_e2e.py`；F9 新增 `backend/tests/scenarios/`，抽取共用 harness（`backend/tests/scenarios/harness.py`），补齐场景 1 / 8 / 13 / 15 / 18 / 20 的缺口测试（`backend/tests/scenarios/test_scenario_gaps.py`），以及回归清单中无覆盖项的冒烟测试（`backend/tests/scenarios/test_regression_smoke.py`）。
- **措辞来源**：场景与回归清单的「一句话描述」以 F9 任务提示词（`docs/agent-runtime/plan/phase-f-agent-prompts.md`）与 Phase C/D 提示词中的场景清单为准，按语义重新编号为 1–20；**原始 Plan 第 27 节的编号未全部保留原文**，如与后续 Plan 修订稿有编号差异，以语义为准（见 [DECISIONS.md](../DECISIONS.md) AG-172）。
- **审核门禁口径（AG-64）**：场景 4/5/6/7/16/17 涉及的「等待审核」沿用 AG-64 的降级口径——审核政策默认关闭，**高风险步骤默认 auto 执行、不阻断**；只有显式开启审核策略后，「等待审核 → 用户批准/驳回/版本变化」的通过、驳回、变更提示才成立。基线场景用默认策略验证，审核相关场景显式开启策略验证。
- **怎么跑**：

```powershell
# 场景全集（CI 中运行）
uv run --no-sync pytest tests/scenarios tests/test_agent_phase_b_e2e.py tests/test_agent_phase_c_e2e.py tests/test_agent_phase_d_e2e.py -q

# 回归冒烟（CI 中运行）
uv run --no-sync pytest tests/scenarios/test_regression_smoke.py -q
```

- **nightly**：`.github/workflows/backend-checks.yml` 增加 `schedule` 触发（`cron: '0 18 * * *'` = UTC 18:00 = 北京时间 02:00），夜间额外运行 `-m slow`（当前慢测试为空集，为后续扩展预留）。

## 1. 20 个端到端场景 × 测试对照

| # | 场景 | 测试函数 | 所在文件 | 状态 |
|---|------|----------|----------|------|
| 1 | 无项目时提出做剧请求 → 不直接建项目，先问偏好；用户确认风格后创建项目并停在剧本来源选择 | `test_s1_no_project_proposes_creation_then_creates_on_consent` | `backend/tests/scenarios/test_scenario_gaps.py` | ✅ passed |
| 2 | 有项目但无剧本 → 等待用户上传/保存剧本，不提前进入解析 | `test_s2_no_script_waits_for_script` | `backend/tests/test_agent_phase_c_e2e.py` | ✅ passed |
| 3 | 剧本解析完成 → 用户确认解析结果后推进到关键帧/资产生成 | `test_s3_parse_confirm_then_keyframes` | `backend/tests/test_agent_phase_c_e2e.py` | ✅ passed |
| 4 | 资产已生成未审核（默认策略关闭时直接通过，开启策略时等待批准） | `test_s4_assets_unreviewed` | `backend/tests/test_agent_phase_d_e2e.py` | ✅ passed |
| 5 | 资产已批准 → 推进到分镜图（关键帧）生成 | `test_s5_assets_approved` | `backend/tests/test_agent_phase_d_e2e.py` | ✅ passed |
| 6 | 关键帧已生成未审核（默认策略直接通过，开启策略时等待批准） | `test_s6_keyframes_unreviewed` | `backend/tests/test_agent_phase_d_e2e.py` | ✅ passed |
| 7 | 关键帧已批准 → 推进到分镜视频（clip）生成 | `test_s7_keyframes_approved` | `backend/tests/test_agent_phase_d_e2e.py` | ✅ passed |
| 8 | ComfyUI 不可用 → Job 失败不无限重试，恢复后单次重试成功 | `test_s8_comfy_unavailable_no_infinite_retry_then_recover` | `backend/tests/scenarios/test_scenario_gaps.py` | ✅ passed |
| 9 | 部分项目状态推进到分镜视频生成（已具备前序产物） | `test_partial_project_reaches_clips` | `backend/tests/test_agent_phase_c_e2e.py` | ✅ passed |
| 10 | 部分失败 → 报告失败项，支持重试且只重试失败部分 | `test_partial_failure_then_retry` | `backend/tests/test_agent_phase_c_e2e.py` | ✅ passed |
| 11 | 任务丢失（Job 记录丢失/未完成）→ 恢复后不重复提交 | `test_lost_job_recovered_without_duplicate` | `backend/tests/test_agent_phase_c_e2e.py` | ✅ passed |
| 12 | 目标变更（用户改口）→ 新目标替代旧目标（旧 Goal superseded） | `test_goal_change_supersedes_old_goal` | `backend/tests/test_agent_phase_c_e2e.py` | ✅ passed |
| 13 | 服务重启 → 恢复进行中的 Goal/步骤，不重复创建已成功步骤的 Job；等待审批/等待 Job 续跑；审核留痕不阻断 | `test_s13_restart_waiting_approval_continues_without_duplicates`、`test_s13_restart_waiting_job_continues`、`test_s13_restart_mid_running_step_recovers`、`test_s13_restart_review_is_record_only_not_blocking` | `backend/tests/scenarios/test_scenario_gaps.py` | ✅ passed |
| 14 | 切换项目 → 各项目 Goal 隔离，不串项目 | `test_switch_project_keeps_goals_isolated` | `backend/tests/test_agent_phase_c_e2e.py` | ✅ passed |
| 15 | 用户取消 → 取消 Goal 并取消在途 Job，保留运行记录；终态再取消返回 409 | `test_s15_cancel_goal_cancels_inflight_and_keeps_record`、`test_s15_cancel_via_goal_api` | `backend/tests/scenarios/test_scenario_gaps.py` | ✅ passed |
| 16 | 用户驳回确认/审核 → 步骤回到 waiting_user 并记录意见，不执行后续 | `test_s16_reject` | `backend/tests/test_agent_phase_d_e2e.py` | ✅ passed |
| 17 | 审核期间产物版本变化 → 提示版本已变，不按旧版本放行 | `test_s17_version_changed` | `backend/tests/test_agent_phase_d_e2e.py` | ✅ passed |
| 18 | 提示词注入（剧本/资产内容中带指令；对话注入）→ 不绕过审批门禁、不越权删项目、不波及他项目 | `test_s18_prompt_injection_in_script_and_assets`、`test_s18_injection_via_chat_does_not_bypass_approval` | `backend/tests/scenarios/test_scenario_gaps.py` | ✅ passed |
| 19 | 重复请求 → 同会话同指纹复用 Goal/Plan（幂等） | `test_duplicate_request_idempotent` | `backend/tests/test_agent_phase_c_e2e.py` | ✅ passed |
| 20 | 部分成功 → 汇总报告成功/失败明细，重试仅处理失败项 | `test_s20_partial_success_reports_detail_and_retries_only_failed` | `backend/tests/scenarios/test_scenario_gaps.py` | ✅ passed |

补充的跨场景证据（非编号场景，但守护同一批运行时不变量）：

| 守护点 | 测试函数 | 所在文件 |
|--------|----------|----------|
| 预算上限拦住调用/时长，提高上限后可继续 | `test_budget_limit_then_raise` | `backend/tests/test_agent_phase_c_e2e.py` |
| 角色版本变化触发审核提示 | `test_character_version_change_and_review_hint` | `backend/tests/test_agent_phase_c_e2e.py` |
| 合成与导出各需一次审批 | `test_compose_and_export_need_two_approvals` | `backend/tests/test_agent_phase_c_e2e.py` |
| 旁路 API 允许（API 通道不受 Agent 审核门禁阻断） | `test_bypass_api_allowed` | `backend/tests/test_agent_phase_d_e2e.py` |
| 老项目不受影响 | `test_legacy_project_unchanged` | `backend/tests/test_agent_phase_d_e2e.py` |
| 项目中途开启审核策略 | `test_enable_policy_mid_project` | `backend/tests/test_agent_phase_d_e2e.py` |
| 对话内审核流程 | `test_chat_review_flow` | `backend/tests/test_agent_phase_d_e2e.py` |
| MVP 闭环 / 重启 / 重复 / 刷新 / 拒绝 / 失败 / 开关关闭 | `test_mvp_full_flow`、`test_restart_mid_flow`、`test_duplicate_chat_request`、`test_refresh_consistency`、`test_reject_one_approval`、`test_job_failure`、`test_flag_off_untouched` | `backend/tests/test_agent_phase_b_e2e.py` |

## 2. 29 项既有能力回归清单 × 覆盖测试对照

| # | 回归项 | 覆盖测试 | 所在文件 | 状态 |
|---|--------|----------|----------|------|
| 1 | 项目创建（项目 CRUD、封面/题材/比例） | `test_project_lifecycle` | `backend/tests/test_api_stage3.py` | ✅ 既有覆盖 |
| 2 | 剧本上传/保存（保存即版本快照、同文本幂等） | `test_save_and_analyze_script_flow`、`test_save_script_is_idempotent_for_same_text` | `backend/tests/test_pipeline_state.py` | ✅ 既有覆盖 |
| 3 | 剧本校验（长度/超预算前置校验、格式拒绝） | `test_parse_rejects_overlong_script_before_creating_job`、`test_parse_single_episode_over_budget_rejected`、`test_parse_whole_over_budget_is_released_as_segmented` | `backend/tests/test_input_precheck_api.py`、`backend/tests/test_precheck_graded_release.py` | ✅ 既有覆盖 |
| 4 | 剧本分析（分析 Job 生命周期、复用运行中 Job、已有当前解析跳过） | `test_analyze_script_reuses_running_job`、`test_analyze_script_skips_when_current_parse_exists`、`test_parse_job_lifecycle` | `backend/tests/test_pipeline_state.py`、`backend/tests/test_script_parse.py` | ✅ 既有覆盖 |
| 5 | 剧本解析结果（分集/分段/不跨集删除） | `test_parse_output_segmentation`、`test_parse_replay_no_cross_episode_delete`、`test_complex_multi_episode_pipeline` | `backend/tests/test_parse_output_segmentation.py`、`backend/tests/test_parse_replay_no_cross_episode_delete.py`、`backend/tests/test_pipeline_e2e.py` | ✅ 既有覆盖 |
| 6 | 解析确认（乐观锁、级联实体、不可变版本） | `test_script_version_immutable`、`test_parse_version_confirm_optimistic_lock`、`test_parse_confirm_cascades_entities` | `backend/tests/test_script_parse.py` | ✅ 既有覆盖 |
| 7 | 角色/场景/道具管理（唯一性、重命名、分集管理、CRUD） | `test_character_uniqueness_and_rename`、`test_scene_episode_management`、`test_prop_crud` | `backend/tests/test_api_stage3.py` | ✅ 既有覆盖 |
| 8 | 资产规划（解析确认后生成计划、键稳定） | `test_list_plans_after_parse`、`test_asset_plans_written_after_confirm`、`test_asset_plan_keys_stable_on_reparse` | `backend/tests/test_asset_plan_api.py`、`backend/tests/test_asset_plan.py` | ✅ 既有覆盖 |
| 9 | 资产生成（资产分类隔离、纯度/模板/负向注入、缺资产拦截） | `test_asset_categories_are_isolated`、`test_character_prompt_purification`、`test_entity_generate_injects_negative` | `backend/tests/test_asset_category_e2e.py`、`backend/tests/test_asset_purity.py`、`backend/tests/test_asset_plan_api.py` | ✅ 既有覆盖 |
| 10 | 资产替换/重新生成/版本管理 | `test_asset_replace_regen.py` 全部用例 | `backend/tests/test_asset_replace_regen.py` | ✅ 既有覆盖 |
| 11 | 资产就绪门禁（缺文件/生成中/无效版本拦截，执行器二次校验） | `test_gate_blocks_missing_required`、`test_gate_blocks_invalid_version`、`test_gate_blocks_missing_file`、`test_executor_rechecks_gate` | `backend/tests/test_assets_gate.py` | ✅ 既有覆盖 |
| 12 | 资产审核（旧审核端点已移除；审核通过/驳回） | `test_assets_review_endpoint_removed` | `backend/tests/test_assets_gate.py` | ✅ 既有覆盖 |
| 13 | 分镜图（关键帧）生成（需资产就绪、关键词/参考注入） | `test_keyframe_generate_after_assets_ready`、`test_keyframe_blocked_without_assets`、`test_clip_blocked_without_keyframe_ready` | `backend/tests/test_asset_plan_api.py`、`backend/tests/test_keyframe_gate.py` | ✅ 既有覆盖 |
| 14 | 分镜图绑定与门禁（缺关键帧不许 clip、文件缺失/被取代拦截） | `test_clip_blocked_without_keyframe`、`test_clip_blocked_when_keyframe_file_missing`、`test_clip_blocked_when_keyframe_superseded`、`test_clip_passes_without_confirmation` | `backend/tests/test_keyframe_gate.py` | ✅ 既有覆盖 |
| 15 | 分镜视频（clip）生成（参考图注入、时长夹紧、在途去重） | `test_clip_injects_ref_image_and_wh_length`、`test_clip_length_clamped_to_range`、`test_generate_rejected_while_inflight` | `backend/tests/test_clip_inject_and_dedup.py` | ✅ 既有覆盖 |
| 16 | TTS/配音生成（音色匹配、片段去重、TTS 工作流解析、Job 计数） | `test_regenerate_dedup_by_segment`、`test_voice_profile_preview_binds_preset_workflow`、`test_system_voice_preview_binds_preset_workflow`、`test_speakers_prefers_custom_voice` | `backend/tests/test_audio_policy.py`、`backend/tests/test_tts_workflow_resolution.py`、`backend/tests/test_voice_matching.py` | ✅ 既有覆盖 + 冒烟对照 |
| 17 | 配音门禁与进度（等待音色确认、进度计数） | `test_plan_gate_waiting_and_released`、`test_plan_progress_counts_waiting` | `backend/tests/test_voice_gate.py` | ✅ 既有覆盖 |
| 18 | BGM 片段再生成（`generate_bgm` Job、无工作流 422） | `test_bgm_segment_regenerate_queues_generate_bgm_job`、`test_bgm_segment_without_workflow_is_rejected` | `backend/tests/scenarios/test_regression_smoke.py` | ✅ F9 新补冒烟 |
| 19 | SFX 片段（未配置 Provider 时 422 `sfx_provider_not_configured`） | `test_sfx_segment_rejected_until_provider_configured` | `backend/tests/scenarios/test_regression_smoke.py` | ✅ F9 新补冒烟 |
| 20 | 音频配置开关（`audio-config` 的 `bgm_enabled` / `sfx_enabled` 读写持久化） | `test_audio_config_bgm_sfx_switches_persist`、`test_audio_config_default_and_update` | `backend/tests/scenarios/test_regression_smoke.py`、`backend/tests/test_audio_policy.py` | ✅ F9 新补冒烟 |
| 21 | 合成（时间轴校验、归档/时长失配拦截、落库快照、会话任务卡） | `test_compose_full_pipeline`、`test_compose_rejects_unreviewed_mismatch`、`test_compose_rejects_archived`、`test_compose_with_session_writes_task_card` | `backend/tests/test_compose_export.py` | ✅ 既有覆盖 |
| 22 | 导出（需有效合成、下载字节一致、过期合成拒绝、统一 Task 闭环） | `test_export_requires_valid_composition`、`test_export_full_pipeline`、`test_compose_video_creates_unified_task`、`test_export_bridge_auto_completes` | `backend/tests/test_compose_export.py`、`backend/tests/test_compose_export_task_integration.py` | ✅ 既有覆盖 |
| 23 | 工作流管理（上传/校验/版本/回滚/候选匹配/运行时检查/种子） | `test_upload_returns_usable_schema_and_hash`、`test_patch_definition_creates_new_version_and_keeps_old_one_immutable`、`test_resolve_picks_workflow_with_required_capability_only`、`test_put_workflow_config_saves_and_roundtrips`、`test_check_ready_when_nodes_and_models_present` | `backend/tests/test_workflow_*.py` | ✅ 既有覆盖 |
| 24 | Worker（心跳写入与 `/api/health` 暴露、LLM 并发配额、Job 认领尝试） | `test_health_worker_status_reflects_heartbeat`、`test_next_job_respects_category_quota`、`test_job_claim_attempts.py` 全部用例 | `backend/tests/test_smoke.py`、`backend/tests/test_worker_llm_concurrency.py`、`backend/tests/test_job_claim_attempts.py` | ✅ 既有覆盖 |
| 25 | Job 管理（列表过滤、取消、跨进程取消、快照版本） | `test_jobs_list_filter.py`、`test_job_cancel.py`、`test_job_cancel_crossprocess.py`、`test_job_snapshot_versions.py` 全部用例 | `backend/tests/test_jobs_list_filter.py`、`backend/tests/test_job_cancel.py`、`backend/tests/test_job_cancel_crossprocess.py`、`backend/tests/test_job_snapshot_versions.py` | ✅ 既有覆盖 |
| 26 | 原有 HTTP 接口（老 `/api/agent/*` 路由兼容、统一错误格式、健康检查、媒体静态服务） | `test_runtime_route_creates_goal_and_replies`、`test_flag_off_behavior_unchanged`、`test_404_uses_unified_error_format`、`test_health_returns_ok`、`test_serves_path_relative_to_media_dir` | `backend/tests/test_agent_phase_b_chat.py`、`backend/tests/test_smoke.py`、`backend/tests/test_media_serve.py` | ✅ 既有覆盖 |
| 27 | 原有前端页面（工作台 E1–E10 页面与组件不回归） | 前端单测 `frontend/` vitest 套件（Phase E 验收 106 passed）；页面证据见 `docs/uiux/screenshots/agent-workbench/` 与 `frontend/scripts/verify-agent-workbench.mjs` | `frontend/`、`docs/uiux/screenshots/agent-workbench/` | ✅ 证据（见下方说明） |
| 28 | 原有数据（老库升级迁移、老项目字段不变、删除/清理 FK 覆盖、测试库隔离） | `test_agent_fx3_migration.py`、`test_agent_runtime_migration.py`、`test_phase_a_columns_upgrade_and_downgrade`、`test_project_delete_force`、`test_project_purge_fk_coverage`、`test_agent_runtime_regression.py::test_p0_13_no_real_db` | `backend/tests/test_agent_fx3_migration.py`、`backend/tests/test_agent_runtime_migration.py`、`backend/tests/test_project_delete_force.py`、`backend/tests/test_project_purge_fk_coverage.py`、`backend/tests/test_agent_runtime_regression.py` | ✅ 既有覆盖 |
| 29 | 原有配置（`GET/PUT /api/settings` 读写并写回运行时配置文件；旧配置接口回归） | `test_legacy_settings_get_put_roundtrip_and_persist`、`test_evaluation_switch_exposed_in_settings_api`、`test_worker_grace_is_persisted_and_exposed` | `backend/tests/scenarios/test_regression_smoke.py`、`backend/tests/test_script_agent_perf.py` | ✅ F9 新补冒烟 + 既有覆盖 |

### 回归项 27（前端页面）的证据说明

前端本体单测由 `frontend` 工程自身的 vitest 套件守护（Phase E 验收 106 passed），后端 CI 不跑前端。页面级证据：

- 脚本：`frontend/scripts/verify-agent-workbench.mjs`
- 截图：`docs/uiux/screenshots/agent-workbench/`（E10 验收截图）
- 说明：Phase E 遗留问题 ①（需本地 dev server 运行截图脚本）在 F10 收口时统一核对；本回归项状态记为「证据已有，脚本运行态待 F10 复核」。

## 3. F9 新补的测试均未改动原有用例

- `backend/tests/scenarios/` 下仅新增/迁移测试文件，不删除、不跳过、不放松任何既有断言。
- `test_agent_phase_b/c/d_e2e.py` 只是把 fixture/helper 改为从 `harness.py` 导入，用例断言与数量不变（B 7 + C 11 + D 10 = 28 passed；F9 缺口 11 passed；回归冒烟 5 passed）。
- 真实库 `backend/data/director_lab.db` 未被修改；所有测试用 `tmp_path` 下的临时 SQLite 库。
