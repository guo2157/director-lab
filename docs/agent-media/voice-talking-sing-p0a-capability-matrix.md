# 音色口播唱歌整合 · P0-A 能力矩阵与真实调用链核对表

> 依据：对 `guo2157/director-lab` 当前分支（main）真实源码逐文件核对，非按方案文件名臆造。
> 生成时间：2026-12（Phase 1 已落地，见 §6）。本文用于锁定 Phase 2–5 的落点，并对方案本身做事实校正。
> 标注含义：**[已实现]** 后端真实可用；**[有API无Agent]** 后端/页面有、Agent 入口未接；**[仅UI]** 只有前端按钮；**[未实现]** 无真实服务。

---

## 0. 三条必须先看的结论（方案修正）

1. **`run_chat_v2` 不自动调用领域 Handler。** `chat.answer` 执行器（`executors/builtin.py::_exec_chat_answer`）只 `dispatch` **已注册**的处理器；`music/mv` 由 `handlers.sync_media_handlers()` 显式注册、`voice` 靠 `voice_handler.py` 模块级 `registry.register` 注册。新增 `talking/sing` Handler **必须补一条注册路径 + 一个执行器委派**，否则完全不会生效。方案 P0-C/P0-D 没写这层，是遗漏。
2. **音色资产 CRUD 与 Agent 工具是两套东西。** 全局音色库 `voice_library.py`（preset/design/clone）有完整 CRUD + preview；但 Agent 侧 `agent_voice_tools.py` 只做**角色音色绑定**（`VoiceProfile`，clone/custom），**完全不碰全局音色库表 `VoiceLibrary`**。方案 §5.1「列出音色库可用音色/试听/设计」目前**没有 Agent 工具**，需新建 Voice Adapter 直接调 `/api/voice-library`。
3. **口播 TTS 与视频是两段真实 API。** `POST /api/mv/digital/audio`（异步 Job，返回 job_id → 轮询 `/digital/audio/jobs/{job_id}` → 得 audio_id）→ `POST /api/mv/tasks`（`task_type=digital`，传 `generated_audio_id`）。唱歌/口播/普通 MV **共用同一个 `POST /api/mv/tasks`**，仅 `task_type`、音频来源、参考图规则不同。

---

## 1. 音色库 `voice`

| 能力 | 真实入口 | 输入 | 输出 | Agent 现状 | 结论 |
|---|---|---|---|---|---|
| 列音色库 | `GET /api/voice-library`（`list_voices`，支持 search/source/gender/language/style/enabled） | 过滤参数 | `{items:[...], total}` | ✅ Phase 2 已接（`voice_adapter.list_voice_library` → `voice_library_list`） | **[已接入]** |
| 能力探测 | `GET /api/voice-library/capabilities` | — | 各 source 是否可解析工作流 | ✅ Phase 2 Adapter 已有 | **[已接入]** |
| 试听（已存在音色） | `POST /api/voice-library/{voice_id}/preview`（异步 Job）→ 轮询 Job；标准句可命中 `preview_asset_id` 缓存 | text/instruct/emotion/speed | `{job_id}` / 缓存 `{asset_id,preview_url}` | ✅ Phase 2 已接（`voice_library_preview`，真实建 Job） | **[已接入]** |
| 试听（草稿/未保存） | `POST /api/voice-library/draft-preview` | source_type+参考 | `{job_id}` | 无 | **[有API无Agent]** |
| 设计音色 design | `POST /api/voice-library`（`source_type=design` + `design_prompt`） | design_prompt | VoiceLibrary 行 | 无 | **[有API无Agent]** |
| 克隆音色 clone（入库） | `POST /api/voice-library/upload`(上传参考音频→token) → `POST /api/voice-library`（`source_type=clone`+`upload_token`+**必填 reference_text**） | 音频+参考文本 | VoiceLibrary 行 | 无 | **[有API无Agent]** |
| 预设音色入库 preset | `POST /api/voice-library`（`source_type=preset`+voice_code） | voice_code | VoiceLibrary 行 | 无 | **[有API无Agent]** |
| 编辑音色 | `PATCH /api/voice-library/{voice_id}`（**声音源不可改**：source_type/design_prompt/reference_text/upload_token/seed 若传则 409） | 元数据 | 行 | 无 | **[有API无Agent]** |
| 启停音色 | 同上 PATCH `enabled` | bool | 行 | 无 | **[有API无Agent]** |
| 删除音色 | `DELETE /api/voice-library/{voice_id}`（**被 VoiceProfile/SeriesLibraryAsset 引用则只停用不删除**） | — | `{deleted|disabled}` | 无 | **[有API无Agent]** |
| 角色音色-查询 | Agent tool `list_voice_profiles` | project/character | profiles | 已用 | **[已实现]** |
| 系统音色-列举 | Agent tool `list_available_speakers` | project | speakers | 已用 | **[已实现]** |
| 角色音色-克隆绑定 | Agent tool `request_voice_clone`→`run_voice_clone`（**对话即自动 approve+run**） | character+reference_asset_id | VoiceProfile | 已用 | **[已实现]** |
| 角色音色-系统音色绑定 | Agent tool `request_custom_voice`→`run_custom_voice`（同上自动） | character+speaker | VoiceProfile | 已用 | **[已实现]** |

**关键区分（方案 §5.1-7 已点明，核对为真）**：`VoiceProfile`（角色配音，agent tool 操作）与 `VoiceLibrary`（全局音色库，voice_library.py 操作）是两张表、两套关联。Agent 绑定角色音色 ≠ 编辑/删除全局音色库条目。

**Phase 2 落点**：新建 Voice Adapter，直接复用 `/api/voice-library`（读+写），补 `list/preview/design/clone/edit/enable/disable/delete` 意图；克隆/删除必须二次确认（方案 §5.1-4/§6.2）。现有 `VoiceChatHandler` 的"自动 approve+run" 需改为确认卡（等用户拍板，见 §7）。

---

## 2. 数字人口播 `talking` → `task_type="digital"`

| 能力 | 真实入口 | 输入 | 输出 | 备注 |
|---|---|---|---|---|
| 数字人档案列举 | `GET /api/mv/digital/avatars`（`mv/avatars.py::list_avatars`） | — | 档案列表（含 `voice_library_id`/visual_prompt/素材路径） | **[已实现]** |
| 档案可用音色 | `GET /api/mv/digital/voices`（= preset speaker_entries） | — | speakers | **[已实现]** |
| 能力探测 | `GET /api/mv/digital/capabilities` | — | 是否可解析 preset/digital 工作流 | **[已实现]** |
| TTS 生成口播音频 | `POST /api/mv/digital/audio`（202，后台 Job）：payload `text`(≤5000)/`voice_library_id`/`speaker`/`emotion`/`speed` | — | `{job_id}` | **[已实现]** |
| 轮询 TTS Job | `GET /api/mv/digital/audio/jobs/{job_id}` | — | 状态+audio_id | **[已实现]** |
| 取 TTS 音频 | `GET /api/mv/digital/audio/{audio_id}` | — | 音频文件 | **[已实现]** |
| 创建口播视频 | `POST /api/mv/tasks`：`task_type=digital` + `generated_audio_id`(TTS) 或 `audio`(上传) + `avatar_profile_id` 或参考图 + `lyrics`(=文案) + `expression_style` + `review_mode`(digital 默认 manual) + `aspect_ratio` | multipart | `{task_id,...}` 202 | **[已实现]** |
| 母版审核 | `POST /api/mv/tasks/{id}/master/confirm` / `master/regenerate` | — | — | **[已实现]** |
| 关键帧/分段/取消/重试 | `/api/mv/tasks/{id}/keyframes|segments|concat|cancel` | — | — | **[已实现]** |

**参数硬约束（`mv/api.py` 实测）**：
- 用 `avatar_profile_id` 时 **禁止** 再传参考图（`avatar_reference_conflict`），且只允许 `task_type=digital`。
- 不用档案时必须 1–3 张参考图，`reference_roles` 走 `mv_refs.validate_manifest(task_type=digital)`（复用 `reference-slot-authority.md` 的槽位规则，勿硬编码"角色/场景/道具各一"）。
- `digital` 有 `mv_digital_max_bytes`(200MB)/`mv_digital_max_seconds`(1200s)/`mv_digital_max_segments`(60)。
- `expression_style ∈ {natural,smile,surprise_smile}`（非 sing 校验）。

**Agent 现状**：**无任何 talking handler/工具**。**[有API无Agent]**

**Phase 3 落点**：`TalkingChatHandler` + Talking Adapter：①source=tts 时先 `POST /digital/audio` 拉 job → 轮询得 audio_id；source=upload 直接用附件；②`avatar_profile_id` 优先读档案默认 `voice_library_id`/visual_prompt；③`POST /tasks task_type=digital`；④母版审核卡绑定 `master/confirm`。

---

## 3. 数字人唱歌 `sing` → `task_type="sing"`

| 能力 | 真实入口 | 输入 | 输出 | 备注 |
|---|---|---|---|---|
| 创建唱歌视频 | `POST /api/mv/tasks`：`task_type=sing` + 音频（`audio` 上传 或 `music_task_id` 音乐历史）+ **1–2 张参考图** + `singing_style`/`singing_mood`/`motion_level`/`keep_bgm`/`aspect_ratio` | multipart | 202 task | **[已实现]** |

**参数硬约束（实测 `mv/api.py`）**：
- `task_type=sing`：`sing` 参考图 **1–3 张校验但代码再卡 1–2 张**（>2 → `mv_reference_too_many`「唱歌参考图最多 2 张」）。`expression_style` 对 sing 不校验（改传 `singing_mood`）。
- **`sing` 音频来源只能是上传音频或 `music_task_id`（音乐历史）；不能走 TTS/`generated_audio_id`**（`generated_audio_id` 分支仅 `task_type==digital`）。
- `singing_style ∈ {pop,folk,rock,rnb,bel_canto}`；`singing_mood ∈ {gentle,happy,sad,passionate}`；`motion_level ∈ {subtle,moderate,large}`（`singing.py` `_*_PROMPTS`）。
- `sing` 走 `singing.build_singing_plan`（BPM/段落/LRC），`review_mode` 对 sing 恒 `auto`（`task.review_mode=(... ) if digital else "auto"`），**但关键帧仍有待确认阶段**（`generating_keyframes`，`/keyframes/confirm`）。
- 关键帧审核：`POST /api/mv/tasks/{id}/keyframes/confirm`、`/keyframes/regenerate`。
- H3 路线：分段固定 `H3 Ref2VA SelfLift 二采` 模板（`mv/workflow.py` `SELFLIFT_NODE`），`sing` 与 `digital` 同走 `task.task_type in {digital,sing}` 分支（`executor.py`）。**证实：sing 全程 MiniMax H3，无 Wav2Lip 等旁路。**

**Agent 现状**：**无任何 sing handler/工具**。**[有API无Agent]**

**Phase 4 落点**：`SingingChatHandler` + Singing Adapter：①音频=上传附件或音乐历史 `music_task_id`；②收集 1–2 参考图 + 风格/情绪/动作幅度；③`POST /tasks task_type=sing`；④关键帧审核卡绑定 `keyframes/confirm`。**绝不允许给 sing 传 voice_library_id 声称改人声。**

---

## 4. 普通 music / mv（已被 Agent 接入，勿破坏）

| 能力 | Handler | 注册方式 | 开关 |
|---|---|---|---|
| 写歌/歌词 | `MusicSongHandler`（`music.song`） | `sync_media_handlers()` | `agent_media_chat_enabled`（默认 **False**） |
| 普通 MV | `MvChatHandler`（`mv.video`） | `sync_media_handlers()` | 同上 |

**注意**：`sync_media_handlers()` 只同步 music/mv。新 talking/sing **不能挂这个总开关**（方案 §1.2-5），否则开唱歌会连带开 music/mv。

---

## 5. 领域 / 意图 / 待确认 / 开关 的真实散点（改一处不够）

| 位置 | 文件 | 现状 | Phase 1 已处理 |
|---|---|---|---|
| 领域枚举 `DOMAINS` | `chat/domain_router.py` | 无 talking/sing | ✅ 已加 |
| 领域规则 `decide_domain` | 同上 | 无口播/演唱锚点 | ✅ 已加（演唱→口播(礼让镜头锚点)→音色，排在 MV/短剧前） |
| `domain_of_target_type` | 同上 | 无 talking/sing 前缀 | ✅ 已加 `talking_/digital_→talking`、`sing_→sing` |
| 最近领域白名单 | `chat/v2.py` | 只 drama/music/mv/voice/series | ✅ 已补 talking/sing |
| 可裁决领域 `RESOLVABLE_DOMAINS` | `chat/pre_handlers.py` L24 | 只 drama/music/mv | ⏳ Phase 1 待补（见 §6 待办） |
| pending 注册表领域过滤 | `chat/pending.py` L149/153 | `if domain not in (DRAMA,MUSIC,MV): continue` | ⏳ 待补 |
| `review_confirmation._DOMAIN_LABELS` | `review_confirmation.py` L68 | 只 drama/music/mv/general | ⏳ 待补标签 |
| 媒体开关 | `handlers.sync_media_handlers` + `config.agent_media_chat_enabled` | 只 music/mv | 保持不变；新领域另设独立开关（P0-D） |
| 执行器委派 | `executors/builtin.py::_exec_chat_answer` | dispatch 已注册处理器 | ⏳ talking/sing 需注册 |
| 配置持久化 | `config._PERSISTED_FIELDS` + `settings.py` 白名单 + `_settings_to_dict` | 无新开关 | ⏳ P0-D 三处一起加 |

**待解决的结构缺口**：talking/sing 要生效，需 ①`Handlers.register` 显式注册（或挂到执行器）；②`_exec_chat_answer` 已能 `dispatch(ctx)` 任意域，只要注册上就能被调用——但**要求 `decide_domain` 先把消息判到该域**（已做），且 `_normalize_domain` 不把 talking/sing 改回 drama（当前 `_normalize_domain` 仅在 voice/series+chat.answer 时改 drama，talking/sing 的强锚点 `matched=talking_anchor/sing_anchor` 不在触发列——已安全）。**Phase 2–4 需为每个新领域 Handler 写"注册+match 门槛"，不能全返回 True。**

---

## 6. Phase 1 已落地（可验证）

### 6.1 Phase 2 已落地：全局音色库只读接入

- 新增 `app/services/chat/voice_adapter.py`：只读 `list_voice_library` / `capabilities` / `preview_voice_library`，**运行期委托** `app.api.v1.voice_library`（不复制 SQL、不重拼供应商请求、不产生 services→api 编译期依赖）。
- `voice_handler.py`：`VoiceChatHandler` 增加两个只读分支——「音色库列表」→`voice_library_list`、「试听第N个/名称」→`voice_library_preview`（真实建试听 Job 或命中缓存）；排在项目检查与既有 speaker/VoiceProfile 分支之前（音色库是全局资产、不依赖项目）。用 `音色库/音色列表/清单`、`试听` 这类显式词触发，**不抢**「查看可用系统音色」等既有 speaker 查询。
- **不含**写操作（设计/克隆/编辑/启停/删除）——等用户拍板（§7）。
- 证据：新增 `tests/test_voice_library_adapter.py` 6 passed（含真实试听 Job 创建、无项目可用、空库、speaker 不回归）；`test_agent_voice_chat.py`9 + 域路由 50 + media_switch 74 等回归全绿；`test_chat_pipeline_v2/candidates/corpus/domain_router/intent_router` 265 passed；`test_voice_matching.py` 9 passed。ruff 两个改动文件 All checks passed。

### 6.2 Phase 1 原始改动

- 改动：`chat/domain_router.py`（枚举+锚点+target_type）、`chat/v2.py`（recent 白名单）。
- 新增测试：`tests/test_chat_domain_router_voice_talking_sing.py`（47 例，正/反例）。
- 证据：新套件 47 passed；既有 `test_chat_domain_router.py` 170 passed；candidates/registry/branch/voice 206 passed；media_switch/pending×3/video_exit 74 passed；pipeline_v2+corpus 6 passed；endpoint/shadow/series 32 passed。

**Phase 1 剩余待办（下一步可继续，低风险）**：
1. `pre_handlers.RESOLVABLE_DOMAINS` 补 talking/sing（否则新领域待确认卡不能"确认/取消"）。
2. `pending.py` 领域过滤放行 talking/sing。
3. `review_confirmation._DOMAIN_LABELS` 补 talking/sing 中文标签。
4. 补 `test_chat_pending_domain_isolation` 类用例。

---

### 6.2 Phase 3 已落地：数字人口播（talking → task_type=digital）

- `app/mv/service.py::create_task_from_paths` 扩参 `task_type/aspect_ratio/review_mode/expression_style/reference_roles/appearance_prompt`，默认 `"mv"` 行为不变；`task_type=digital` 走 `validate_script` + 口播专用分段描述，`sing` 走歌词描述。**为 talking/sing 复用同一条任务创建主路径，不另造。**
- 新增 `app/services/chat/talking_adapter.py`：`list_avatar_profiles` / `resolve_avatar_reference_specs`（复用 mv_avatars）/ `synthesize_tts_audio`（复用 `mv.api._generate_digital_audio`，同步生成真实 wav）/ `submit_digital_task`（复用 create_task_from_paths，`task_type=digital, commit=False`）。
- 新增 `app/services/chat/talking_handler.py`：talking 分区状态机（collect→params→submitted→母版审核）；文案/音频来源/音色/数字人档案或参考图收集；参数确认卡 `talking_params`；TTS 或上传音频 → digital 任务 → 统一任务卡；母版确认 `talking_review` → `confirm_master`。
- 注册与开关：新增 `agent_talking_chat_enabled`（默认 **False**，独立于 `agent_media_chat_enabled`）；`handlers.sync_talking_handlers()` 幂等注册；`v2.run_chat_v2` 每次请求同步，且**关闭时由 v2 回 `domain_chat_disabled` 提示**（Handler 不注册，不误判进生成）。
- 接线：`pending_resolver` talking→`talking_handler.advance_after_resolution`；`video_workflow._RESERVED_STATE_KEYS` 放行 talking/sing 分区（drama turns 不清掉）；`config._PERSISTED_FIELDS` + `settings.py`（读/写/白名单）三处补 flag。
- 证据：新增 `tests/test_chat_talking_flow.py` **9 passed**（开关默认值/白名单/注册注销/设置读写/关闭提示/缺参追问/参数卡/按 digital+commit=False 建任务/母版确认）；回归 `media_switch+pending×3+pipeline_v2+router+voice_talking_sing+mv_flow+voice_adapter+agent_voice` **298 passed**；`digital_sing/mv_e2e/digital_voice_lib/tts_caps/mv_audio_ref` **27 passed**。ruff 改动文件全绿（settings.py 7 条为既有 E402/F401，非本次）。

### 6.4 Phase 4 已落地：数字人唱歌（sing → task_type=sing）

- `app/mv/service.py::create_task_from_paths` 的 `sing` 分支补齐真实规划链路：`build_segment_plan` 带 `max_segments/max_audio_seconds` → `singing.build_singing_plan`（BPM/段落/LRC）→ `singing.singing_theme` 覆盖 theme → 每段 `singing.performance_prompt`；并校验 1–2 参考图 + style/mood/motion 合法。默认 `mv`/`digital` 行为不变（digital 仍走固定口播描述）。新增 `singing_style/singing_mood/motion_level` 形参。
- 新增 `app/services/chat/singing_adapter.py`：`resolve_music_audio_path`（音乐历史音频）、`validate_singing_options`、`submit_singing_task`（复用 `create_task_from_paths`，`task_type=sing`、`commit=False`、`audio_source=music/upload`）。
- 新增 `app/services/chat/singing_handler.py`：sing 分区状态机；音频=上传/本会话最近歌/点名历史歌；1–2 参考图；风格/情绪/动作幅度抽取（pop/folk/rock/rnb/bel_canto、gentle/happy/sad/passionate、subtle/moderate/large）；`sing_params` 参数卡；`sing_review` 关键帧卡 → `confirm_keyframes`。**不宣称改原唱人声；音频绝不走 TTS。**
- 注册与接线：`sync_singing_handlers()` 直接注册 `SingingChatHandler`（Phase 4 已交付，不再缺模块）；`pending_resolver` sing 分支、`_RESOLVABLE_DOMAINS`/`pending`/`_DOMAIN_LABELS`/`_PENDING_LABELS`/`agent.py::_resolvable_domains` 均已在 Phase 1/3 放行 sing；`agent_singing_chat_enabled` 默认 **True**。
- 证据：新增 `tests/test_chat_singing_flow.py` **7 passed**（关闭禁用/缺音频追问/缺参考图追问/参数抽取 rock+passionate+large/参数卡通过按 sing+commit=False 建任务/关键帧确认/**真实 service sing 分支**）；大回归 **367 passed**；`digital_sing/mv_e2e/mv_audio_ref/digital_render` **28 passed**。ruff 改动文件全绿。

### 6.5 Phase 全量状态

Phase 1（意图/领域/待确认散点）、Phase 2（音色库只读）、Phase 3（口播 talking→digital）、Phase 4（唱歌 sing）均已落地并有测试覆盖。

### 6.6 Phase 5 已落地：前端参数卡结构化展示

- 后端 `review_confirmation.to_card` 对参数类卡（`args.params`）**透传 `params`**（其余卡为 None，避免把修订正文塞进卡片）；`_DOMAIN_LABELS` 补 `voice: 🎙️ 音色配置`（此前 voice 卡误显示「📝 短剧」）。
- 前端：`ReviewTimeline.vue` 的 `DOMAIN_LABELS` 补 talking/sing/voice；`targetLabel` 走 `TARGET_LABELS` 映射（talking_params→口播参数、sing_review→唱歌关键帧、voice_clone→克隆音色…，不再显示裸 `xxx_params`）；新增 `round-params` 结构化 key-value 块（音频来源/文案字数/音色/数字人/参考图/演唱风格/情绪/动作幅度/画幅/审核方式），有结构化参数时隐藏冗长的 question（避免同义重复）。
- 逻辑抽到纯函数模块 `src/components/director/reviewParams.ts`（`domainLabelOf/targetLabelFor/paramRows`），加 `reviewParams.test.ts`。
- 证据：`vue-tsc -b` exit 0；vitest **157 passed**（含新增 10 例）；`vite build` 临时 outDir **exit 0**（未覆盖生产 dist，部署待用户确认）；`check:contrast` 全绿；后端 review/talking/sing/voice **62 passed** + 大回归 **338 passed**。

## 7. 用户决策（2026-12，已落地）

1. **音色写操作改为确认卡**（已做）：克隆 / 绑定系统音色不再「对话即授权」自动执行；`VoiceChatHandler` 先出 `voice_clone` / `voice_custom` 确认卡（含授权声明），用户回『可以』由 `pending_resolver` 的 voice 分支调 `voice_handler.advance_after_resolution` → request→approve→run 两段式真正写入，`cancel` 不改动。裁决域 `_resolvable_domains`（agent.py / pre_handlers / pending）已放行 voice。
2. **口播/唱歌 flag 对生产默认开**（已做）：`agent_talking_chat_enabled` / `agent_singing_chat_enabled` 默认值改为 **True**；`agent_media_chat_enabled` 仍默认 False（music/mv 生产维持关闭，不被连带打开）。生产 `runtime_settings.json` 中这两个新键缺省 → 用默认 True；music/mv 键现为 False 保持不变。
3. 说明：唱歌 handler（Phase 4）未交付前，`agent_singing_chat_enabled=True` 仍**安全降级**（开关开但模块缺失 → 不注册、不误判、日志告警）。Phase 4 交付后自动生效。
（其余 Phase 2–5 具体实现不阻塞，可按 Phase 顺序推进，每阶段先补测试→跑绿→再进下一阶段。）
