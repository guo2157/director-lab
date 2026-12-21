# 参考图生图 / 参考图生视频独立调用 · 交付说明（RefGen，2026-12-21）

> 执行计划：《参考图生图_生视频 实现计划.md》（用户只读附件，2026-12-21）
> 基线 commit：`5d348702a207f3c8189572c54556842faab53b98`（main）
> 进度文件：`docs/agent/PROGRESS.md` 第 6 节；决策记录：`docs/DECISIONS.md`「参考图生图 / 参考图生视频独立调用记录（RefGen，2026-12-21）」

## 1. 目标与范围

把「参考图生视频」（H3 Ref2VA）接入导演台对话已有的「快捷生成」通道：文本 + 参考图命中视频意图时，不建项目、不等待人工审批，直接落共享草稿项目「随手生成」，创建 `generate_clip`（`shot_id=None`）任务并保留 approved 审批留痕；已生成图片气泡下提供「用这张图生成视频」按钮，把图片重新转存为附件后复用同一条链路。

明确不做（RefGen-Q7 ~ Q9、Q12）：参考图生图改造、FLF2V、纯文字视频（T2V）快捷生成（无参考图继续拒绝回落完整视频流程）、自动「文生图→Ref2VA」链式生成、后端识别历史资产引用、对话内嵌视频播放器。

## 2. 后端实现

### 2.1 意图判定与工作流选择（`backend/app/api/v1/agent.py`）

- `_wants_quick_generation(text, has_refs)`：管线词（`_QUICK_PIPELINE_RE`）或音频词（`_QUICK_AUDIO_RE`：音频/配音/音乐）直接 False；视频词（`_QUICK_CLIP_RE`：视频/短片/片段/动画）返回 `bool(has_refs)`（无参考图继续拒绝）；空文本返回 `bool(has_refs)`；带参考图返回 True；否则按 `_QUICK_IMAGE_RE` 判定（图片快捷生成原行为不变）。
- `_quick_image_attachments(attachments)`：仅 MIME `image/*` 或白名单图片后缀的附件计为参考图，音频等附件不进入快捷通道。
- `_pick_quick_workflow(db, *, need_reference, need_video=False)`：`need_video=True` 时在 `workflow_type == "video"` 已发布工作流中，要求 `capabilities.generation_modes` 含 `"reference_to_video"` 且 `declared_reference_slots` 的 `param` 集合含 `"ref_image"`（排除 FLF2V 等仅首尾帧槽位的工作流），排序 `is_default desc, is_builtin desc, created_at asc`。
- `_quick_video_reference_slots(caps, count)`：过滤 `ref_prev_frame`，`ref_image` 排最前，其余按工作流声明顺序取前 N 个。
- `_quick_video_params(workflow, aspect_ratio)`：从 `MiniMaxH3ReferenceToVideo` 节点读 int `width/height`，经 `orient_frame_size` 按项目画幅旋转（9:16→1088×1920、16:9→1920×1088、1:1→1088×1088），节点含 int>0 `length` 时带上（5s=124 / 10s=243）；读不到时回落 `_QUICK_VIDEO_FALLBACK_WH`。原因：executor 对无镜头 `generate_clip` 不注入 width/height/length，Ref2VA 必填。

### 2.2 Job 创建与审批留痕

- `_try_quick_generate`：`want_video = has_refs and _QUICK_CLIP_RE.search(text)`；视频分支创建 `Job(job_type="generate_clip", shot_id=None, request_key=f"agc:{confirmation_id}")`，`params` 含 `__quick_generate__`/`prompt`/`__media__` 与宽高 length；统一 Task stage 为 `generate_clip` / 「视频生成」，回复含「参考图生视频」；图片分支保持原 `generate_keyframe` 行为。
- `_record_quick_generation`（RefGen-Q5）：同一会话事务内 `db.add + flush`（不 commit）创建 `AgentTask(intent="generate_request", status="completed")` + `AgentConfirmation(kind="tool_approval", tool_name="run_generate", status="approved", comment="对话即授权（随手生成），自动批准", execution_ref=job_id)` + `append_session_message(role="approval", payload={... action:"approved" ...}, emit_event=False)`，返回 confirmation.id；不调用内部 commit 的 `approvals.create/resolve`，AgentTask 置 completed 使 `approvals.list_pending` 不再返回该审批。

### 2.3 执行器（`backend/app/worker/executor.py`）

- 无镜头 `generate_clip` 的 `chain.extracting_last_frame` / `_persist_shot_last_frame` / `_release_chained_next` 整块仅对 `job.job_type == "generate_clip" and job.shot_id` 执行，无镜头任务不写 `chain.*` 事件，也不访问镜头链；镜头视频行为不变。

## 3. 前端实现

- `frontend/src/components/director/MessageStream.vue`：图片缩略图下新增「用这张图生成视频」按钮并 emit `use-image-for-video`，同时把 `ArtifactGallery` 的同名事件转发出去。
- `frontend/src/components/director/ArtifactGallery.vue`：图片 artifact 操作区新增同名按钮（快捷生成图片消息实际由 `ArtifactGallery` 渲染，两处都要有按钮）；`isImage` 含 keyframe。
- `frontend/src/api/agent.ts`：`registerAssetAsAttachment(sessionId, assetId, assetName?)` —— `GET /assets/{id}/file`（blob）→ 构造 `File`（文件名保留白名单后缀，否则按 MIME 补 `.jpg/.webp/.gif/.png`）→ `POST /agent/sessions/{id}/attachments` → 返回附件项。
- `frontend/src/views/DirectorConsoleView.vue`：`useImageForVideo(asset)` 防重复点击、附件上限检查、切换会话保护、写入 `attachments` 并聚焦输入框；不弹二次确认、不追加提示文案（Q11）。

## 4. 测试与验收

| 项 | 文件 / 命令 | 结果 |
| --- | --- | --- |
| P0 无镜头 `generate_clip` 集成测试 | `backend/tests/test_quick_clip_shotless.py` | 通过 |
| P1 工作流能力声明锁定 | `backend/tests/test_workflow_seeding.py` | 通过 |
| P2 分支判断 / 工作流 / 留痕 | `backend/tests/test_quick_video_generate.py`（6 例） | 通过 |
| P4 mock 全链路 | `backend/tests/test_quick_video_mock_chain.py`（1 例） | 通过 |
| P4 前端附件转存单测 | `frontend/src/api/agent.test.ts`（2 例） | `npm test -- --run` 9 files / 106 tests passed |
| 前端类型检查 | `npx vue-tsc --noEmit` | 退出码 0 |
| 全量后端回归 | `python -m pytest -q -p no:cacheprovider` | 2667 passed / 47 skipped / 133 warnings / 1164.32s (0:19:24)（基线 `5d34870` 实测 2658 passed / 47 skipped / 133 warnings / 1996.01s） |
| 真实 ComfyUI 端到端 | 文生图 → 点击按钮转存 → 参考图生视频 | **待恢复 ComfyUI 后执行**（只读探测不可用，见 `docs/DECISIONS.md` RG-11） |

## 5. 已知边界

- 「用这张图生成视频」按钮不预填文案；用户补充描述需包含「视频/短片/片段/动画」等视频关键词才走参考图生视频分支，否则按带参考图的图片快捷生成处理（RG-10，待用户复核）。
- 视频产物沿用现有对话通用资产渲染兜底（非图片类型可点击链接），不新增内嵌播放器（RefGen-Q12）。
- 真实 ComfyUI/H3 环境恢复后按 `docs/agent/PROGRESS.md` 第 6 节待办补跑真实端到端验收。
