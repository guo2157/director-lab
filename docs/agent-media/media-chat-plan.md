# Director-Lab 导演台：音乐与 MV 对话化

> 日期：2026-12-08　基线：`main@6db2830`　建议放进仓库：`docs/agent-media/media-chat-plan.md`
> 用法：把本文件和 §11 的启动提示词一起交给编码 Agent。Agent 从 MC0 开始按顺序执行，每个阶段结束写阶段报告，然后自动继续。
> 版本记录：v1 首版 → v2 加入全流程排查（P12–P23、D11、D12）→ v2.1 确认审核门禁降级（D13）→ **v3 加入前后端交界问题（P24–P31），定稿**

---

## 0. 目标

用户可以在同一个导演台会话里完成三件事：短剧、音乐、MV。例如说「帮我写一首夏天的歌，做成 MV」，Agent 会依次完成：

1. 写歌词，请用户确认
2. 生成歌曲，在对话里试听
3. 询问是否继续做 MV，确认 MV 参数
4. 生成关键帧，请用户确认
5. 逐段生成视频，拼接成片
6. 在对话里播放和下载

每一步的进度都显示在对话里的任务卡上，由真实状态驱动。同一个会话里，短剧可以通过「下一步」按钮一路推进到导出。

---

## 1. V1 完成标准（Definition of Done）

- [ ] §6.2 列出的误判全部修正，并有回归测试固定
- [ ] 在对话里能单独完成音乐、单独完成 MV，也能把歌曲串到 MV；4 个检查点都能通过文字回复或卡片按钮操作，两种方式的结果一致
- [ ] 任务卡显示的进度和真实状态一致；刷新页面、切换会话、重启 worker 之后都能恢复
- [ ] 歌曲、关键帧组、MV 成片都能在对话里预览和下载；从对话发起的任务也出现在 `/music`、`/mv` 页面的历史里
- [ ] 会话里挂着音乐卡或 MV 卡时，短剧链路的行为和基线完全一致
- [ ] 混合会话里，短答复不会确认错卡（只有一张卡时直接裁决，有多张时问用户）
- [ ] 历史满了能在对话里确认覆盖；被清理的旧产物显示「已从历史中清理」
- [ ] 任务卡上的预计开始时间算进了排在前面的短剧任务
- [ ] 短剧能用「下一步」在对话里一路推进到导出
- [ ] 全量 pytest 通过数不少于基线且失败数为 0，`vue-tsc` 通过，没有改动真实库
- [ ] 在真实 GPU 上从对话端到端跑通音乐和 MV 各 1 次，结果写入 `docs/agent-media/real-gpu-acceptance.md`
- [ ] DECISIONS、README、API、FRONTEND、HANDOFF 已更新；新开关的建议值已写明

---

## 2. 用户已定决策（2026-12-08）

| # | 决策 |
|---|---|
| D1 | 音乐和 MV 在对话框里完成，进度和结果都显示在对话里，复用「统一任务 → 任务事件 → 事件推送 → 任务卡」这条链路 |
| D2 | 先做领域分流（MC1），再接音乐和 MV |
| D3 | 同一个会话可以混做短剧、音乐、MV；会话状态按领域分开存；音乐和 MV 的统一任务 `project_id` 为空 |
| D4 | 歌词可以由用户提供，也可以由 Agent 代写；写前和写后都过敏感词过滤，并出歌词确认卡 |
| D5 | 领域判断顺序：规则 → 上下文 → 模型兜底 → 置信度低就问用户 |
| D6 | 只有一张待确认卡时，短答复直接算它的；有多张时问用户；卡片按钮带卡片 ID 直接裁决 |
| D7 | 音乐和 MV 用独立的对话处理器（确定性状态机），不进 Runtime，也不改 Planner |
| D8 | GPU 排队沿用现有调度：短剧 Job 优先，然后是 MV，最后是音乐；全局同一时间只跑 1 个 MV 工作单元 |
| D9 | 「写首歌再做成 MV」串联执行，中间保留检查点 |
| D10 | 执行方式沿用 Runtime 项目，并加真机验收（音乐和 MV 各 1 次） |
| D11 | MV 历史上限 10 条（音乐 20 条），满了在对话里出覆盖确认卡；淘汰时优先失败记录，其次最旧的已完成记录（2026-12-13 修订，原为 5 条） |
| D12 | 短剧加「下一步」按钮，不打开 Runtime |
| D13 | 审核门禁降级为只留痕是预期行为：对话里不识别审核意见；「下一步」不需要等审核；资产和分镜审核卡不并入待确认卡统一登记 |

**保持不变的既有边界**：
- 音乐和 MV 的产物不进资产库、Job 表、Workflow 表和审核表，也不参与版本化和短剧的合成导出。
- 历史按 `machine_id` 隔离。
- MV 的 15 秒或 10 秒分段档位，按 `docs/music/MV模块开发确认文档.md` §11 的门禁处理。

---

## 3. 硬性约束

### 3.1 工作方式（沿用 `docs/agent-runtime/HANDOFF.md`）

- 直接在 `main` 上工作。每个任务一次本地提交，提交信息以 `MC<n>` 开头，正文写清「改了什么 / 怎么验证的 / 遗留问题」。不推送，不开 PR，不建 worktree。
- 测试命令：后端 `cd backend && .venv/bin/python -m pytest -q`，前端 `cd frontend && npx vue-tsc --noEmit`。
- 全量失败数不能多于基线。已有测试不删除、不跳过、不放宽断言。
- 迁移只加可空列或索引，必须带回退；在临时库上验证「升级 → 回退 → 再升级」都干净。
- 遇到问题自己找根因解决。自主做的决定写进 `docs/DECISIONS.md`，标「Agent 自主决定，待用户复核」。

### 3.2 只有这 4 种情况必须停下

1. 真实库 `backend/data/director_lab.db` 里的业务数据可能被修改
2. 需要重启、停止或重载线上服务
3. 需要推送到远端
4. 需要修改 `.env` 或 `data/runtime_settings.json`

### 3.3 不能打开的开关

`agent_runtime_chat_enabled`、全局审核开关、新开关 `DLAB_AGENT_MEDIA_CHAT_ENABLED`。

### 3.4 并发会话

如果发现另一个会话（比如 Trae）也在写仓库：只读确认，**不终止任何进程**。对方在你上次提交之后改过的文件，视为被对方占用，先避开，优先做不重叠的任务。

### 3.5 文件边界

- **禁止修改**：`services/planner.py`、`services/agent_runtime.py`、`services/goal_spec.py`；资产库和审核的表结构；`worker/scheduler.py` 的调度优先级逻辑；`music/executor.py` 和 `mv/executor.py` 的生成与拼接核心逻辑。
- **只允许在音乐和 MV 的 executor、service 里加钩子、只读函数和 `create_task_from_paths`**，不能改变它们原有的状态机。

---

## 4. 已知问题清单（每条都对应到阶段）

| # | 问题 | 位置 | 对策 | 阶段 |
|---|---|---|---|---|
| P1 | `chat()` 约 960 行，是一条拦截分支链，先命中的分支抢走消息 | `api/v1/agent.py` L2902–3861 | 拆成按领域注册的处理器 | MC1 |
| P2 | 联网搜索正则排在意图路由前面，「查一下第3镜为什么失败」被当成联网搜索 | `agent.py` 搜索分支 | 只有出现明确的联网词才触发 | MC1 |
| P3 | `extract_story_name` 会把「夏日海边的MV」当成短剧故事名 | `video_workflow.py` | 领域路由先把 MV 请求截走；这个函数只在短剧领域调用 | MC1 |
| P4 | GoalSpec 里「视频」对应到短剧的 `clips` 阶段 | `goal_spec.py` | 领域路由保证音乐和 MV 请求进不了 Runtime（不改 GoalSpec） | MC1 |
| P5 | 部分分支用 `max_seq + 2` 取消息序号 | `agent.py` | 统一用 `append_session_message()` 取号 | MC1 |
| P6 | 三套编排加父任务、统一任务双写 | `agent.py` 等 | 本期不合并，只限定作用域 | — |
| P7 | 主 LLM 不调用工具 | `agent.py` §1.5 | 本期不改 | — |
| P8 | 意图分类里没有音乐和 MV | `intent_router.py` | 分类输出增加 `domain` 字段 | MC1 |
| P9 | 统一任务的阶段只能关联 Job | `models/task.py` | `task_stage` 加 `ref_type` / `ref_id` 两列 | MC3 |
| P10 | 产物画廊只认资产库资产 | `ArtifactGallery.vue`、`session_artifacts.py` | 新增 3 种产物类型 | MC3–MC5 |
| P11 | 多张卡靠文本匹配来区分 | `_mentions_pending_target` | PendingResolver | MC2 |
| P12 | 待确认卡的查询只按会话过滤；挂着任何一张卡，`has_pending` 就为真 | `review_confirmation`、`agent.py` | 查询按领域过滤，并加隔离门禁测试 | MC2 |
| P13 | 历史满了返回 409；覆盖时会删掉旧文件；同内容重试会清掉旧产物 | `music/mv service.create_task` | 覆盖确认卡；产物失效时的展示 | MC4、MC5 |
| P14 | 确认卡 24 小时过期，MV 任务却不会过期 | `expire_stale_pending` | 音乐和 MV 卡以任务的实际状态为准 | MC2 |
| P15 | 有短剧 Job 排队时，不会领取 MV 和音乐任务 | `scheduler.py` | 预计开始时间把短剧队列算进去，提交前就提示 | MC3 |
| P16 | 音乐生成和 MV 单段生成过程中没有中间事件 | 两个 executor 的轮询 | 前端按 `started_at` 和 `eta_seconds` 自己估算进度，不写心跳 | MC3 |
| P17 | 一次对话请求里会同步多次调用 LLM；前端聊天请求超时是 180 秒（`stores/agent.ts`） | `agent.py` | 每条消息最多 1 次分类 + 1 次主对话；写歌词改为后台小任务 | MC1、MC4 |
| P18 | 直生成、随手生成、项目上下文注入只看会话有没有绑定项目 | `agent.py` §1.36、§1.37、§1.5 | 只注册在短剧领域 | MC1 |
| P19 | 删除会话时不会取消正在跑的媒体任务 | `delete_session` | 桥接前检查会话是否还在；删除前提示用户 | MC3、MC6 |
| P20 | MV 重启后不续跑，而服务重启时会自动跑迁移 | `mv.recover_interrupted`、`main.py` | 由用户选在没有 MV 运行的时候重启 | MC8 |
| P21 | 后台写消息和对话写回复抢同一个会话的消息序号 | `session_artifacts`、`task_orchestrator` | 都走统一取号函数，并加并发测试 | MC1、MC3 |
| P22 | Runtime 关闭时，短剧一句话只推进一步 | — | 「下一步」按钮 | MC2b |
| P23 | 审核门禁降级为只留痕 | `6db2830` | 预期行为（D13），不处理 | — |
| **P24** | **产物去重键只认 `asset_id`、`composition_id`、`export_id`**，音乐和 MV 产物没有这些字段，会被跳过去重，重试或对账时可能重复写消息 | `session_artifacts._artifact_keys / _notified_artifact_keys` | 去重键扩展为 `ref_id`（任务 ID）加 `phase`/`attempt` | MC3 |
| **P25** | **按钮裁决和文字裁决走的是两条路**：`POST /reviews/{id}/resolve` 只改状态、写审计记录，不推进后续流程，也不写助手消息；推进流程只在文字路径 `_handle_pending_confirmation` 里 | `agent.py::resolve_review` | 两条路径共用 `PendingResolver.apply()`，按钮路径也要写助手消息并发出事件 | MC2 |
| **P26** | `review_confirmation.resolve` 自己调用 `db.commit()`，并用自己的 `_next_seq` 取号 | `review_confirmation.py` | 改成由调用方提交、走统一取号（保持对外行为不变） | MC2 |
| **P27** | **前端只在收到 `artifact.generated` / `task.card.created` 事件时刷新消息，而且正在发送时（`sending`）会直接忽略**；后台写入的确认卡和失败通知没有事件，用户看不到 | `DirectorConsoleView.vue` L369 | 后台写入统一发 `session.message.created`；发送期间收到的事件先记下，发送完成后补拉一次 | MC1（事件）、MC3（前端） |
| **P28** | 附件上传只接受图片（PNG/JPG/WEBP/GIF，最多 9 个，单个 20MB），MV 音频最大 100MB | `upload_attachments`、`ChatComposer.vue` | 单独设音频白名单，大小上限读 `mv_audio_max_bytes`；前端 `accept` 加上音频格式；反向代理的上传大小限制记为部署项 | MC5 |
| **P29** | `write_artifact_message` 把 `project_id` 当必填字符串，并按 Job 合并批次 | `session_artifacts.py` | 媒体产物传空项目，不参与批量合并 | MC3 |
| **P30** | `task_payload` 和 `TaskCard` 没有在 `project_id` 为空、也没有 Job 的情况下测过 | `task_orchestrator.task_payload`、`TaskCard.vue` | 补测试；任务卡增加 `music`、`mv` 两种类型的文案 | MC3 |
| **P31** | `ProducerActionBar.vue` 已经有 8 个静态步骤，其中前 3 步发文字指令，但不知道项目当前进度 | `components/director/ProducerActionBar.vue` | D12 在它上面扩展，不新写组件；它发出的指令文本加进路由测试 | MC2b |

---

## 5. 目标架构

```
POST /api/agent/sessions/{sid}/chat   （ChatRequest 新增可选字段 confirmation_id、action）
 ├─ ① 有卡片 ID 或动作 → PendingResolver.apply() / NextStep.apply()   （和按钮接口共用同一套逻辑）
 ├─ ② DomainRouter → drama | music | mv | general | clarify
 ├─ ③ PendingResolver：只看本领域的待确认卡（1 张就直接裁决，多张就问用户）
 ├─ ④ HandlerRegistry.dispatch(domain)
 │     drama：待确认 / 视频工作流 / 随手生成 / 直生成 / 项目查询 / 意图流程 / Runtime / 主 LLM（附项目上下文）
 │     music：MusicChatHandler　　mv：MvChatHandler
 │     general：联网搜索（只在明确要求时）/ 主 LLM（不附项目上下文）
 └─ ⑤ append_session_message()：统一取号（带重试）、统一 payload；后台写入发 session.message.created

音乐 / MV 的 executor 状态切换
 └─ 钩子 → media_task_bridge → Task / TaskStage(ref_type, ref_id) / TaskEvent → /api/tasks/events → TaskCard
                             └─ 到达终态或检查点 → 写产物消息 / 确认卡 → 事件 → 前端拉取消息 → ArtifactGallery
```

### 5.1 数据（只有 1 次迁移）

- **会话状态**：`AgentSession.workflow_state` 升级为 v2 格式：`{v:2, focus_domain, drama:{…}, music:{stage, task_id, chain}, mv:{stage, task_id}}`。读的时候遇到没有 `v` 字段的旧数据，整体当作 `drama`；写入一律用 v2。`video_workflow.get/set_workflow_state` 只读写 `drama` 这一部分。
- **待确认卡**：复用 `AgentConfirmation(kind="artifact_review")`。
  - `target_type` 新增：`music_lyrics`、`music_params`、`music_overwrite`、`mv_chain_offer`、`mv_params`、`mv_overwrite`、`mv_keyframes`
  - 领域从前缀推出来：`music_*`、`mv_*`，其他都算短剧
  - `get_pending`、`list_pending_all`、`build_pending_hint` 增加 `domain` 参数；`has_pending` 只看短剧卡
  - 音乐和 MV 卡不参与 24 小时过期：读取时如果任务的实际状态已经不需要确认，就把卡标为失效，并告诉用户最新状态
- **迁移**：`task_stage` 新增两个可空列 `ref_type`（取值 `music_task` 或 `mv_task`）和 `ref_id`，加索引 `(ref_type, ref_id)`，带回退。

### 5.2 统一任务的结构和进度

| 领域 | task_type | 阶段 | 进度 |
|---|---|---|---|
| 音乐 | `music` | `music_generate` | 排队中为 0 → 生成中由前端估算，最高 95 → 完成为 100 |
| MV | `mv` | `mv_keyframes` → `mv_keyframe_review` → `mv_segments` → `mv_concat` | 关键帧 0–20（第 i/N 张）→ 等确认时停在 20 → 视频段 20–90（第 i/N 段，段内由前端估算）→ 拼接 90–100 |

- 不新增状态值。等用户确认时用 `status=running` 加 `current_step="waiting_confirmation"` 表示。
- `current_message` 由代码直接写入，例如「关键帧 3/12」「等待你确认关键帧」「视频段 5/12」「拼接中」。
- 进度不写心跳。开始时只写一次 `started_at` 和 `eta_seconds`，前端据此估算并标注「估算」。前端已有的每 10 秒兜底同步保持不变。
- **预计开始时间** = 排在前面的短剧 Job 预计耗时之和 + 排在前面的同类媒体任务 + 自身预计耗时，统一标「约」。
  - 单个 Job 的预计耗时取同类 Job 最近成功耗时的中位数；取不到就用工作流 meta；再取不到就用配置默认值。
  - 实现为 `queue_position(task)` 和 `eta_seconds(task)` 两个只读函数，放在音乐和 MV 各自的 service 里，页面和对话共用。先看 `b4f9c6d` 里 MV 前端已有的字段能不能复用。

### 5.3 桥接纪律

- 钩子写在 service 层的状态切换函数里（`music.executor._update/_fail`，`mv.service` 的状态推进函数以及 `fail_keyframe/fail_segment/fail_concatenation`）。钩子里的异常一律捕获并记日志，不能影响媒体任务本身。
- 没有对应 TaskStage 的媒体任务（也就是从 `/music`、`/mv` 页面发起的）完全不处理。
- 写消息前先确认会话还在、没有归档；不满足时只更新 Task。
- 所有写入都走 `append_session_message()`，并发出 `session.message.created`。
- `reconcile_orphan_tasks` 扩展：媒体任务已经到终态、但对应 Task 还没收尾的，补上。

### 5.4 产物

`session_artifacts` 新增：
- `build_music_artifact`：`kind=music_song`，包含 `audio_url`、`waveform_url`、`title`、`duration_ms`、`download_url`、`ref_id`
- `build_mv_keyframes_artifact`：`kind=mv_keyframes`，包含 `items[{seq, keyframe_url, description}]`、`confirmation_id`、`ref_id`、`attempt`
- `build_mv_output_artifact`：`kind=mv_output`，包含 `video_url`、`duration_ms`、`download_url`、`ref_id`

规则：
- URL 一律用音乐和 MV 模块现有的接口，不伪造资产 ID。
- 去重键为 `(kind, ref_id, attempt/phase)`（P24）。这类产物不参与批量合并，`project_id` 传空（P29）。
- **产物失效**：前端渲染前先查任务；任务不存在或文件返回 404 时，显示「该记录已从历史中清理」。

---

## 6. 领域路由

### 6.1 判断顺序

1. 请求带了 `confirmation_id` → 用这张卡所属的领域。请求的 `action` 是 `next_step` → 短剧。
2. 强规则，命中即确定：
   - **mv**：`MV|mv|音乐视频|音乐短片`；`(把|用).{0,10}(歌|音乐|这首|那首).{0,10}(做|生成|拍|剪)成?.{0,4}(视频|短片|MV)`；本轮上传了音频，并且提到视频或画面
   - **music**：`写(一)?首歌|作曲|编曲|作词|歌词|(生成|做|写).{0,6}(一首|首)?(歌|歌曲|音乐|曲子)`
   - **drama**：`剧本|分镜|第\s*\d+\s*镜|角色|场景|道具|短剧|成片|合成|导出`；`sht_|chr_|scn_|prp_` 这类 ID；`ProducerActionBar` 发出的指令（`保存剧本：`、`分析剧本`、`确认解析结果`）
   - **联网搜索**：只有出现 `联网|上网|网上|百度|谷歌|在线搜索|搜索一下网页` 才走联网
3. 只有弱信号或互相冲突时（例如「配乐」「BGM」「视频」「再来一个」「可以」）→ 看上下文：`focus_domain`、本领域的待确认卡、最近 3 轮对话所属的领域。
4. 仍然判断不了 → 提前调用现有的 `classify_intent`。它的输出已经扩展了 `domain` 字段，并经过 Pydantic 校验，结果放进 `ChatContext` 供后续复用。**不单独再调一次 LLM。**
5. `confidence < 0.7`，或者 LLM 出错 → 问用户：「你是想做短剧、写歌，还是做 MV？」

在短剧焦点下、并且会话绑定了项目时，「配乐」「BGM」按短剧的音频规划处理。「写一首歌当片尾曲」按 music 处理，不会自动挂到短剧上。

### 6.2 必须修正的误判（回归测试固定）

| 输入 | 现在 | 修正后 |
|---|---|---|
| 帮我查一下第3镜为什么失败（会话已绑定项目） | 联网搜索 | 短剧 / 项目查询 |
| 查询一下当前项目进度 | 联网搜索 | 短剧 / 项目查询 |
| 帮我生成一个夏日海边的MV视频 | 新建短剧「夏日海边的MV」 | mv |
| 把刚才那首歌做成视频 | 主 LLM | mv（音频来源取本会话最近一首歌） |
| 联网搜一下 MiniMax Music 3 是什么 | 联网搜索 | 联网搜索（不变） |
| 帮我生成一个小马过河的视频 | 短剧视频工作流 | 短剧视频工作流（不变） |
| 已绑定项目的会话里，聊音乐时说「剩下的都生成」 | 短剧批量生成 | music（或者澄清），不触发短剧 |

---

## 7. 对话流程

### 7.1 音乐（MusicChatHandler）

```
idle
 ├─ 用户给了完整歌词 → 敏感词过滤 → lyrics_review（歌词确认卡）
 └─ 用户只给了主题 → 后台写歌词小任务：对话立刻回复「正在写歌词」并显示任务卡
       → 后台完成：LLM 写歌词 → 过滤 → insert_lyrics_tags → 写歌词确认卡消息并发出事件
lyrics_review：可以 → params ｜ 提修改意见 → 改写（最多 5 轮）｜ 取消 → idle
params：从原话里提取风格、情绪、人声、语言、标题，缺的用默认值，不追问 → 参数确认卡（直接可提交）
可以 → music.service.create_task（写入 machine_id）
       ├─ 返回 409 history_limit_reached → music_overwrite 卡（显示最旧一条的标题和时间）→ 带 overwrite_oldest 重新提交
       └─ 成功 → 创建 Task 和 TaskStage(ref) → 任务卡（排队位次和预计开始时间）
桥接到达终态：
 ├─ 成功 → 歌曲卡（播放、波形、下载、「再来一版」「做成 MV」）；如果有 chain.next=mv → mv_chain_offer 卡
 └─ 失败 → 失败卡（错误码和原因）+ 重试 / 继续等待 / 取消
```

- 写歌词的提示词登记为 `music_lyrics_writer`，超时和重试规则跟音乐模块保持一致。
- 风格描述用 `service.expand_caption` 扩写，段落标签用 `service.insert_lyrics_tags`，不重新实现。
- `music_tool_enabled=false` 时直接告诉用户「音乐工具未启用」。

### 7.2 MV（MvChatHandler）

```
collect：
  音频来源按优先级：本轮上传的音频 > 本会话最近一首成功的歌 > 用户点名的历史歌曲 > 追问
  主题或风格至少要有一个，没有就追问
  参考图：取本轮或上一轮的图片附件，1~3 张，可以没有；没有时必须提示「各段形象可能不一致」
→ mv_params 卡：音频时长、段数 N、预计开始时间和总耗时、风格、参考图缩略图
可以 → mv.service.create_task_from_paths（复用已有的上传校验、复制、指纹和段数计算）
   ├─ 409 history_limit_reached → mv_overwrite 卡（上限 5 条，显示最旧一条的主题和时间）
   ├─ 422 mv_audio_too_long 这类错误 → 原样告诉用户，并给出改法
   └─ 成功 → 创建 Task 和 4 个阶段 → 任务卡
生成关键帧，显示「关键帧 i/N」
awaiting_keyframe_confirmation → 关键帧网格产物 + mv_keyframes 卡
   可以 → keyframes/confirm
   全部重新生成 → keyframes/regenerate（达到 mv_keyframe_max_attempts 后，再出一张二次确认卡，确认后带 force）
   取消 → cancel
   如果关键帧已经在 /mv 页面确认过 → 对话里的卡标为失效，并说明最新状态
生成视频段，显示「视频段 i/N」；某一段失败 → 失败卡 +「重试这一段」
拼接；失败 → 「重试拼接」
完成 → MV 成片卡（播放、下载）
```

### 7.3 串联（D9）

1. 用户说「写首歌再做成 MV」时，音乐状态里记录 `chain={next:"mv", theme:原话里描述的画面}`。
2. 歌曲生成成功后，出一张 `mv_chain_offer` 卡。
3. 用户确认后进入 MV 的 collect 阶段：音频固定用这首歌，主题已预先填好，只追问参考图（可以跳过）。
4. 整个过程共 4 个检查点：歌词、是否继续做 MV、MV 参数、关键帧。

### 7.4 混做和短答复（D3、D6）

- 卡片标题带领域标签：「🎵 音乐」「🎬 MV」「📝 短剧」。
- 收到「可以」「不行」「重来」「再看看」这类短答复时：本领域只有 1 张待确认卡，就直接裁决这张；跨领域有多张，就问「你现在有 2 项待确认：① … ② …，你回复的是哪一项？」，并附上可点击的按钮。
- **按钮和文字共用 `PendingResolver.apply()`**：两条路径都会推进后续流程、写助手消息、发出事件（P25）。
- `focus_domain` 的切换规则：取最近一次被明确命中的领域；用户回复哪张卡，焦点就切到那张卡所属的领域。
- 删除会话时，如果还有正在跑的音乐或 MV 任务，先提示「还有 N 个任务在跑，是否一并取消」。

### 7.5 短剧「下一步」（D12）

- **改造现有组件**：在 `ProducerActionBar.vue` 上扩展。用 `derive_progress` 得到的 `current_stage`，配合 `_STAGE_GUIDANCE` 的阶段映射，算出下一步；高亮下一步，置灰还不能做的步骤，按钮上显示数量和预计耗时，例如「生成 26 张分镜图 · 约 40 分钟」。如果这一步已经在跑，就显示「查看进度」。
- **回复里的按钮**：短剧领域的助手回复，payload 里带上 `next_step` 按钮数据，回复下方显示同一个主按钮。
- **点击时**：发送 `{action:"next_step", project_id, expected_stage}`。后端直接调用对应的流程工具或已有的直生成函数，不经过文本识别。如果 `expected_stage` 和当前实际阶段不一致，就不执行，回复最新阶段和新的按钮。
- 需要审批的操作仍然走原来的审批流程；会占用 GPU 的步骤沿用已有的「在途去重」（409 `job_in_flight`）。不打开 Runtime。

---

## 8. 分阶段任务

> 规模估算：S 约半天，M 约 1 天，L 约 2 天（按编码 Agent 连续执行算，不含真机等待时间）。每个阶段的门禁默认是：全量 pytest 通过数不少于基线，失败数为 0（或不多于基线）；涉及前端的阶段，`vue-tsc` 要通过。

### MC0 · 基线和决策落盘（S）

- `git status` 和最近 20 条提交日志；按 §3.4 检查有没有其他会话在写仓库。
- 跑全量 pytest 和 `vue-tsc`，记录基线：通过数、失败数、耗时。
- 把 D1–D13 写进 `docs/DECISIONS.md`，标「用户决定（2026-12-08）」，编号接在 AG-64 后面。
- 新建 `docs/agent-media/`，放入本计划和 `implementation-plan.md`（任务勾选清单，顶部写「当前进度」）、`HANDOFF.md`。
- **门禁**：基线已记录，工作区干净。

### MC1 · 领域路由和处理器注册化（L）

拆成两次提交：
- **MC1a**：先写 §6.2 的回归测试（这时预期失败），再修 P2、P3、P5、P18。
- **MC1b**：处理器注册化。

具体任务：
- 新建 `services/chat/` 目录，包含：
  - `context.py`：`ChatContext`
  - `handlers.py`：`ChatHandler` 协议（字段 name / domain / priority / match / handle）和 `HandlerRegistry`
  - `domain_router.py`
  - `messages.py`：`append_session_message(..., emit_event: bool)`
- 把 `chat()` 的各个分支**原样搬成**处理器，顺序和行为都不变。`chat()` 只保留五步：持久化用户消息 → 卡片或动作直达 → 领域路由 → 分发 → 写助手消息。
- `classify_intent` 的输出增加 `domain` 字段（同步改提示词 `agent_intent_system` 和校验），分类结果放进 `ChatContext` 复用（P17）。
- 视频工作流、随手生成、直生成、项目上下文注入，只注册在短剧领域（P18）。
- `video_workflow` 改为读写 v2 格式下的 `drama` 部分，兼容旧数据。
- 后台写消息的路径（`session_artifacts.write_artifact_message`、`task_orchestrator` 里的各个通知函数）改用统一取号，并发出 `session.message.created`（P21、P27 后端部分）。

测试：
- `test_chat_domain_router.py`：至少 60 条中文说法，包含 §6.2 全部用例、`ProducerActionBar` 发出的指令、混合会话的上下文用例。
- `test_chat_handler_registry.py`
- `test_chat_seq_allocation.py`：对话写入和后台写入并发。
- `test_chat_llm_call_budget.py`：每条消息最多 1 次分类 + 1 次主对话。
- `test_chat_domain_branch_scope.py`
- 黄金快照 `tests/fixtures/chat_baseline_flag_off.json`：只允许 §6.2 里那些用例的结果发生变化，每一条变化都要写进 DECISIONS。

### MC2 · 待确认卡统一和卡片直达（M）

- `review_confirmation`：
  - 增加 `domain_of()`
  - `get_pending`、`list_pending_all`、`build_pending_hint` 增加 `domain` 参数
  - 音乐和 MV 卡按任务实际状态判断是否失效（P14）
  - `resolve()` 改为由调用方提交事务、走统一取号，对外行为保持不变（P26）
- 新建 `PendingResolver.apply(confirmation, action, comment)`，`chat()` 和 `/reviews/{id}/resolve` 两条路径都调用它；按钮路径也要推进流程、写助手消息、发出事件（P25）。
- resolve 的动作扩展到：`approve / reject / revise / defer / regenerate / cancel / overwrite`，并按 `target_type` 分发到对应领域的处理器。
- `has_pending` 和 `_handle_pending_confirmation` 只看短剧卡（P12）。
- 前端：确认卡按钮带上 `confirmation_id`，卡片显示领域标签。

测试：
- `test_chat_pending_resolver.py`：单卡、多卡、跨领域、失效、按钮和文字路径结果一致。
- **门禁测试** `test_chat_pending_domain_isolation.py`：会话里挂着歌词卡或关键帧卡时，剧本确认、视频工作流、直生成的行为都和基线一致。**这条不通过，不能进入 MC4。**

### MC2b · 短剧「下一步」（M）

- 按 §7.5 实现：后端 `next_step` 动作、阶段到工具的映射、`expected_stage` 防重复点击；前端改造 `ProducerActionBar.vue`，并在回复下方显示 `next_step` 按钮。
- 测试 `test_chat_drama_next_step.py`：
  - 剧本确认之后连续点击，一路推进到资产阶段（用 mock）
  - 阶段已经变化时拒绝执行
  - 需要审批的操作仍然走审批
  - Runtime 开关打开和关闭时结果一致

### MC3 · 媒体任务桥（M，含 1 次迁移）

- 迁移：`task_stage.ref_type`、`ref_id` 两个可空列和索引，带回退，在临时库上验证。
- `services/media_task_bridge.py`：`attach_media_stage`、`on_music_status`、`on_mv_status`、`on_mv_segment_status`，按 §5.2 的进度映射推进。
- 钩子按 §5.3 的纪律接入；`reconcile_orphan_tasks` 扩展到媒体任务。
- 实现 `queue_position`、`eta_seconds`，并把短剧队列算进去（P15）。
- `session_artifacts` 新增 3 个产物构造函数，去重键扩展（P24），`project_id` 传空，不参与批量合并（P29）。
- `task_payload` 和 `TaskCard.vue` 支持 `music`、`mv` 两种任务类型，以及 `project_id` 为空的情况（P30）；前端按 `started_at` 和 `eta_seconds` 估算进度（P16）。
- 前端 `DirectorConsoleView.vue`：订阅 `session.message.created`；发送期间收到的事件先记下，发送完成后补拉一次消息（P27）。

测试：
- `test_media_task_bridge.py`：用 mock 跑完音乐和 MV 的完整状态序列，检查：
  - 事件顺序正确，进度只增不减
  - 产物只写一次（包括重试和对账的情况）
  - 钩子抛异常不影响媒体任务
  - 从页面发起的任务不受影响
  - 会话已删除或归档时，不写消息
  - 并发取号不冲突
  - 预计开始时间算进了短剧队列
- 音乐和 MV 已有的测试全部通过，包括 `b9efeec` 的 MV mock 端到端测试。

### MC4 · 音乐对话（L）

- `services/chat/music_handler.py`（按 §7.1）、后台写歌词小任务、敏感词过滤、`music_overwrite` 卡。
- 前端：`MusicSongCard.vue`（播放、波形、下载、再来一版、做成 MV；产物失效时显示「已清理」）；`ArtifactGallery`、`director/types.ts`、`helpers.ts` 加上 `music_song` 类型。
- 测试 `test_chat_music_flow.py`：
  - 用户自己给歌词 / Agent 代写，两条路径都覆盖
  - 修改轮次达到上限
  - 参数取默认值
  - 历史满了，确认覆盖
  - 写歌词失败
  - 生成成功 / 失败 / 重试 / 继续等待 / 取消

### MC5 · MV 对话（L）

- `services/chat/mv_handler.py`（按 §7.2）、`mv.service.create_task_from_paths`、`mv_overwrite` 卡、关键帧卡以任务状态为准。
- 附件（P28）：
  - 后端单独设一个音频白名单：`mp3/wav/flac/m4a/ogg`，大小上限读 `mv_audio_max_bytes`，图片的限制保持不变
  - 前端 `ChatComposer` 的 `accept` 加上音频格式，音频附件显示为一个小条，不显示成缩略图
  - 音频附件不注入主 LLM 的上下文
- 前端：`MvKeyframeGrid.vue`（网格、看大图、可以、全部重新生成）、`MvOutputCard.vue`；任务卡显示 4 个阶段和「i/N · 排队位次 · 预计耗时」；没有参考图时给出提示。
- 测试 `test_chat_mv_flow.py`：
  - 三种音频来源
  - 缺少主题时追问
  - 音频过长返回 422
  - 历史满了，确认覆盖
  - 关键帧确认、全部重新生成及其次数上限
  - 隔天再回复关键帧卡
  - 关键帧已在页面上确认过，对话卡失效
  - 单段失败后重试、拼接失败后重试、取消
  - 音频附件的格式和大小校验

### MC6 · 串联和混做（M）

- 按 §7.3 和 §7.4 实现：`chain` 字段和 `mv_chain_offer` 卡、`focus_domain` 的切换、删除会话时的提示。
- 测试 `test_chat_media_chain.py`：
  - 一句话走完整条链路，4 个检查点都覆盖（mock）
  - 剧本卡和关键帧卡同时挂着时收到短答复
  - 切换焦点后说「再来一版」，指向正确的对象

### MC7 · mock 端到端验收（M）

- `test_chat_media_e2e.py`，至少 15 个场景：
  - 音乐单独完成、MV 单独完成、歌曲串到 MV、跨领域混做
  - 刷新页面后恢复、worker 重启后对账
  - 开关关闭时的行为
  - 联网搜索只在明确要求时才触发
  - §6.2 全部误判用例
  - 并发取号
  - 短剧队列排满时的预计开始时间
  - 历史满了覆盖
  - 确认卡失效后重建
  - 删除会话后不再写消息
  - 用「下一步」连续推进
- 用临时数据目录、非默认端口起一套前后端，手动冒烟一遍，截图放进 `docs/agent-media/screenshots/`；做不到的标「待人工验收」，结束后关闭这套临时服务。
- **门禁**：全量 pytest 通过数不少于基线，失败数为 0；`vue-tsc` 通过；工作区干净。

### MC8 · 真实 GPU 端到端验收（需要 ComfyUI）

- **前提，由用户负责**：
  - 恢复 ComfyUI，并部署好 MiniMax Music 3 和 H3 Ref2VA 的权重
  - 选一个没有 MV 在跑的时间重启服务，加载新代码和迁移（P20）
  - 反向代理的上传大小限制要不小于 100MB（P28）
- 编码 Agent 先**只读检查** ComfyUI 是否可用：
  - 不可用：标「待恢复 ComfyUI 后执行」，把下面的步骤写成用户可以照着做的操作说明，然后停在这一项。
  - 可用：新建一个验收会话，按顺序执行：
    1. 「写一首 30 秒左右、轻快的夏日歌曲」→ 确认歌词 → 生成 → 在对话里试听
    2. 「把这首歌做成 MV，海边日落，清新风格」，附 1 张参考图 → 确认关键帧 → 逐段生成 → 拼接 → 在对话里播放
- 记录每个阶段的实际耗时、显存峰值（能拿到的话）、事件时间线，以及进度和实际状态是否一致，写入 `docs/agent-media/real-gpu-acceptance.md`。实测耗时同时回填 MV 文档 §11。

### MC9 · 文档和开关（S）

- 新增开关 `DLAB_AGENT_MEDIA_CHAT_ENABLED`，代码里默认关闭。关闭时，音乐和 MV 处理器不注册；路由识别到音乐或 MV 请求时，回复「音乐和 MV 对话功能未开启，可以到 /music、/mv 页面使用」，不能落进短剧流程。**MC1 的路由修正不受这个开关控制。**
- 在 DECISIONS 里写开关建议值：真机验收通过后再打开。
- 更新 `README.md` 的 AI 导演台一节，以及 `docs/API.md`、`docs/FRONTEND.md`、`docs/agent-media/HANDOFF.md`。

---

## 9. 文件清单

- **新增（后端）**：`app/services/chat/{__init__,context,handlers,domain_router,messages,pending_resolver,next_step,music_handler,mv_handler}.py`、`app/services/media_task_bridge.py`、`alembic/versions/<rev>_task_stage_media_ref.py`、`workspace/prompts/music_lyrics_writer.md`，以及测试 `test_chat_*`、`test_media_task_bridge.py`
- **新增（前端）**：`components/director/{MusicSongCard,MvKeyframeGrid,MvOutputCard}.vue`
- **允许修改**：
  - 后端：`api/v1/agent.py`、`services/{video_workflow,review_confirmation,session_artifacts,task_orchestrator,intent_router,prompt_store}.py`、`models/task.py`、`music/{executor,service}.py` 和 `mv/service.py`（只限 §3.5 允许的部分）、`core/config.py`
  - 前端：`ArtifactGallery.vue`、`MessageStream.vue`、`ChatComposer.vue`、`ProducerActionBar.vue`、`ApprovalList.vue`、`ReviewTimeline.vue`、`TaskCard.vue`、`DirectorConsoleView.vue`、`director/{types,helpers}.ts`、`api/{agent,tasks}.ts`、`stores/agent.ts`
- **禁止修改**：见 §3.5

---

## 10. 风险和回滚

| 风险 | 对策 |
|---|---|
| MC1 重构改坏了短剧 | 分支原样搬迁；黄金快照只允许 §6.2 里的差异；MC1a 和 MC1b 分开提交 |
| 音乐或 MV 卡误触发短剧逻辑 | MC2 的隔离门禁不通过，不能进入 MC4 |
| 钩子拖垮媒体任务 | 钩子吞掉异常；测试里注入异常来验证 |
| 后台消息没显示出来 | 统一发出 `session.message.created`；发送期间收到的事件，发送完成后补拉 |
| 对话请求超时 | LLM 调用次数有上限并有测试；写歌词放到后台执行 |
| 和其他编码会话冲突 | 按 §3.4 只读确认，避开对方的文件 |
| 迁移影响线上 | 只加可空列，带回退；什么时候重启由用户决定 |

**回滚**：每个 `MC<n>` 都可以单独 `git revert`。回滚 MC3 时，要连同 MC4–MC6 一起回滚。关闭 `DLAB_AGENT_MEDIA_CHAT_ENABLED`，音乐和 MV 的对话能力立刻下线，`/music`、`/mv` 页面不受影响。

---

## 11. 交给编码 Agent 的启动提示词

```
你在 /home/ubuntu/director-lab 上工作（后端在 backend/，前端在 frontend/）。
任务：按 docs/agent-media/media-chat-plan.md（最终版 v3）从 MC0 开始，按顺序执行到 MC9。
（如果这个文件还不在仓库里，MC0 先把我给你的计划原文放进去。）

开始前先读：
1. 本计划 §1（完成标准）、§2（决策）、§3（硬性约束）、§4（问题清单），每一条都要遵守；
2. docs/agent-runtime/HANDOFF.md §2–§4；
3. docs/music/音乐模块开发确认文档.md、docs/music/MV模块开发确认文档.md（V1 边界）。

执行规则：
- 按 §3.1 的方式工作：在 main 上本地提交，提交信息以 MC<n> 开头，不推送、不开 PR、不建 worktree。
- 只有 §3.2 列的 4 种情况才停下；其余问题自己找根因解决，自主做的决定写进 DECISIONS（标「Agent 自主决定，待用户复核」）。
- §3.3 列的开关一律不打开；发现其他会话在写仓库时，按 §3.4 处理，不终止任何进程。
- 每个任务完成时，在同一次提交里勾选 docs/agent-media/implementation-plan.md，并写上提交号。
- 每个阶段结束，按 §12 的模板写阶段报告，然后直接进入下一阶段，不用等确认。
- MC2 的隔离门禁不通过，不能进入 MC4。
- 到 MC8 时，先只读检查 ComfyUI 是否可用；不可用就标「待恢复 ComfyUI 后执行」，写好操作说明，然后继续做 MC9。
```

---

## 12. 阶段报告模板

```
【阶段】MC<n> <名称>
【提交】<hash> <标题>（可以有多条）
【门禁】<相关测试文件>：X passed / Y failed
【全量】pytest X passed / Y failed（基线 A / B），vue-tsc：通过 / 不通过
【偏离与遗留】……（已记入 DECISIONS 的写编号）
【真实库】未触碰（alembic_version、表结构哈希、主要表行数和基线一致）
【工作区】干净 / 有未提交改动（说明原因）
【下一步】MC<n+1> ……
```

---

## 13. 开放项（不影响开工）

1. MV 每段 15 秒还是 10 秒：用 MC8 的实测数据定（按 MV 文档 §11 的门禁）。
2. `DLAB_AGENT_MEDIA_CHAT_ENABLED` 什么时候打开：由用户决定，建议真机验收通过之后。
3. 线上反向代理的上传大小限制：部署时由用户确认（P28）。
