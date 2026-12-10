# 音乐与 MV 对话化 · 任务勾选清单

> 计划正文：`docs/agent-media/media-chat-plan.md`（v3 定稿）
> 用法：每完成一项就在同一次提交里勾选，并写上提交号。

## 当前进度

- 当前阶段：**MC9 已完成 + MC7 冒烟与截图补齐（render_mock 分支）+ L43 处理器搬迁完成 + MC8 音乐真机验收完成**；ComfyUI 已恢复（新实例 `plays-mentor-warranties-charm.trycloudflare.com`），音乐真机 2 次（隔离 632s / 生产 339s）均 succeeded；MV 真机因磁盘门禁（余量 3.7G < 5GB）暂缓，待清理后补跑。生产已随迁移升级（`p1a2b3c4d5e0 → q1a2b3c4d5e1`）并经 systemd 重启加载新代码，`/api/health` = healthy，音乐历史页恢复正常。本轮新增 `app/music/executor.py::_execute_mock` 并在 `execute_task` 的 `db.close()` 后按 `settings.render_mock` 分流，无 GPU 环境也能出片；`GET /api/music/tasks/{id}/audio` 改为按后缀推断 MIME（WAV 不再被硬编码成 `audio/mpeg`）。门禁：render_mock 相关新增 13 条测试（基线 2279 → 2292），全量 pytest **2292 passed / 0 failed**（668.00s）；`vue-tsc -b` 通过；MC7 截图 7 张已入 `docs/agent-media/screenshots/`（音乐 4 张 + MV 参数/关键帧/成片 3 张）；MV 侧 mock 链路与音乐侧同样实测闭环，仅 MC8 真机画质与耗时仍待 ComfyUI 恢复
- 基线（2026-12-08，`main@6db2830`）：
  - 后端全量 pytest：**1957 passed / 0 failed**，耗时 584.86s（0:09:44）
  - 前端 `npx vue-tsc --noEmit`：**通过**（无报错输出）
- 真实库：未触碰
- 工作区：起始干净（6db2830），本轮新增 `docs/agent-media/`
- 并发会话：MC0 开始时未见其他会话的未提交改动

## MC0 · 基线和决策落盘（S）

- [x] 记录 `git status` 与最近 20 条提交，按 §3.4 检查其他会话
- [x] 跑全量 pytest 记录基线：1957 passed / 0 failed，584.86s
- [x] 跑 `vue-tsc` 记录基线：通过
- [x] D1–D13 写入 `docs/DECISIONS.md`（AG-65～AG-77，标注用户决定 2026-12-08）
- [x] 创建 `docs/agent-media/`，放入计划、本清单、HANDOFF
- [x] 提交 MC0（`120215b`）

## MC1 · 领域路由和处理器注册化（L）

### MC1a

- [x] 先写 §6.2 回归测试（`test_chat_domain_router.py` 153 条、`test_chat_domain_routing_endpoint.py` 9 条，先红后绿）
- [x] P2 联网搜索只在出现明确联网词时触发（判定收敛到 `chat.domain_router.is_web_search_request`）
- [x] P3 MV 请求不被 `extract_story_name` 截成短剧（领域门在视频工作流之前截走，`extract_story_name` 只在短剧领域被调用）
- [x] P5 统一 `append_session_message()` 取号（视频工作流、联网搜索、待确认裁决、审核门禁、随手生成、直生成六处改为统一取号）
- [x] P18 直生成 / 随手生成 / 项目上下文注入只注册在短剧领域
- [x] 门禁：全量 pytest **2119 passed / 0 failed**（基线 1957 / 0，新增 162 条）
- [x] 门禁：影响的测试集合 215 passed（领域路由 + 端点回归 + 联网搜索 + 视频工作流 + 待确认 + Phase B 对话）

### MC1b

- [x] `services/chat/context.py`（ChatContext：db/session/content/user_msg/attachments/domain_decision/has_pending + domain/project_id 属性；HandlerResult(reply,payload)）
- [x] `services/chat/handlers.py`（ChatHandler 协议 + HandlerRegistry，按领域分组、priority 升序、单处理器异常不影响链路、进程级 registry）
- [x] `services/chat/domain_router.py`
- [x] `services/chat/messages.py`（`append_session_message(..., emit_event)`：取号→flush→可选同事务写 `session.message.created`→刷新 updated_at；不提交事务）
- [x] `chat()` 各分支原样搬成处理器，只保留五步 —— **已完成**。视频工作流 / 随手生成 / 直生成（`chat/drama_handler.py`）与联网搜索（`chat/general_handler.py`）早已由注册表分发；本轮（L43 收尾）把最后三段一并搬进新建的 `services/chat/pre_handlers.py`，按 priority 10 / 20 / 30 顺序执行，与改造前 if 顺序等价：`NextStepDirectHandler`（「下一步」按钮直达）、`PendingConfirmationHandler`（待确认裁决，`match` 只读检查短剧/音乐/MV 三类挂起卡）、`ChatReviewHandler`（对话内审核）。配套改动：`ChatContext` 增加 `action` / `expected_stage` / `request_project_id` / `fast_action` 四个只读字段；`HandlerResult` 增加 `wrap_payload`，标记该分支是否经 `_build_assistant_payload`（改造前只有「下一步」包装过，另两段没有，保留差异以保证返回结构逐字段一致）；`HandlerRegistry.dispatch` 增加 `raise_on_error` 开关，`pre` 领域传 True —— 三段原本是内联代码，异常会直接抛出，不能沿用媒体处理器「单处理器异常不影响链路」的吞异常策略。业务实现仍留在 `agent.py`（`_handle_pending_confirmation` / `_handle_chat_review`），由处理器运行时惰性导入，避免 services 层反向依赖 api 层成为编译期依赖；写消息、提交与返回仍由 `chat()` 统一负责（P5 不变）。门禁：8 个相关测试文件定向 **88 passed**；全量 pytest **2292 passed / 0 failed**（655.70s），与搬迁前完全一致。仍未搬迁：`chat()` 内的意图路由、项目上下文注入、历史窗口、LLM 调用与结果持久化（即「只保留五步」的主干）
- [x] `classify_intent` 输出增加 `domain` 字段（`_INTENT_SYSTEM_PROMPT` 判定段、`_IntentPayload.domain` 默认 drama、`IntentResult.domain` 白名单 {drama,music,mv,general} 回落 drama）
- [x] `video_workflow` 改为读写 v2 的 `drama` 部分，兼容旧数据（`STATE_VERSION=2`，`get_workflow_state` 只返 drama 分区、`set_workflow_state` 只替换 drama 并把内容平铺回顶层；`get/set_focus_domain` 新增；旧数据无 `v` 整体视为 drama 并在首次写入时升级）
- [x] 后台写消息统一取号并发 `session.message.created`（P21、P27 后端部分）：`session_artifacts.write_artifact_message`、`task_orchestrator.write_task_card_message`、`_notify_session_failed` 三处改 `append_session_message(..., emit_event=True)`，`max_seq` 手工取号已清零
- [x] 测试：`test_chat_domain_router.py`（153 条）、`test_chat_handler_registry.py`（9）、`test_chat_seq_allocation.py`（9）、`test_chat_llm_call_budget.py`（6）、`test_chat_domain_branch_scope.py`（10）
- [x] 黄金快照 `tests/fixtures/chat_baseline_flag_off.json`：本轮**无差异**（`test_agent_phase_b_chat.py` 6 条全绿，快照文件未改动），因此 DECISIONS 无需新增差异条目

## MC2 · 待确认卡统一和卡片直达（M）

- [x] `review_confirmation.domain_of()`（延迟导入 `chat.domain_router.domain_of_target_type`，与领域路由共用同一份规则）
- [x] `get_pending` / `list_pending_all` / `build_pending_hint` 增加 `domain` 参数（短剧链路固定传 `drama`）
- [x] 音乐和 MV 卡按任务实际状态判断失效（P14）——**部分完成**：`expire_stale_pending` 已把音乐 / MV 卡排除在 24 小时 TTL 之外（只有短剧卡会过期），按任务实际状态判定需读媒体任务状态，随 MC4 / MC5 接入
- [x] `resolve()` 改为调用方提交事务 + 统一取号（P26）：不再自行 commit，审计消息走 `append_session_message(..., emit_event=True)`
- [x] `PendingResolver.apply()`，对话与按钮两条路径共用（P25）：`chat/pending_resolver.py` 新建；`_handle_pending_confirmation` 与 `POST /reviews/{id}/resolve` 都委托它，按钮路径同样写助手消息并发 `session.message.created`
- [x] 动作扩展：approve / reject / revise / defer / regenerate / cancel / overwrite（`EXTENDED_RESOLUTION_STATUS`）
- [x] `has_pending` 与 `_handle_pending_confirmation` 只看短剧卡（P12）
- [x] 前端确认卡按钮带 `confirmation_id`，卡片显示领域标签：`ReviewTimeline.vue` 组头领域标签 + 待审核卡裁决按钮（通过 / 要改 / 驳回 / 暂缓），`ContextSidebar.vue`、`DirectorConsoleView.vue` 接线；`api/agent.ts` 的 `resolveReview` 字段名修正为 `action`
- [x] 测试：`test_chat_pending_resolver.py`（14 条）、`test_chat_llm_call_budget.py`（6 条）
- [x] 门禁：`test_chat_pending_domain_isolation.py` 通过（6 passed，不通过不得进入 MC4）

## MC2b · 短剧「下一步」（M）

- [x] 后端 `next_step` 动作与阶段到工具的映射
- [x] `expected_stage` 防重复点击
- [x] `ProducerActionBar.vue` 扩展下一步高亮 / 置灰 / 数量与耗时
- [x] 回复下方显示 `next_step` 按钮
- [x] 测试：`test_chat_drama_next_step.py`

## MC3 · 媒体任务桥（M，含 1 次迁移）

- [x] 迁移：`task_stage.ref_type`、`ref_id` + 索引，带回退，临时库验证升级→回退→再升级
- [x] `services/media_task_bridge.py`（attach_media_stage / on_music_status / on_mv_status / on_mv_segment_status）
- [x] 钩子按 §5.3 接入，异常吞掉并记日志
- [x] `reconcile_orphan_tasks` 扩展到媒体任务
- [x] `queue_position` / `eta_seconds`，把短剧队列算进去（P15）
- [x] `session_artifacts` 新增 3 个产物构造函数，去重键扩展（P24），`project_id` 传空（P29）
- [x] `task_payload` / `TaskCard.vue` 支持 music、mv 与空 project_id（P30）
- [x] 前端按 `started_at` / `eta_seconds` 估算进度（P16）
- [x] `DirectorConsoleView.vue` 订阅 `session.message.created`，发送期间事件延后补拉（P27）
- [x] 测试：`test_media_task_bridge.py`（12 条）；既有音乐 / MV 测试全绿

## MC4 · 音乐对话（L）

- [x] `services/chat/music_handler.py`（§7.1）——状态机 idle → lyrics_review → params → submitted；`advance_after_resolution` 由 PendingResolver 复用，按钮与文字路径一致
- [x] 后台写歌词小任务 + 敏感词过滤——统一 Task + 任务卡；LLM 写作 → `check_sensitive` → `insert_lyrics_tags` → 歌词确认卡 + `session.message.created`
- [x] `music_overwrite` 卡——`history_limit_reached` 时开覆盖卡，确认后带 `overwrite_oldest` 重新提交
- [x] 前端 `MusicSongCard.vue`，ArtifactGallery / types.ts / helpers.ts 增加 `music_song`——播放/波形/下载/再来一版/做成 MV，音频清理后显示「已清理」
- [x] 测试：`test_chat_music_flow.py`——自给歌词、Agent 代写、敏感词拦截、覆盖确认、5 轮上限、写歌词成功/失败、提示词注册（9 passed）

- 附带：`music_lyrics_writer` 已登记进 `prompt_registry`（`TASK_LYRICS_WRITING`）；领域门只拦 MV，音乐交给处理器

## MC5 · MV 对话（L）

- [x] `services/chat/mv_handler.py`（§7.2）——状态机 idle → collect → params → submitted；三类确认卡 `mv_params` / `mv_overwrite` / `mv_keyframes`；`advance_after_resolution` 由 PendingResolver 复用，按钮与文字路径一致（P25）
- [x] `mv.service.create_task_from_paths`——音频探测、分段计划、描述生成、切片落盘与建库与 HTTP 共用同一条路径；新增 `commit` 参数，对话路径传 `commit=False`，事务仍由 `chat()` 统一提交（P26）
- [x] `mv_overwrite` 卡；关键帧卡以任务状态为准——`history_limit_reached` 时开覆盖卡；任务离开 `awaiting_keyframe_confirmation` 后旧卡自动失效（P14）
- [x] 音频附件白名单 mp3/wav/flac/m4a/ogg，上限读 `mv_audio_max_bytes`（P28）——后端 `_AUDIO_ATTACH_EXTS` 与图片共用 9 个附件位，音频单独按 `mv_audio_max_bytes`（默认 100MB）校验
- [x] 前端 `ChatComposer` accept 加音频，音频附件显示为小条——accept 增加音频 MIME 与扩展名；音频缩略用音符占位（不伪造波形）；提示文案统一为「图片或音频」
- [x] 音频附件不注入主 LLM 上下文——`_attachment_context` 对音频只留一句事实说明，音轨内容由 MV 流程自行探测
- [x] 前端 `MvKeyframesCard.vue`、`MvOutputCard.vue`（计划中的 `MvKeyframeGrid.vue` 以卡片形式落地）；任务卡由 `sync_mv_task` 按 MV 状态更新状态、进度与文案（关键帧 / 分段 n/m / 拼接），统一任务仍为单阶段 `mv_generate`，未拆成 4 个独立 TaskStage
- [x] 测试：`test_chat_mv_flow.py`——缺音频、缺主题、参数卡、提交挂统一任务、历史已满开覆盖卡、关键帧通过 / 取消、开关关闭（8 passed）
- [x] 门禁：全量 pytest **2219 passed / 0 failed**（≥ 基线 2209）；`vue-tsc` 通过

## MC6 · 串联和混做（M）

- [x] `chain` 字段与 `mv_chain_offer` 卡——`set_music_state` 让 chain 独立于状态机跨阶段保留（显式写 None 才清除）；写歌时按领域判定 `matched=music_chain_mv` 或「MV 名词 + 做成视频」动作记 `{next:mv, theme:画面描述}`；歌曲成功后由 `media_task_bridge.sync_music_task` 调 `music_handler.offer_mv_chain` 发卡（发卡即清意向，钩子提交后不会重复）；接受后 `mv_handler.advance_chain_offer` 用这首歌音频、主题预填直达 MV 参数卡，不重复问音频
- [x] `focus_domain` 切换规则——`set_focus_domain` 增加 `commit` 参数（对话链路传 `commit=False`，事务仍由 `chat()` 统一提交，P26）；`chat()` 把 `focus_domain` 与最近 3 条助手消息的领域一并交给 `decide_domain`，强命中时写焦点；`PendingResolver.apply` 裁决成功后把焦点切到该卡所属领域（按钮与文字路径自动一致，P25）
- [x] 删除会话时提示正在跑的媒体任务——`DELETE /{session_id}` 先查在跑的音乐 / MV 任务：未带 `force` 时返回 409 `session_has_running_media_tasks` 并附 `running_tasks` 列表；带 `force=true` 时先 `mark_cancelled` / `cancel_task` 再删会话，单个任务取消失败不影响删除
- [x] 测试：`test_chat_media_chain.py`——写歌记意向与画面主题、没提 MV 不记、意向跨阶段保留、成功发卡且只发一次、接受直达参数卡、取消停在音乐、裁决后焦点切到音乐、剧本卡与关键帧卡同时挂起只澄清、删除会话被拦下与 force 一并取消（12 passed）
- [x] 门禁：全量 pytest **2231 passed / 0 failed**（≥ 基线 2209）；定向 71 passed

## MC7 · mock 端到端验收（M）

- [x] `test_chat_media_e2e.py`（≥15 场景）——新增 33 个场景，覆盖音乐/MV 单独完成、歌曲串 MV（`mv_chain_offer`）、跨领域混做、刷新恢复、worker 对账、开关关闭、联网搜索只在明确要求时触发、§6.2 全部 7 条误判用例、并发取号、短剧队列排满 ETA、历史满覆盖、确认卡失效重建、删除会话拦截（409 `session_has_running_media_tasks`）、「下一步」连续推进（33 passed）
- [x] 测试过程修出并修掉 3 处真实缺陷：①§6.2 「帮我生成一个小马过河的视频」在音乐焦点下误判到 music/MV——`domain_router._DRAMA_RE` 增加生成视频强规则；②`extract_theme('把刚才那首歌做成视频')` 把指代词当主题——`mv_handler._THEME_NOISE` 增补指代噪声词；③`music_handler._run_lyrics_job` 尾部遗留死代码 `_ = message_id`（未定义变量，让歌词任务在收尾处抛 `NameError` 而回滚）
- [x] 临时数据目录 + 非默认端口手动冒烟，截图入 `docs/agent-media/screenshots/`——**已完成**。原阻塞原因：`app/music/executor.py::execute_task` 不读 `render_mock`，必走 ComfyUI 提交，无 GPU 时必然 `comfy_unreachable`。本次补 `_execute_mock(task_id, snapshot)`：ffmpeg `sine=440` 16kHz 单声道写 `media/music/{task_id}.wav`，时长取 snapshot 或 `music_default_duration_seconds`(60) 并 clamp 到 1.0～`music_max_duration_seconds`(300)，失败走 `_fail(..., mock_render_failed, ...)`，成功前查 `_is_running` 以避免取消后落库；随后 `_probe_duration_ms` + `_make_waveform` + `_update(status=succeeded, progress=1.0, ...)`。冒烟环境：`/root/mc7-smoke`（`smoke.db` + `media/`），后端 8010（`DLAB_DATA_DIR`/`DLAB_MEDIA_DIR`/`DLAB_RENDER_MOCK=true`/`DLAB_AGENT_MEDIA_CHAT_ENABLED=true`，`worker.lock` 隔离），前端 5180（proxy → 8010），alembic 到 `q1a2b3c4d5e1`；链路「写歌 → 歌词确认卡 → 参数确认卡 → 歌曲卡（播放器）」闭环：任务 `mus_6bcfd3abff61` 实测 `/audio` = 200 `audio/x-wav`、`/waveform` = 200 `image/png`，页面 `<audio>` duration=60、readyState=4、无 error。截图 `director_cdp.png`(123273B) / `music_lyrics.png`(136136B) / `music_params.png`(148736B) / `music_song.png`(130083B)，均 1600x1100，由本机 Chrome 9222 CDP 注入 JS 定位卡片后截取（headless 一次性截图在 SPA 上会挂死，已弃用）
- [x] 门禁：pytest 通过数不少于基线、失败 0；`vue-tsc` 通过；工作区干净——全量 pytest **2292 passed / 0 failed**（668.00s，基线 2279）；`vue-tsc -b` 退出码 0；工作区提交后干净
- [x] MV 侧 mock 冒烟（`mv_chain_offer` → 参数卡 → 关键帧 → 分段 → 拼接）——**已完成**。会话 `ags_105aa5dcac65` 复用 `mus_6bcfd3abff61`：发「把这首歌做成 MV，画面是夏日傍晚的街道」直接进 `mv_params_review`，自动取本会话最近成功的歌，未重复问音频；参数卡为 4 段 × 约 15 秒、音频 60 秒。确认后提交 `mv_ff8b0a789189`，关键帧 4 张落 `media/mv/mv_ff8b0a789189/keyframes/keyframe_00{1..4}.png`（任务转 `awaiting_keyframe_confirmation`），关键帧确认后 4 段视频全部 `succeeded` 并拼接成 `mv.mp4`。实测：`mv.mp4` 453413B、duration 60.000000、h264 1312×736 + aac；`GET /api/mv/tasks/mv_ff8b0a789189/output` = 200 `video/mp4` 453413B（`?download=1` 同样 200）；成片消息「MV 生成完成」带 `mv_output` 产物（`video_url` / `download_url`）。截图 `mv_params.png`(151075B) / `mv_keyframes.png`(139678B) / `mv_output.png`(117948B)，均 1600×1100，CDP 复检 `has_end=true`、`videos=1` 且 src 指向该成片端点。附带发现：`POST /api/agent/sessions/{sid}/approvals/{cid}/resolve` 对媒体对话卡会返回 404 `confirmation_not_found`（媒体卡 `agent_confirmation.task_id` 为 NULL，该端点按 `AgentTask.session_id` 校验归属），媒体卡只能走 chat 回复由 `PendingResolver` 裁决，二者不通用

## MC8 · 真实 GPU 端到端验收

- [x] 只读检查 ComfyUI 是否可用——**不可用**。`GET /api/health` 为 `comfyui: unreachable`；直连实例 `/system_stats` 与 `/queue` 均返回 **403**（返回体是 Cloud Studio 门户拦截页而非 ComfyUI 响应），域名解析正常但 8188 隧道后端已下线；`data/comfyui_health.json` 中该实例 `fail_count=11489`、`circuit_open=true`
- [ ] 可用：音乐 + MV 各跑 1 次，写入 `real-gpu-acceptance.md`，回填 MV 文档 §11——**部分完成**。ComfyUI 已于 2026-12-10 16:00 恢复（实例更换为 `plays-mentor-warranties-charm.trycloudflare.com`，ComfyUI 0.48.0、torch 2.14.1+cu130）。**音乐真机已完成 2 次**：隔离实例 `mus_cbfbb98deffe`（完整对话链路，LLM 真实写词，约 632 秒，mp3 320kbps/44.1kHz/立体声/60.03s，`/audio` 与 `/waveform` 均 200）与生产 `mus_3ab921c65f95`（约 339 秒，duration_ms=31399，历史页正常显示）。**MV 真机暂缓**：参数卡正常（5 段 × 约 15 秒，15 秒档位可用），但提交被磁盘门禁拦下（根分区余量 3.7G < `mv_min_free_bytes` 5GB，返回 507），待清理磁盘（`/root/pytest-tmp` 占 3.5G 为最大可清理项）后按 `real-gpu-acceptance.md` §3.3 补跑并回填 MV 文档 §11。实测数据已写入 `real-gpu-acceptance.md` §4（含进度曲线与两个环境问题：`ALL_PROXY=socks5` 使 httpx 健康检查误报 unreachable、生产进程曾跑 12-07 旧代码已随迁移升级重启）
- [x] 不可用：标「待恢复 ComfyUI 后执行」，写操作说明，继续 MC9——已新建 `docs/agent-media/real-gpu-acceptance.md`：记录上述只读证据、`comfy_unreachable` 链路原因（`music/executor.py::execute_task` 不读 `render_mock`），并写明恢复后的完整操作步骤（接入确认 → 音乐 1 次 → MV 1 次 → 6 张截图 → 回填 MV 文档 §11 第 1/2/4/5 条 → 填充实测结果表）

## MC9 · 文档和开关（S）

- [x] 新增 `DLAB_AGENT_MEDIA_CHAT_ENABLED`，默认关闭；关闭时媒体处理器不注册，路由命中回复提示语——`config.py` 默认 `False`；音乐 / MV 处理器从「模块级 import 即注册」改为 `handlers.sync_media_handlers()` 按开关显式注册（幂等），每次 `/chat` 前同步一次，因此经 `PUT /api/settings` 改动免重启生效并持久化到 `runtime_settings.json`；关闭时命中媒体领域直接返回 `route_action=media_chat_disabled`，拦截点在**焦点切换之前**（不写任务、不调模型、不改焦点）。新增 `tests/test_chat_media_switch.py`（19 条），覆盖默认值、持久化白名单、注册表开/关/重复同步、关闭时写歌与 MV 回提示语、关闭不改焦点、不影响普通对话、打开后进入音乐流程、设置接口读写与免重启生效
- [x] DECISIONS 写明开关建议值（真机验收通过后再打开）——新增 **AG-85**（开关默认关闭 + 建议值 + 与 `music_tool_enabled`/`mv_tool_enabled` 的职责边界）与 **AG-86**（为何把 import 即注册改为按开关显式同步、为何拦截点必须在焦点切换前）
- [x] 更新 README、docs/API.md、docs/FRONTEND.md、HANDOFF.md——README 补 env 示例 + 开关职责说明 + 「已知限制」条目；API.md 补 `/chat` 第 7 条媒体分支与 `agent_media_chat_enabled` 读写说明；FRONTEND.md 新增 §5.10.1「媒体对话（音乐 / MV）」；HANDOFF.md 更新基线、开关约束、DECISIONS 引用范围，并新增 §8「当前状态」

**门禁（MC9 收尾复测）**：全量 pytest **2279 passed / 0 failed**（671.14s，上一基线 2264）；`vue-tsc -b` 退出码 0；媒体定向回归 242 passed
