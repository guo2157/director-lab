# 唱歌视频功能重构与优化 — 交付报告（2026-12-24）

> 对应计划：《唱歌视频功能重构与优化执行计划》（只读附件）。
> 执行方式：与《数字人口播模块重构与优化执行方案》在同一工作区并发执行；唱歌侧只改唱歌专用文件与已对齐的共享文件，未覆盖未提交改动、未推送远端。
> 相关决策记录：`docs/DECISIONS.md` §「唱歌视频重构与优化（Sing-Video，2026-12-24）」SV-01~SV-06。
> 真实样片验收记录：`docs/sing-video-acceptance.md`（状态：**待真实环境验收**）。

## 1. 提交清单

| 提交 | 内容 |
| --- | --- |
| `d93375a` | `singing.py` 纯 DSP 自适应切点 + 结构化唱歌提示词；新增模板 `sing_h3_ref2va_quality_10s.json`；3 个新测试文件 |
| `4123822` | P0 关键帧确认门禁；P1 提示词/质量模式/音频参考接线；P2 自适应开关与 `keep_bgm` 语义；SV-01~06 决策与验收文档 |
| `43f9cab` | 成片音轨回归测试（段内音轨剥离 + mux 原始完整歌曲） |

## 2. 修改文件与主要改动

| 文件 | 改动 |
| --- | --- |
| `backend/app/mv/service.py` | `complete_keyframes()`：`sing` 与 `mv` 统一停在 `awaiting_keyframe_confirmation`，只有 `confirm_keyframes()` 才进 `generating_segments`；`digital manual` 保留 `awaiting_master_confirmation`、`digital auto` 为显式 opt-in 批量模式；`create_task()` 强制 `audio_ref_enabled=1`（digital/sing）、非 digital `review_mode="auto"` |
| `backend/app/mv/singing.py` | `refine_segment_plan()` / `build_singing_plan()` 自适应切点（停顿>能量谷>节拍>固定回退、H3 合法帧数约束、越界整体回退、`boundary_source/confidence/shift` 与原始切点）；`singing_prompt_fields()` / `build_singing_prompt()` 结构化提示词 + `singing_theme()/parse_singing_theme()`；`analyze_song()` 支持复用 envelope、`lyric_alignment=estimated`；`performance_prompt()` 旧接口不变 |
| `backend/app/mv/workflow.py` | `SING_SEGMENT_TEMPLATES` / `segment_template_for_mode()` / `describe_segment_template()`；`build_segment_workflow(template=...)`；`picture_number(slot)` 对齐模板静态 `<Picture N>` 编号 |
| `backend/app/mv/executor.py` | 唱歌段改用 `build_singing_prompt()`（不再写「精确同步」），按 `mv_sing_quality_mode` 选模板并日志记录模板/模型/LoRA/步数；`<Picture 1>` 提交前按 `picture_number("ref_image")` 对齐；`execute_subtask` 传 `lyric_text` |
| `backend/app/mv/api.py` | 唱歌创建改走 `build_singing_plan()`（受 `mv_sing_adaptive_segments` 控制，默认关），逐切点写日志 |
| `backend/app/core/config.py` | 新增 `mv_sing_quality_mode`（默认 `fast`）、`mv_sing_audio_role`（默认 `reference`）、`mv_sing_adaptive_segments`（默认 `False`），均入 `_PERSISTED_FIELDS` |
| `backend/app/models/mv.py` | `keep_bgm` 注明兼容字段（无导出分支、UI 无开关） |
| `backend/data/workflows/sing_h3_ref2va_quality_10s.json` | 新增非 Turbo 20 步模板（删 LoRA 节点、SigmaShift 直连 UNET、steps 8→20、SelfLift `transition_step` 6→15），默认模板未改 |
| `frontend/src/modules/mv/MvToolView.vue` | 唱歌页文案：关键帧先待确认；1 张融合图优先 / 2 张场景图+角色图顺序（仅文案） |
| `backend/tests/test_sing_keyframe_gate.py` | 新增 8 例：mv/sing 门禁、重复确认 409、关键帧未齐拒绝、重生成需重新确认、worker 恢复保持待确认、digital manual/auto 口径、强制音频参考 |
| `backend/tests/test_sing_pipeline_wiring.py` | 新增 6 例：每段上传自身 `slice_{seq:03d}.wav`、fast/quality 模板选择、结构化提示词字段与 `<Picture 1>`/`<Audio 1>` 最终编号、模板日志描述 |
| `backend/tests/test_singing_prompt.py` | 新增 11 例：字段完整、顺序、引用编号、音频语义、歌词缺失不编造、参数校验、theme 往返 |
| `backend/tests/test_singing_segmentation.py` | 新增 13 例：回退固定、停顿/能量谷/节拍候选、窗口与合法段长约束、多边界连续、真实音频停顿切分、envelope 复用 |
| `backend/tests/test_sing_quality_workflow.py` | 新增 7 例：默认模板仍 Turbo 8 步、新模板非 Turbo 20 步且无悬空连线、H3/audio_vae/ref_audio_0/图片槽位一致、不引入其它视频模型、不被 seeding 入库 |
| `backend/tests/test_sing_audio_mux.py` | 新增 2 例：段内音轨剥离与裁剪、成片 mux 原始歌曲时长 |
| `backend/tests/test_digital_master_confirmation.py` | 更新 `test_sing_task_never_waits_for_master_confirmation`：sing 停关键帧确认而非直接分段生成 |
| `docs/DECISIONS.md` / `docs/sing-video-acceptance.md` | 决策记录与真实样片验收模板 |

## 3. 逐项验收状态

### 3.1 功能验收（计划 §11.1）

| 项 | 状态 | 证据 |
| --- | --- | --- |
| 上传歌曲 / 选择音乐历史 | 通过（既有能力未改） | `test_chat_mv_flow`、`test_mv_e2e_mock` |
| 1 张融合图 / 2 张场景+角色图 | 通过 | 角色清单校验 `test_digital_reference_roles`；前端文案与角色默认值 |
| 2 张图只融合一张母版、全分段复用 | 通过 | `test_digital_two_references_render_one_shared_master` |
| 关键帧完成 → 待确认 | 通过 | `test_sing_keyframe_gate::test_mv_and_sing_stop_at_keyframe_confirmation` |
| 未确认不提交 H3 视频分段 | 通过 | 同上（`claim_next_task/claim_next_subtask` 返回 None） |
| 确认后才开始 H3 分段 | 通过 | `test_sing_confirm_moves_to_segments_once` |
| 重新生成全部关键帧后必须重新审核 | 通过 | `test_sing_regenerate_keyframes_requires_reconfirm` |
| 每段用当前段关键帧 + 当前段音频切片 | 通过 | `test_sing_pipeline_wiring`（上传 `slice_002.wav`、`test_execute_subtask_reads_matching_slice_per_segment`） |
| H3 原生音频参考与 `audio_vae` 连接 | 通过 | `test_mv_audio_reference`、`test_sing_pipeline_wiring` |
| 最终拼接使用原始完整歌曲音轨 | 通过 | `test_sing_audio_mux` |
| 失败分段重试 / 取消 / 历史恢复 | 通过（既有能力回归） | `test_mv_state_machine`、`test_mv_e2e_mock`、`test_sing_keyframe_gate::test_sing_worker_recovery_keeps_awaiting_states` |

### 3.2 技术验收（计划 §11.2）

| 项 | 状态 | 证据 |
| --- | --- | --- |
| 后端状态机测试 | 通过 | 定向组 78 passed（新/改 10 文件）；宽组 167 passed |
| H3 音频参考映射测试 | 通过 | `test_mv_audio_reference`、`test_sing_pipeline_wiring` |
| 唱歌/口播/普通 MV 回归 | 通过 | 宽组含 `digital_*`、`mv_state_machine`、`mv_e2e_mock`、`chat_mv_flow` |
| 前端类型检查 | 通过 | `npx vue-tsc --noEmit` rc 0 |
| 前端相关单测 / 构建 | 通过 | `npx vitest run src/modules/mv` 12 passed；`vite build` rc 0 |
| 自适应分段测试（静音/连续/长音/短音频） | 通过 | `test_singing_segmentation`（固定回退、真实静音、非法段长回退等 13 例） |
| 工作流无悬空节点/无效槽位/错误媒体编号 | 通过 | `test_sing_quality_workflow`（`parse_workflow` 无 errors、无 `["35",0]` 残留、params 顺序与默认模板一致） |
| 未新增第三方口型/人声分离模型依赖 | 通过 | 新模板仅 H3 Ref2VA 模型族；测试锁定无 Wav2Lip/SadTalker/LivePortrait/MuseTalk/SyncLabs 节点 |
| 后端全量 | 见 §5 | 首轮带 ignore 全量 3100 passed / 3 failed（3 个失败来自并发会话迁移 head 常量，复跑 5 passed；被 ignore 的 `test_digital_audio_jobs.py` 4 passed）；无 ignore 全量已重跑（结果见 §5） |

### 3.3 真实效果验收（计划 §11.3）

| 项 | 状态 |
| --- | --- |
| 慢 / 中 / 快各一条真实 H3 样片 | **待真实环境验收**（本机无 GPU、ComfyUI 不可用） |
| Turbo vs 质量模式同输入 A/B | **待真实环境验收** |
| 身份 / 嘴部 / 节奏 / 动作 / 连续性 / 音轨人工评分 | **待真实环境验收**（评分表见 `sing-video-acceptance.md`） |
| 明确生产默认工作流 | 暂定 `fast`（8 步 Turbo，现状默认）；由真实样片决定是否切 `quality` |
| 不以 mock 替代口型结论 | 已遵守：文档与决策均标注未执行真实生成 |

## 4. 与计划的差异 / 自主决定

1. **digital 未改成 `awaiting_keyframe_confirmation`**：并发执行的口播计划已为 digital 建等价人工关口 `awaiting_master_confirmation`（含 `confirm_master` API 与前端确认/重生成）；按「不覆盖并发会话成果」保留该关口，`sing` 按本计划改为关键帧确认。`generating_keyframes → generating_segments` 迁移边只剩 digital auto 一个显式 opt-in 调用方，保留并在 `complete_keyframes` docstring 写明。
2. **新模板文件不带 `wf_` 前缀**（`sing_h3_ref2va_quality_10s.json`）：`seed_builtin_workflows` glob `wf_*.json` 会把它写入 workflow 表并被 `_pick_quick_workflow` 选中，导致 `_quick_video_params` 因无 tier 读不到宽高（实测 3 例 quick_video 失败）；MV 模板本来就按文件名直读。
3. **提示词编号对齐**：`build_singing_prompt()` 用逻辑 `<Picture 1>`，提交前用 `workflow.picture_number("ref_image")`（=2）替换成模板声明编号，再由 `build_segment_workflow` 重排回压缩后的 `<Picture 1>`；否则 `remap_picture_refs` 会把人物定义行整行删掉。
4. **`mv_sing_adaptive_segments` 默认关闭**：按计划「先做可关闭的实验开关」；`mv_sing_quality_mode` 默认 `fast`、`mv_sing_audio_role` 默认 `reference`（A/B 由真实样片决定）。
5. **`keep_bgm`**：保留读写、不实现导出分支，前端不提供开关，模型字段标注兼容字段。
6. **歌词时间轴**：仍为估算（`lyric_alignment=estimated` / 序列化 `alignment_estimated`），仅作提示词上下文，不伪造逐字时间轴。

## 5. 测试命令与结果

```bash
# 定向（唱歌新/改 + 相邻回归）
cd backend && .venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_singing_prompt.py tests/test_singing_segmentation.py \
  tests/test_sing_quality_workflow.py tests/test_sing_keyframe_gate.py \
  tests/test_sing_pipeline_wiring.py tests/test_sing_audio_mux.py \
  tests/test_digital_sing_workflow.py tests/test_digital_master_confirmation.py \
  tests/test_mv_audio_reference.py tests/test_prompt_ref_consistency.py \
  tests/test_workflow_seeding.py
# → 80 passed

# 宽组（含 mv 状态机 / e2e mock / 数字人 / 工作流 / 随手生成 / 对话）
# → 167 passed

# 全量（首轮，因并发会话未完成文件 ignore 1 个）
cd backend && .venv/bin/python -m pytest -q -p no:cacheprovider --ignore=tests/test_digital_audio_jobs.py
# → 3100 passed, 47 skipped, 3 failed（均为并发会话迁移 head 常量断言；复跑该 2 文件 5 passed；被 ignore 文件 4 passed）

# 全量（第二轮，无 ignore）
cd backend && .venv/bin/python -m pytest -q -p no:cacheprovider
# → 3115 passed, 47 skipped, 1 failed（test_series_novel_migration：并发会话在跑测期间新增迁移
#   m8a1b2c3d4f2，alembic head 断言由 l7… 变 m8… 失配；该文件复跑 3 passed）

# 前端
cd frontend && npx vitest run src/modules/mv     # 12 passed
npx vue-tsc --noEmit                              # rc 0
node ./node_modules/vite/bin/vite.js build        # rc 0（built in 14.34s）

# 静态检查
.venv/bin/python -m ruff check app/mv/singing.py tests/test_sing*.py tests/test_singing*.py  # 0 告警
```

## 6. 未完成事项

1. 真实 H3 样片生成与 A/B（慢/中/快 + 双图）——待 ComfyUI / GPU 可用后按 `docs/sing-video-acceptance.md` 执行，回填评分表与默认模式结论。
2. 自适应切点真实音频对比（开关开/关各一条）——同上待真实环境。
3. 与并发口播计划的最终合并验收（其阶段完成后跑一次无 ignore 全量确认）。
