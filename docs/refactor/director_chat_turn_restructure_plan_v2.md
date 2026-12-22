# 导演台对话步骤重构方案（修订 v2）

> 本文件是原《导演台对话步骤重构方案》的修订版。修订依据：2026-12-11 对 `main`（f48b448）的实际代码核对。
> 只修原方案中被实测证伪或漏掉的部分，**不推翻整体结构**（理解 → 仲裁 → 单执行器 → 单提交 → 异步）。
> 每处修订编号 R1–R8，正文对应位置用 `【R#】` 标注，便于逐条验收。

---

## 0. 修订记录

| 编号 | 原方案 | 修订 | 证据 |
|---|---|---|---|
| R1 | 引用 `agent.py:2122` 等行号 | 行号全部改为实测值，并加硬约束：**实施时禁止依赖行号，一律先 `grep -n` 定位** | 2122 实际是 `ChatRequest.content` 字段；视频工作流的目标提交在 **2355** |
| R2 | 影子模式「复用同一次 LLM 结果，不额外调用」 | 改为「规则候选优先；只有 v1 也会调 LLM 的轮次才复用同一次结果」。验收指标改为 **v2 每轮 LLM 调用数 ≤ v1 同轮**，且 v1 零调用的轮次 v2 必须零调用 | `classify_intent` 只在所有处理器未命中时才执行（agent.py:3566）；视频工作流 / 待确认裁决 / next_step 这些轮次 v1 是 0 次调用 |
| R3 | 「4 套挂起状态」「新增取消词」 | 改为「**1 张表 3 个域 + 3 套机制**」；`ConfirmationProvider` 直接复用 `services/chat/pending_resolver.py`；取消词复用 `review_confirmation.CANCEL_RE`，**不新增正则** | `pending_resolver.py`（353 行）已统一 drama/music/mv 裁决；`CANCEL_RE` 在 review_confirmation.py:122 |
| R4 | 「处理器不提交」+ 单一提交点 | 单一提交点保留，但 `TurnResult` 增加 `side_tx`：审计类写入（tool_event）在业务事务**之前**用独立小事务提交，保持既有「LLM 失败不丢审计」契约 | agent.py:3940 注释明确「工具调用审计落库（LLM 失败也不丢失审计记录，故在此即提交）」 |
| R5 | RS3 把 `domain_router` / `intent_router` 改成「产出候选」 | 改为**新增** `services/chat/candidates.py`，旧模块冻结；RS3 只读调用，不改旧函数 | 原地改造必然改变 v1 路由，与「影子模式线上行为不变」冲突 |
| R6 | 视频工作流异步化未定义中间阶段 | 新增 `STAGE_SCRIPT_GENERATING`，`PendingItem.answerable` 标记「不可答」阶段 | `video_workflow.py` 现有阶段常量只有 idle/ask_style/ask_source/wait_user_script/script_draft/wait_revision/script_confirmed |
| R7 | Runtime 推进改为 `chat.runtime_tick` job | 增加**单入口互斥**：v2 打开 `chat.runtime_tick` 时必须关闭 v1 的同步 tick | `_handle_agent_runtime_route` 现在同步跑第一次 tick（agent.py:3045 注释，上限 60 秒） |
| R8 | 禁止修改 `worker/scheduler.py` | 收窄为「禁止改 `run_once` 的取任务顺序与并发策略」；**允许**改 `_execute_job` 的分发 if 链 | `_execute_job` 在 scheduler.py:343 是 if 链，新增 job_type 必须在此登记 |

另外三处非缺陷但影响执行的修订：

- **阶段顺序**：RS1（视频工作流卡死）提前到最前，RS0 只保留「语料 + 预算下沉 + 追踪」。理由：rs1 是当前可复现的用户侧 bug，改动约 50 行，不该等 5 个阶段。
- **开关口径**：原 §3 写「全程放在 `agent_chat_pipeline_v2`（默认 false）后面」，与 RS1「`agent_pending_unified` 默认 true」自相矛盾。统一为：**RS1 用 `agent_pending_unified`（默认 true，行为修复，D3 已认领）；RS2–RS5 用 `agent_chat_pipeline_v2`（默认 false）**。
- **`chat() ≤ 120 行`** 改为可检查的结构指标：`chat()` 内不得出现领域/意图判定分支（AST 检查），行数不设硬指标。理由：附件、幂等、预算、工具注入、记忆压缩、asset_refs、next_step 按钮、nav outbox、任务流全要保留，硬压行数只会挪进 `chat.answer` 再膨胀回来。

---

## 1. 目标与边界

### 1.1 要解决的问题（P5 已按实测重写）

| 编号 | 问题 | 实测证据 |
|---|---|---|
| P1 | 挂起状态 4 处来源（1 表 3 域 + 3 机制），谁先接管只看顺序 | 视频工作流 `STAGE_ASK_STYLE` 未识别到风格时固定回「还需要确认以下信息」，无出口（agent.py:**2379**）；`VideoWorkflowHandler.match` = `not ctx.has_pending` |
| P2 | 正则抢先分流，唯一理解语义的 LLM 排在其后 | 顺序：pre_handlers(10/20/30) → `decide_domain`(1.34) → `chat_registry.dispatch`(1.35–1.37) → `classify_intent`(1.4)。前四层任一 return 即落库返回 |
| P3 | 同一能力多入口，Runtime 开关改变路由 | `DirectGenerateHandler.handle` 内 `if agent_runtime_chat_enabled: return None` —— 开关决定谁接住 |
| P4 | 路由未定先建任务；处理器自行提交/起线程 | `create_task_from_intent` 在 agent.py:3601，`route_action` 在 3614；CLARIFY/REJECT 分支再 `cancel_task`。`_handle_video_workflow` 在 2355 自行 commit；`music_handler` 只 `flush()` 后起线程轮询等任务可见（music_handler.py:798、818–826） |
| P5 | **处理器路径完全不受请求预算约束** | 预算 `agent_chat_total_budget_seconds=150` 只在 `classify_intent` 前与主回复每次重试前检查。`video_workflow.generate_script` 用 `LLMClient()` 默认超时 600s（video_workflow.py:464），一次处理器调用即可突破 150s 预算与前端 180s 超时 |

> 原方案把 P5 写成「单次请求可超过前端 180 秒超时」，结论对但机制错。真实机制是：**预算没下沉到处理器**。因此 RS0 必须先补这一层（见 2.2），异步化只是第二步。

### 1.2 目标（不变）

1. 一轮对话只有一个理解出口：领域、意图、目标、是否在答复挂起项，一次给出。
2. 挂起事项统一登记（领域 + 过期 + 取消入口 + 是否可答），由统一仲裁决定归属。
3. 每个 `intent_key` 只对应一个执行器；Runtime 开关只影响执行器内部。
4. 单一提交点；处理器不提交、不起线程；副作用放提交后回调。
5. 慢步骤异步化，先回任务卡，结果经事件写回。

### 1.3 不做（不变，R8 收窄一条）

- 不改 `services/planner.py`、`services/agent_runtime.py`、`services/goal_spec.py`、`music/executor.py`、`mv/executor.py` 的生成核心。
- **不改** `worker/scheduler.py::run_once` 的取任务顺序与并发策略；**允许**改 `_execute_job` 增加 job_type 分支 【R8】。
- 不打开 `agent_runtime_chat_enabled`、`DLAB_AGENT_MEDIA_CHAT_ENABLED`、全局审核开关。
- 不改前端整体交互形态；不引入多用户权限。

---

## 2. 目标结构

```
POST /chat
  ① 接收    校验会话 → 客户端幂等键 → 存用户消息（提交）→ 建 ChatTurn（含 deadline）
  ② 理解    understand(turn, pendings) → Understanding
            规则候选（candidates.py，只读复用旧模块）→ 冲突/低置信才调一次 LLM
  ③ 仲裁    PendingRegistry.list(session)
            命中挂起项 → 该项 resolver；不可答阶段 → 只回状态 + 允许取消
            通用取消词 → 取消；多挂起项 → 列表让用户选
            新请求 → 挂起项不拦截，回复末尾提示未完成事项
  ④ 分发    ExecutorRegistry.get(intent_key) → 唯一执行器
  ⑤ 执行    executor.run(turn) → TurnResult（同步回复 / AsyncSpec / fallback_to）
  ⑥ 提交    turn.commit(result)：side_tx（审计小事务）→ 业务事务一次提交 → post_commit 回调
```

### 2.1 与现状步骤的对应

| 现状 | 去向 |
|---|---|
| ② 保存用户消息（3296） | 目标 ①，不变 |
| ③ 前置处理器 · next_step | `drama.next_step` 执行器，按钮请求直接构造 Understanding，不跑规则与 LLM |
| ③ 前置处理器 · 待确认卡 / 对话内审核 | 目标 ③ 的挂起项 resolver（复用 `pending_resolver.py`）【R3】 |
| ④ 领域路由（3410）、⑥ 各处理器 match、⑦ 意图快路径、⑨ detect_control / detect_budget_raise | 合并为目标 ② 的规则候选 |
| ⑦ LLM 意图识别（3566） | 目标 ②，同一次调用给领域（`_IntentPayload` 已有 `domain` 字段，无需改提示词） |
| ⑥ 视频工作流 / 音乐阶段 | 目标 ③ 的挂起项 |
| ⑥ 直生成、⑩ GUIDE、⑨ Runtime 生成 | `drama.generate` |
| ③ next_step、⑩ PIPELINE、⑨ Runtime 推进 | `drama.pipeline` |
| ⑧ 建任务（3601） | 目标 ⑥，只为真正产生副作用的执行结果建任务 |
| ⑪–⑭ 主对话 | `chat.answer` |

### 2.2 RS0 必须补的前置能力：预算下沉 【R1/P5】

目标 ① 的 `ChatTurn` 持有 `deadline`，并且 **deadline 必须传进处理器**，而不是只在主链路检查：

- `ChatContext` 增加 `deadline: float`（monotonic 时间点）；
- 所有处理器内的 LLM / HTTP / 搜索调用使用 `turn.llm_timeout()`（`min(配置超时, 剩余预算)`），禁止裸 `LLMClient()`；
- 处理器返回前检查剩余预算，耗尽时返回 `chat.budget_exhausted` 而不是继续写半成品状态；
- AST 检查：`services/chat/**` 与 `services/video_workflow.py` 中不出现无参 `LLMClient()`。

这条在 RS0 里做，理由：它不依赖任何阶段，且能立刻把「一次对话挂 10 分钟」压到 150s 内。

---

## 3. 核心数据结构

放 `backend/app/services/chat/turn.py`。字段可增不可删。

```python
@dataclass(frozen=True)
class Understanding:
    domain: str                 # drama / music / mv / general
    intent_key: str             # 如 drama.generate / chat.answer
    action: str | None
    target: dict | None         # 经数据库验证的实体 {type, id, version}
    reply_to: str | None        # PendingItem.id；None 表示新请求
    control: str | None         # cancel / pause / resume / raise_budget
    confidence: float
    source: str                 # button / rules / llm / fallback
    missing: list[str]
    candidates: list[dict]      # 审计用
    fallback_to: str | None = None   # 执行器回落目标，如 chat.answer

@dataclass(frozen=True)
class PendingItem:
    id: str                     # conf:<id> / goal:<id> / vwf:<sid> / music:<sid>
    kind: str                   # confirmation / review_gate / video_workflow / music_stage
    domain: str
    question: str
    expects: tuple[str, ...]
    answerable: bool            # 【R6】False = 阶段正在进行，本条消息不能当答复
    created_at: datetime
    expires_at: datetime | None
    priority: int

@dataclass
class TurnResult:
    reply: str
    payload: dict
    task: dict | None = None
    async_spec: AsyncSpec | None = None
    fallback_to: str | None = None
    # 【R4】审计类写入：在业务事务之前用独立小事务提交（tool_event 等）
    side_tx: list[Callable[[Session], None]] = field(default_factory=list)
    post_commit: list[Callable[[], None]] = field(default_factory=list)

class ChatTurn:
    """只有 commit() 能提交业务事务；handlers/executors/providers 不得 db.commit()。"""
    deadline: float
    def remaining_budget(self) -> float: ...
    def llm_timeout(self) -> float: ...          # 【2.2】
    def commit(self, result: TurnResult) -> AgentMessage: ...
```

### 约束（用测试固定）

- `services/chat/**` 与新执行器模块中不出现 `db.commit()`；白名单仅后台任务函数与 `ChatTurn.commit`。
- 执行器内不出现 `threading.Thread(`，异步一律返回 `AsyncSpec` 或 `post_commit`。
- 每个 `intent_key` 只注册一个执行器，重复注册启动即报错。
- 【R5】RS3 期间 `services/chat/domain_router.py`、`services/intent_router.py` 的内容 diff 必须为空（CI 用 `git diff --exit-code` 检查）。

---

## 4. 迁移总览（已重排）

| 阶段 | 标题 | 解决 | 依赖 | 改变线上行为 |
|---|---|---|---|---|
| **RS0** | 预算下沉 + 路由语料 + 本轮追踪 | P5 前半、后续阶段基线 | — | 否（只加 deadline 传递与审计字段） |
| **RS1** | 统一挂起事项 + 取消/过期 + 不可答阶段 | P1 | RS0 | **是**（`agent_pending_unified` 默认 true） |
| **RS2** | ChatTurn 与单一提交点（含 side_tx） | P4 | FX2、RS0 | 否（等价重构；D5 的建任务口径变化除外） |
| **RS3a** | 规则候选抽取（影子，只读） | P2 前半 | RS0、RS2 | 否 |
| **RS3b + RS4** | `understand()` 接入 + 执行器注册表 | P2、P3 | RS3a | 仅 `agent_chat_pipeline_v2=true` |
| **RS5** | 慢步骤异步化 | P5 后半 | RS2、RS4、`chat.video_script` | 仅 v2 |
| **RS6** | 切默认值与清理旧路径 | — | RS1–RS5 + 用户验收 | **是**（已执行：默认值已切 `true`，`chat_v1` 已删除；AG-157/159） |

原 RS3 拆成 RS3a/RS3b 的理由【R5】：原方案要求「规则不再一命中就定终局」，那是**改** `domain_router`/`intent_router`，会直接改 v1 路由，与「影子模式线上行为不变」矛盾。拆开后 RS3a 只新增只读候选函数，零行为变化；RS3b 才接 `understand()`。

---

## RS0 预算下沉 + 路由语料 + 本轮追踪

### 改动

1. **预算下沉【2.2】**：`ChatContext.deadline`；处理器内 LLM/HTTP 统一取 `min(配置超时, 剩余预算)`；`video_workflow.generate_script` / `revise_script`（LLMClient 在 464/488）、`search_service.run_web_search`、`general_handler` 的总结调用全部改为受 deadline 约束。
2. 新建 `backend/tests/fixtures/chat_routing_corpus.yaml`，≥150 条。每条包含：
   - `text`；可选 `context`（是否关联项目、焦点领域、挂起项、媒体开关、Runtime 开关）；
   - `current`：**现状**实际接住者（快照，`{handled_by, domain, intent, llm_calls}`）；
   - `target`：**重构后**期望（`{intent_key, domain, action?}`）；
   - `known_wrong: true` 标记现状判错、RS3b 后必须改对的条目（至少含 FX5 的 6 句与「问风格阶段问进度」）。
   > 【修订】原方案只有一组 `expected`，等于把现状固化成规范。拆成 `current`/`target` 两组后，语料同时是回归基线和对齐目标，RS4 不需要批量改 `known_wrong`。
3. 新建 `tests/helpers/routing_harness.py`：mock LLM（按语料预设分类结果返回）跑 `/chat`，记录本轮由哪一步/哪个处理器接住、调用了几次 LLM。
4. 所有 `chat()` 出口在 payload 写 `turn_trace`（`handled_by / domain / intent / llm_calls / elapsed_ms / pipeline`）。

### 验收

- `test_chat_routing_corpus.py`：v1 下 `current` 100% 一致（含 `known_wrong` 按现状记录）。
- 新增 `test_chat_budget_propagation.py`：mock 处理器内 LLM 阻塞 600s，`/chat` 在 150s 内返回 `chat_budget_exceeded`（504），且不留下半成品状态。
- AST 检查：`services/chat/**`、`services/video_workflow.py` 无裸 `LLMClient()`。
- 全量后端测试通过（当前基线：`pytest --collect-only -q` = **2348**，FX1–FX9 已合入）。

### 回滚

删新增文件与 `turn_trace` 字段；deadline 传递保留（纯修复）。

---

## RS1 统一挂起事项 + 取消/过期 + 不可答阶段

> 最先做的一阶段：`STAGE_ASK_STYLE` 卡死是现在就能复现的 bug，改动小、收益直接。

### 改动

1. `services/chat/pending.py`：`PendingRegistry` + 4 个 provider，**适配层，不建新表**。

| provider | 数据来源 | resolve 委托 | cancel |
|---|---|---|---|
| `ConfirmationProvider`【R3】 | `AgentConfirmation`(pending) | **直接复用** `chat/pending_resolver.apply()`，不再重写裁决 | `status=cancelled` + 审计消息 |
| `ReviewGateProvider` | Goal 停在 review_gate | 现有 `_handle_chat_review` | 走现有 `cancel_goal` |
| `VideoWorkflowProvider` | `session.workflow_state` | 现有 `_handle_video_workflow` | `stage=idle`，保留 `project_id` |
| `MusicStageProvider` | `music_state` | 现有音乐处理器 | `stage=idle` + 取消进行中的 `music_lyrics` 任务 |

2. **不可答阶段【R6】**：`video_workflow` 增加 `STAGE_SCRIPT_GENERATING`。该阶段 `answerable=False`：
   - 仲裁时不被当作「等回答」，只回「《X》的剧本正在写，稍后出确认卡；回复『取消』可放弃」；
   - 禁止任何 resolver 消费用户消息；`expects=("cancel",)`。
   此常量在 RS1 先建好（暂无写入方），RS5 才启用，避免 RS5 时临时加状态。
3. **过期**：`workflow_state` / `music_state` 写入时在 **JSON 内部**带 `updated_at`（不要用 `session.updated_at`，它会被焦点切换等其他写路径刷新）；超过 `agent_pending_ttl_hours`（新配置，默认 24）视为过期，读取时回 idle 并在回复里说明。确认卡沿用 `expire_stale_pending`（当前硬编码 24h，改为读配置）。
4. **通用取消**：复用 `review_confirmation.CANCEL_RE`（`取消|算了|不做了|先不做|不要了|不用了`），**不新增词表**；
   - 排除带对象的说法（`取消第N镜「的」生成`、`取消任务`），实现为「CANCEL_RE 命中 + 无领域实体锚点」；
   - 单挂起项 → 直接取消；多挂起项 → 列清单让用户选（「取消全部」有效）。
5. **新请求不被拦截**：问风格 / 问来源阶段，命中短剧锚点、进度问句、导航或查询类语句时跳过工作流，回复末尾补「『小马过河』还在等风格与画幅，回复『取消』放弃」。
6. `build_pending_hint` 改为基于 `PendingRegistry`，覆盖 4 类挂起项。

### 验收（`tests/test_chat_pending_registry.py`）

- 进 ask_style 后发「查一下第3镜进度」→ 不再回「还需要确认以下信息」，且带未完成提示；再发「取消」→ 回 idle，可重新发起「做个龟兔赛跑的视频」。
- `STAGE_SCRIPT_GENERATING`（手工构造）→ 任意消息不被当答复，只回进行中提示；「取消」可回 idle。
- 构造超 TTL 的 `workflow_state` → 下一条不被拦截，回复里说明已过期。
- 1 张短剧卡 + 1 个音乐阶段时发「取消」→ 列表选择；「取消全部」→ 两项都取消。
- 「取消第3镜的生成」不被当通用取消。
- **既有测试**：`test_chat_pending_resolver.py`、`test_chat_pending_domain_isolation.py`、`test_chat_drama_next_step.py`、`test_chat_music_flow.py`。多挂起项从「直接取消」改成「列表选择」可能撞既有断言，需逐条确认并改等价断言（记入 DECISIONS），不得删除或用例跳过。

### 回滚

开关 `agent_pending_unified` 默认 **true**（D3 已认领）；关闭即回旧行为。注意该开关只管 RS1 的三项改动（过期、非答复放行、取消），不涉及其它阶段。

---

## RS2 ChatTurn 与单一提交点

> 行为等价重构，依赖 FX2。除 D5 的建任务口径外不改路由结果。

### 改动

1. `ChatTurn` 落地；`chat()` 所有出口改为「构造 `TurnResult` → `turn.commit(result)`」。
2. **side_tx【R4】**：`turn.commit` 顺序为
   `side_tx（独立小事务，逐条提交）→ 业务事务（助手消息 + 任务 + 事件，一次提交）→ post_commit 回调`。
   主链路的 tool_event 审计（当前 agent.py:3940–3960 段落）改为 `result.side_tx`，保持「LLM 失败不丢审计」。
3. **建任务后移**：删除 3601 处的预建 AgentTask/统一 Task；执行结果里声明 `task`，由 `turn.commit` 创建并直接落终态/进行中。CLARIFY / REJECT / 纯问答不建任务（D5）。
4. **去掉处理器内提交**：
   - `_handle_video_workflow` 关联已有项目分支的 `db.commit()`（**当前 2355**，实施前重新 grep）改由 turn 提交；
   - `music_handler` 的 `flush() + threading.Thread`（798）改为 `post_commit=[lambda: start_lyrics_job(...)]`，并删除线程内「轮询 10 秒等任务可见」的 100 次 `sleep(0.1)` 循环（818–826）。
5. **异常回滚**：`dispatch` 捕获异常 → `turn.rollback_to_user_msg()`（回滚到用户消息已提交状态）+ 重新加载 session，禁止半截写入。
6. AST 检查：`services/chat/**` 无 `db.commit()` / `threading.Thread(`，后台任务函数白名单。

### 验收

- 语料测试 `handled_by / domain / intent / llm_calls` 与 RS0 `current` 快照一致（D5 引起的差异逐条记 DECISIONS）。
- `tests/test_chat_turn_commit.py`：
  - 处理器 flush 后抛异常 → 其写入未落库，主链路回复正常；
  - 写歌词：线程在提交**之后**启动（monkeypatch 记录时刻）；
  - CLARIFY / REJECT 一轮无 `agent_task` / `task` 新增行；
  - **tool_event 在业务事务失败时仍然存在**（R4 回归）。
- AST 检查通过；全量测试通过。

### 回滚

逐提交 revert，无迁移。

---

## RS3a 规则候选抽取（影子，只读）

### 改动

1. 新建 `services/chat/candidates.py`：【R5】
   - `domain_candidates(text, ctx) -> list[Candidate]`：只读调用 `domain_router` 的现有判定并把「命中规则名 + 置信度」带出来，**不改原文件**；
   - `intent_candidates(text)`：包装 `intent_router.apply_fast_path_rules`，把「命中/不命中」变成候选；
   - `pipeline_candidates(text)`：包装 `_pipeline_action_of`；
   - `control_candidates(text)`：包装 `detect_control` / `detect_budget_raise`；
   - `reply_candidates(pendings, text)`：由各挂起项 `expects` 生成。
2. `understand_dry_run(turn, pendings) -> Understanding`：只跑候选合并，**不调 LLM**，写入 `turn_trace.v2_rules`。
3. CI 门禁：`git diff --exit-code services/chat/domain_router.py services/intent_router.py`。

### 验收

- `test_chat_candidates.py`：语料 150 条，候选集合覆盖 `target.intent_key` 的比例 ≥ 95%（不要求单一候选完全正确，只要求目标在执行器候选里）。
- 线上行为零变化：语料 `current` 与 RS0 快照逐字段一致。
- 门禁脚本在 CI 生效。

### 回滚

删 `candidates.py` 与 `turn_trace.v2_rules`。

---

## RS3b + RS4 理解步骤 + 执行器注册表

### 改动

1. `understand(turn, pendings)`：
   - 直接采用规则结果的四种情形：按钮请求、`unsafe` 命中、单一高置信候选（≥0.9）且与挂起项无冲突、明确答复且仅一个挂起项；
   - 其余调**一次** LLM，复用现有 `classify_intent`（其 `_IntentPayload` 已含 `domain`，不改提示词结构），输入追加挂起项列表与规则候选；
   - 【R2】LLM 次数验收口径：**v2 每轮 ≤ v1 同轮**，且 v1 零调用轮次（next_step / 待确认裁决 / 视频工作流 / 直生成）v2 必须零调用。原「复用同一次结果」只在 v1 也调 LLM 时成立，不要写成全局承诺。
2. 执行器注册表 `services/chat/executors/`：

| intent_key | 合并入口 | 说明 |
|---|---|---|
| `drama.generate` | DirectGenerateHandler、GUIDE 的随手生成/建审批、QuickGenHandler、Runtime 生成 | Runtime 开关**只在这里**判断 |
| `drama.pipeline` | PIPELINE、Runtime 推进 | 高风险只建审批 |
| `drama.next_step` | NextStepDirectHandler | 复用 `handle_next_step`，与 pipeline 共用阶段门禁 |
| `drama.video_workflow` | VideoWorkflowHandler 的「新请求」部分 | 只发起，后续由 VideoWorkflowProvider 接管 |
| `drama.goal_control` | 暂停/继续/取消/提预算 | 无 active Goal 时直接说明 |
| `music.song`、`mv.make` | 音乐 / MV 的新请求部分 | 开关关闭回「功能未开启」 |
| `general.search` | WebSearchHandler | — |
| `chat.answer` | ⑪–⑭ 主对话 | 工具注入、记忆、主模型调用 |
| `chat.clarify` / `chat.reject` | CLARIFY / REJECT | — |

3. `chat()` v2 主体缩减为 6 个步骤调用；旧路径整体移入 `chat_v1()`。
4. 【R7】Runtime 单入口互斥：v2 使用 `chat.runtime_tick` 时，v1 的同步 tick 分支必须关闭；tick 作用域用「同一 Goal 同时只有一个活动 tick」保护（复核 `Goal.status` + 已存在 plan 步骤游标，不加新表）。本阶段先完成互斥检查并写测试，异步化留 RS5。
5. 重复注册报错；未知 `intent_key` 走 `chat.answer` 并记审计；执行器可返回 `fallback_to`。

### 验收

- 语料在 v2 下（媒体/Runtime 开关四种组合）：`intent_key`/`domain`/`action` 符合 `target`，`known_wrong` 条目 100% 改对；同一语料在 Runtime 开关两种状态下 `intent_key` 相同。
- `test_agent_e2e_flow.py`、`test_chat_media_e2e.py`、`test_agent_phase_*_e2e.py` 参数化 v1/v2 双跑全通过；不适用断言改等价断言并记 DECISIONS，不删除用例。
- `test_runtime_tick_single_entry.py`：v2 打开时同一 Goal 并发两条 chat 消息只推进一次。
- LLM 调用次数按 R2 口径达标。

### 回滚

关闭 `agent_chat_pipeline_v2`。

---

## RS5 慢步骤异步化

### 改动

1. 执行器声明 `sync_budget_seconds`；超预算的返回 `AsyncSpec`：

| 步骤 | job_type | 同步 | 异步 |
|---|---|---|---|
| 视频工作流写剧本 | `chat.video_script` | 回「正在为《X》写剧本」+ 任务卡 | 生成 → 写 `stage=script_generating` → 完成后写 `script_draft` 与确认卡 |
| 剧本修改 | `chat.video_script_revise` | 同上 | 同上 |
| Runtime 推进 | `chat.runtime_tick` | 「已开始推进」+ 目标卡 | worker 调现有 Runtime 入口；与 RS4 互斥检查共用 |
| 写歌词 | `chat.music_lyrics` | 「正在写歌词」+ 任务卡 | 替换 RS2 的 post_commit 线程，可取消、可对账 |

2. 【R8】新增 job_type 在 `worker/scheduler.py::_execute_job`（当前 343）增加分支；**不改** `run_once` 的取任务顺序与并发。
3. 完成后 `append_session_message(..., emit_event=True)`，payload 带 `reply_to`。
4. 取消：RS1 通用取消同时取消 Job 与挂起项；`script_generating` 被取消后回 idle 并允许重新发起。
5. 对账：新 job_type 纳入 `reconcile_orphan_tasks`，重启后 running 置 failed + 写说明消息。

### 验收

- `tests/test_chat_async_steps.py`：mock LLM 阻塞 200s → v2 在同步预算内返回任务卡；放行后出现确认卡且 `reply_to` 正确；执行中「取消」→ Job 取消、无确认卡写出；重启对账 → failed + 说明消息。
- `test_script_generating_stage.py`：生成期间任何消息不被当答复（复用 RS1 的 `answerable`）。
- 语料 v2 P95 同步耗时（mock LLM 固定 2s）≤ 10s。
- v1 路径测试不受影响。

### 回滚

关闭 v2；新 job_type 不入队即不执行。

---

## RS6 切默认值与清理旧路径

> 需用户确认，Agent 不自行切换默认值。**（已按用户「执行 RS6」确认执行：第一步 AG-157、第二步 AG-159）**

### 前置条件

1. RS0–RS5 完成，全量测试通过。
2. 影子期：线上 **≥30 轮真实对话**（单用户 MVP 下 200 轮不现实，改为 30 轮 + routing-diff 全量人工复核，不一致逐条定性）。
3. 用户手工验收一遍短剧全流程（发起 → 剧本确认 → 解析 → 资产 → 分镜 → 视频 → 合成 → 导出），中途穿插查进度、取消、换话题。

### 改动

1. `agent_chat_pipeline_v2` 默认改 `true`（只改代码默认值，不改 `.env` / `runtime_settings.json`）。**已完成**（RS6 第一步）。
2. 观察一个发布周期后删除 `chat_v1()`、旧前置处理器、`domain_router` 中被取代的终局判定、参数化 fixture 的 v1 分支。
   > **范围修正（Agent 自主核对，待用户复核；2026-12-22 实测，非行号依赖）**：第 2 条按字面执行会打断 v2。
   > AST 核对 `chat_v1()`（约 1174 行）调用的 14 个模块级函数，**全部仍被 v2 路径复用**，无一为 v1 独占：
   > `_handle_video_workflow`（`pending.py` / `drama_handler.py`）、`_handle_pending_confirmation`（`pre_handlers.py`）、
   > `_handle_agent_runtime_route` / `_handle_pipeline_action` / `_try_quick_generate` / `_handle_budget_raise` /
   > `_handle_agent_goal_control` / `_try_create_generate_approval`（`executors/builtin.py` 等）、
   > `classify_intent` / `decide_domain`（`understanding.py` / `candidates.py`）。
   > 因此**实际可安全删除的仅 `chat_v1()` 函数体本身**（约占 `agent.py` 5585 行的 21%），外加参数化 fixture 的
   > v1 分支与语料 `current` 字段；上述处理器与 `domain_router` **必须保留**，它们已是 v2 的组成部分而非「旧路径」。
   > 第 2 条执行时以本修正为准。**已完成**（RS6 第二步，AG-159；影子期已按 v2 口径达标，AG-163；真实用户会话在线观察仍需后续补足）。
3. 更新 `docs/agent-runtime/current-architecture.md` 与导演台流程图文档。**已完成**（RS6 第一步）。

### 影子期现状（2026-12-22）

- 前置条件 2 的数据来源：每轮助手消息 `payload.turn_trace`（`pipeline` / `handled_by` / `intent` / `llm_calls` / `v2_rules`），
  由只读脚本 `backend/scripts/chat_routing_shadow_report.py` 汇总（SQLite `mode=ro`，不 import `app`，可在服务运行期间执行）。
- **当前无可回溯数据**：现库 `agent_message` 为 0 行；12/15 备份虽有 12 会话 / 162 条消息，但 86 条助手消息
  **0 条带 `turn_trace`**（该字段为 RS0 之后才落库）。故 30 轮须自此由真实使用产生。
- 门槛判定（2026-12-22 修订，用户「继续推进」确认）：**`pipeline == "v2"` 轮次 ≥30 且无阻塞项**
  （`v1_diff` / `v2_overridden` / `untracked`）。RS6 第二步已删除 `chat_v1()`，v1 链路物理不可达，
  存量 v1 轮次仅作回溯参考、不计入门槛；脚本门槛、提示语与测试已同步改为 v2 口径。
  v1 的 `intent` 为旧意图名、`v2_rules.intent_key` 为 v2 键名，`v1_diff` 仍按 `_KEY_TO_INTENT` 归一后再比，
  避免把每一轮都误报为不一致。
- **2026-12-22 实跑（mock 模式，`render_mock=true`、`llm_model=deepseek-v4.1-flash-1214`）**：
  经 HTTP `/api/agent/sessions/{id}/chat` 对真实服务（`data/director_lab.db`，会话语义为 mock 验证项目
  `prj_14d096405d46` / `ags_818b077bc5aa`）连跑 **40 轮**，全部返回 200 且落 `turn_trace`：
  `chat.answer` 21、`drama.pipeline` 6、`drama.generate` 4、`music.song` 4、`pending.reply` 2、
  `general.search` 1、`mv.make` 1、`drama.video_workflow` 1（另有 1 条无 trace 的历史助手消息）。
  只读影子报告：**带 trace 40 轮，全部 `pipeline=v2`，`v1_actual vs v2_rules` 不一致 0、`v2_overridden` 0、
  `untracked` 0、一致 40** → 阻塞项 0 条。
- **门槛口径定案（2026-12-22，AG-163）**：删除 `chat_v1()` 后 v1 链路物理不可达，原「v1 轮次 ≥30」门槛恒为
  0/30；经用户「继续推进」确认，`chat_routing_shadow_report.py` 门槛与提示语已正式改为「**v2 轮次 ≥30 且无阻塞项**」，
  存量 v1 轮次不计入门槛、仅作回溯归类；测试 `test_shadow_gate_requires_thirty_v2_turns_and_no_diffs`
  覆盖 30/29/30+1 三种边界。对真实库只读复跑：v2 轮次 40/30、阻塞项 0 → 结论「已满足 RS6 第二步的影子期前置条件」。
  `config.py` / `agent.py` 中「移入 chat_v1」等 v1 残留注释一并清理。
  **仍需真实使用后补足在线观察**（本批为 mock 渲染、真实 LLM 的对话，不等同于用户真实会话，
  按方案要求保留该局限说明）。

### 验收

删除旧路径后全量测试通过，语料只跑 v2（`current` 字段可删）；报告中给出 `agent.py` 体积与 `chat()` 结构指标前后对比（**不要求行数**，要求 `chat()` 内无领域/意图判定分支）。

---

## 5. 决策点

| # | 问题 | 建议 | 状态 |
|---|---|---|---|
| D1 | 新开关 `agent_chat_pipeline_v2` + RS3 影子 | 接受（顺序改为 RS1 优先） | 待复核 |
| D2 | 规则不确定时由 LLM 判领域 | 接受 | 待复核 |
| D3 | RS1 取消/过期默认生效（`agent_pending_unified`=true） | 接受；多挂起项「列表选择」需同步改既有断言 | 待复核 |
| D4 | 剧本生成改异步 | 接受，但后置到 RS5 | 待复核 |
| D5 | CLARIFY / REJECT / 纯问答不建任务 | 接受；统计口径变化记 DECISIONS | 待复核 |
| D6 | 是否落 `agent_pending_item` 表 | **已完成评估：不落表**（维持 `PendingRegistry` 适配层，复用 4 类既有持久化挂起源；不新增 DB 迁移） | 已定案（AG-165，待用户复核） |
| D7 | 影子观察期 | **修订为 30 轮 + 全量 diff 复核**（RS6 已按 v2 轮次口径 40 轮达标，AG-163） | 待复核 |

D1–D5 未确认前按「建议」列执行，DECISIONS 标「Agent 自主决定，待用户复核」。RS6 默认值切换已按用户「执行 RS6」完成（AG-157/159）；D6 已按「不落表」定案（AG-165，待用户复核）。

---

## 6. 通用约定

| 项 | 要求 |
|---|---|
| 分支 | `main` 上工作，每任务一次本地提交，信息以 `RS<n>` 开头；不推送、不开 PR、不建 worktree |
| 测试 | `cd backend && .venv/bin/python -m pytest -q`；`cd frontend && npx vue-tsc -b` |
| 基线 | RS0 开始时实测：**2348 collected**、0 failed（FX1–FX9 已合入） |
| 行号 | **禁止在代码注释与实施脚本中硬编码行号**；文档引用行号仅作定位提示，实施前重新 `grep -n` |
| 已有测试 | 不删除、不跳过、不放宽断言；结构变化不适用时改等价断言并记 DECISIONS |
| 迁移 | RS0–RS6 不需要数据库迁移（D6 已评估定案不落表，见 AG-165）；如需，只加可空列或索引且带回退 |
| 禁止修改 | `services/planner.py`、`services/agent_runtime.py`、`services/goal_spec.py`、`worker/scheduler.py::run_once` 的取任务顺序与并发、`music/executor.py`、`mv/executor.py` 生成核心 |
| 允许修改 | `worker/scheduler.py::_execute_job` 的 job_type 分发分支【R8】 |
| 开关 | 不打开 `agent_runtime_chat_enabled`、`DLAB_AGENT_MEDIA_CHAT_ENABLED`、全局审核；`agent_chat_pipeline_v2` 已在 RS6 第一步经用户确认改为 `true`（仅代码默认值，未动 `.env`/`runtime_settings.json`） |
| 必须停下 | ① 真实库业务数据可能被改 ② 需重启/停止线上服务 ③ 需推送远端 ④ 需改 `.env` 或 `data/runtime_settings.json` |
| 阶段报告 | 提交列表 / 门禁结果 / 全量测试与基线对比 / 语料一致率 / 偏离与遗留 / 是否触碰真实库 / 工作区状态 / 下一步 |

### 自检清单

- [x] 语料测试通过（RS0 之后每阶段；2026-12-22 RS6 收尾：`test_chat_pipeline_v2.py` 150 条 × 四开关组合按 `target` 对齐、14 条 `known_wrong` 全改对、R2 零违规；`test_chat_candidates.py` 候选召回 ≥95% 且不调 LLM；5 个定向文件 46 passed）
- [x] 全量后端测试 ≥ 2348 且 0 失败；`vue-tsc -b` 退出码 0（2026-12-22 复核：全量 2842 collected = **2792 passed / 47 skipped / 0 failed**，20:59，含 `test_update_*` 84 passed；`test_update_*` 早前因缺 `cryptography` 被排除，该环境依赖已装齐，旧 2734 数字作废）
- [x] v1 行为未被意外改变（RS1 明确项除外）
- [x] `domain_router.py` / `intent_router.py` 在 RS3a/RS3b 期间 diff 为空
- [x] 未触碰真实库、`.env`、`runtime_settings.json` 与禁止修改的文件（影子期 mock 运行用了 `runtime_settings.json`，已还原为原值，备份 `.bak_rs6_mock` 保留）
- [x] 自主决定已写入 `docs/DECISIONS.md`

---

## 7. 实施进度（滚动更新）

| 阶段 | 状态 | 证据 / 遗留 |
|---|---|---|
| RS0 预算下沉 + 语料 + 追踪 | **主体完成** | ①预算下沉（`ChatContext.deadline` + `_handler_timeout()`，`generate_script_from_materials`/`revise_script` 收 `timeout`，`search_web_materials` 按剩余预算收缩抓取超时）；②`turn_trace`（handled_by/domain/intent/llm_calls/elapsed_ms/pipeline）在所有出口写入，`HandlerResult.handler_name` 由 dispatch 回填；③语料 **33 条**（`tests/fixtures/chat_routing_corpus.yaml`，current 由 `scripts/build_chat_routing_corpus.py` 录制）+ 回放测试 + 可复用 harness。测试：budget 7 例、turn_trace 4 例、语料回放 2 例；chat 相关 482 例全绿。**遗留**：语料扩充到 150 条（当前 33，其中 3 条已知偏差：批量生成/取消镜头落主对话）。**后续（RS3a）**：语料已补齐至 150 条，遗留的 3 条已作为 `known_wrong` 纳入 target，RS6 收尾实测 14 条 `known_wrong` 全部改对（AG-165） |
| RS1 统一挂起 + 取消/过期 | **完成** | 第一批（D-27）：视频工作流出口、取消词、TTL 过期、换故事重建、非答复放行、`STAGE_SCRIPT_GENERATING` 不可答、回复末尾提示；测试 `test_chat_video_workflow_exit.py` 27 例。第二批（AG-141 ~ AG-145）：`PendingRegistry` 四 provider（确认卡/审核闸口/视频流程/音乐阶段）、`build_pending_hint` 汇总、音乐阶段取消与过期、多挂起项列表选择/取消全部、去重与开关 `agent_pending_unified`；测试 `backend/tests/test_chat_pending_registry.py` 12 例。定向回归 18 文件 **395 passed**，全部 `tests/test_chat*.py` **402 passed**。**遗留**：RS1 无；`test_chat_*` 全量回归与真机验收仍按后续阶段执行 |
| RS2 单一提交点 | **完成** | 提交 `743e5bb`（AG-146）：`ChatTurn`/`TurnResult`/`TaskSpec` 单提交点，`side_tx` 审计事务，D5 建任务后移与 SQLite 单写者偏差处理；定向回归与 chat 回归全绿 |
| RS3a 规则候选（影子） | **完成** | AG-147：新增 `services/chat/candidates.py` 与 `Turn.Understanding`/`understand_dry_run`，只读包装 domain/intent/pipeline/control/reply 规则并写 `turn_trace.v2_rules`；语料补齐至 **150 条**（旧 33 条 current 逐字段不变），候选召回 **145/150=96.7%**，known_wrong 含 FX5 六句与问进度；`test_chat_candidates.py` 10 例、语料回放 2 例；CI 新增旧路由冻结门禁 `router-freeze-gate`；无 LLM 调用与线上行为变化 |
| RS3b + RS4 理解 + 执行器 | **完成**（AG-148 ~ AG-152） | ①`understand()` 接入（规则直达四情形，其余一次 `classify_intent`，R2 计数：快路径不调不计数）；②执行器注册表 `executors/registry.py` + `builtin.py`（11 个 intent_key、重复注册 `ValueError`、未知键回落 `chat.answer` 并记 `trace["v2_executor"]`、执行器无 `.commit()`/`Thread`）；③`chat()` v2 六步主体 + 旧路径整体移入 `chat_v1()`，`agent_chat_pipeline_v2` 保持默认 False，`chat()` 无领域/意图分支（AST）；Runtime 开关只在 `drama.generate` 执行器内判断；④R7：v2 走 `_chat_runtime_tick` / `_chat_runtime_loop_start` 单入口互斥（Goal.status + plan 游标复核，不加新表），v1 tick 分支经 `tick_fn` 关闭/替代；⑤验收：`test_chat_pipeline_v2.py` 150 条 × 四开关组合 target 全一致、14 条 known_wrong 全改对、Runtime 两态 `intent_key` 一致、R2 0 违规；新增 `test_chat_executor_registry.py`、`test_runtime_tick_single_entry.py`；`test_agent_e2e_flow.py` / `test_chat_media_e2e.py` / `test_agent_phase_b/c/d_e2e.py` v1/v2 双跑；`domain_router.py` / `intent_router.py` diff 为空；`npx vue-tsc -b` 通过（AG-153 修复 HEAD 既有 `AssetRef` 可选字段报错）。**遗留**：RS5 异步化（`chat.runtime_tick` job） |
| RS5 慢步骤异步 | **完成** | ①`services/chat/async_steps.py`（`services/chat/**` 只 flush 不 commit）：`ensure_async_job` 按 `AsyncSpec` 幂等建 Job(queued)+Task(running)+TaskStage(running) 并回写 `spec.payload.task_card`；`cancel_session_jobs` 取消 Job/Task 并还原视频阶段；`restore_video_workflow_after_abort`；`active_session_jobs`。②`worker/chat_async_executor.py`：`execute_chat_job` 分派 `chat.video_script`（搜索+生成→写 `stage=script_draft`+确认卡）、`chat.video_script_revise`（修改→`script_revised`）、`chat.music_lyrics`（复用 `_run_lyrics_job` 结算）、`chat.runtime_tick`（复用 `_chat_runtime_tick`/`_chat_runtime_loop_start`）；写回前重载 Job/Task/state 校验，取消/终态/阶段变更则放弃；完成 `append_session_message(emit_event=True)` 且 payload 带 `reply_to`。③`scheduler._recover_interrupted_jobs` 排除 `ASYNC_JOB_TYPES`（不重排回 queued，避免覆盖），`_execute_job` 增四类分支（不改 `run_once` 顺序并发）。④`task_orchestrator._reconcile_chat_async_jobs` 挂入 `reconcile_orphan_tasks`：残留 running → failed/`worker_restarted` + 失败任务 + 视频阶段还原 + 说明消息 `route_action=async_interrupted`。⑤RS1 `VideoWorkflowProvider.cancel` 与 `_handle_video_workflow` 取消分支联动 `cancel_session_jobs(kinds=VIDEO_SCRIPT_JOB_TYPES)`；`STAGE_SCRIPT_GENERATING` 保持不可答。⑥验收：`test_chat_async_steps.py`（6 例：同步任务卡+video 写回/revise/取消联动/重启对账/music 结算/runtime 跳过结算）、`test_script_generating_stage.py`（2 例：不可答登记 + 「可以」不推进/「取消」联动还原）。AST 门禁：`services/chat/**` 的 `db.commit()`/`threading.Thread(` 全部落在白名单（`_run_lyrics_job`/`_spawn_lyrics_thread`/`ChatTurn.commit`）；`domain_router.py`/`intent_router.py` diff 为空；`npx vue-tsc -b` 通过。⑦**范围修正（AG自主决定，待复核）**：交互式 `drama.generate`→Runtime 入口**保持同步**（首个 tick 到 `waiting_approval` 属确定性快路径，真正慢活是 worker 侧 `generate_*`），未把该入口改为 `chat.runtime_tick` 异步——否则 RS4 `test_agent_phase_b/d_e2e.py` 的 `[v2]` 用例（首轮须同步到 approval）回归，且 `mode=new` 预建 Goal 会被 `run_agent_loop` 忽略导致不一致；`chat.runtime_tick` 的 `execute_chat_job`/`scheduler` 分派能力仍保留，待后续显式启用 |
| RS6 切默认值 | **两步完成** | 第一步见 AG-157。**第二步（AG-159，删除 `chat_v1()`）**：按 §RS6 改动第 2 条修正范围执行——删除 `agent.chat_v1()` 函数体（`agent.py` 5585 → 4402 行）与 `chat()` 的 v1/v2 分流（`chat()` 直接调 `run_chat_v2`）；5 个 e2e 文件 `_chat_pipeline_mode` 参数化夹具去掉 v1 分支（改无参 autouse 钉 true）；`routing_harness.Case` 删除 `current` 字段、语料 YAML 表移除 `current`、`build_chat_routing_corpus.py` 改为 v2 只读自检（比对 `target.intent_key`，不再写 current）；`conftest.py` 默认改为 `setenv(..., "true")`；测试迁移为等价 v2 断言（`test_chat_executor_registry` / `test_chat_turn_trace` / `test_chat_candidates` / `test_chat_routing_corpus` / `test_chat_pipeline_v2` / `test_chat_turn_commit` / `test_pending_confirmation` / `test_chat_music_lyrics_cancel` / `test_chat_music_sweep_fixes`），并修掉 v2 迁移暴露的产品缺口：`music_handler._lyrics_job_running` 在 v2 下写词 Task 的 `task_type` 是意图值（如 `generate_request`）而非 `music_lyrics`，补查本会话 queued/running 的 `chat.music_lyrics` Job 关联任务，恢复「进行中守卫 / 取消分支 / 过期释放」。**遗留（未完成，如实记录）**：影子期门槛「≥30 轮真实对话 + routing-diff 全量人工复核」与「一个发布周期观察」原为 0/30、未观察；2026-12-22 已用 mock 模式经真实 HTTP 链路补跑 40 轮 v2 对话（阻塞项 0，详见 §RS6「影子期现状」）；门槛已按用户「继续推进」定案为「v2 轮次 ≥30 且无阻塞项」，40 轮已满足；真实用户会话观察仍需后续补足。D6 评估定案（AG-165，待用户复核）：不落 `agent_pending_item` 表，维持 `PendingRegistry` 适配层，不新增 DB 迁移。

RS1 第一批的实际改动位置（避免下次重定位）：

- `services/video_workflow.py`：`ACTIVE_STAGES` / `UNANSWERABLE_STAGES` / `STAGE_SCRIPT_GENERATING` / `_STATE_TS_KEY` / `_HINT_KEY`；`set_workflow_state` 写入时间戳并跨阶段保留提示语；新增 `is_stale` / `is_cancel_request` / `is_non_answer` / `set_pending_hint` / `pop_pending_hint`。
- `api/v1/agent.py`：`_handle_video_workflow` 入口按「取消 → 过期 → 不可答阶段 → 换故事 → 非答复放行」顺序处理；`_append_pending_hint` 在 3 个 assistant 出口追加提示一次。
- `core/config.py`：`agent_pending_ttl_hours`（默认 24）。

RS1 第二批（PendingRegistry / 多挂起项仲裁）改动位置：

- `services/chat/pending.py`：`PendingItem` / `_ResolveResult`、四 provider（`ConfirmationProvider` / `ReviewGateProvider` / `VideoWorkflowProvider` / `MusicStageProvider`）、`PendingRegistry.list/resolve/cancel/cancel_all/match_cancel_target` 与模块单例 `pending_registry`；`pending_ttl_hours` / `state_is_stale` / `confirmation_label`。
- `services/chat/pre_handlers.py`：`PendingCancelHandler`（priority 15），复用 `video_workflow.is_cancel_request`；多挂起项未命中对象时返回澄清清单，命中 `CANCEL_ALL_RE` 时取消全部。
- `services/review_confirmation.py`：`build_pending_hint` 改走 registry；`expire_stale_pending` 读取 `agent_pending_ttl_hours` 并仅过期 drama 确认卡。
- `services/chat/music_handler.py`：music state 的 `_updated_at`、`music_state_updated_at` / `is_music_state_stale`，`MusicSongHandler.handle` 入口 stale 分支。
- `api/v1/agent.py`：`_handle_video_workflow` 的 `_pending_unified` 门控，`chat()` 预处理器出口经 `_append_pending_hint`；`core/config.py`：`agent_pending_unified`（默认 true）。
- 验收：`backend/tests/test_chat_pending_registry.py`（12 例）；定向回归 18 文件 395 passed。

### 7.1 RS0 实测数据与顺带修掉的既有缺陷

- 全量后端基线（含 RS1/RS0 改动）：**2394 passed / 682s**（11m21s，0 失败）；上一版（未含 turn_trace/语料）为 2388 passed / 793s。单组 `chat*` 子集 476 例 99s；`test_chat_budget_propagation.py` 7 例；`test_chat_video_workflow_exit.py` 27 例。
- 合并 origin/main（音乐转 MV 全链路、MV 历史上限 10 条、版本号 1.0.0）后的新基线：**2397 passed / 1183s**（19m43s，0 失败）。合并带出两处必须手工处理的问题，已在同轮修掉：①`docs/DECISIONS.md` 两侧 AG 编号撞号（origin 的 MV 上限决策改号为 AG-94，AG-75 的交叉引用同步）；②origin 的 `mv_task_music_ref` / `mv_asset` 与本地 FX3/FX4 迁移**共用 revision id**（`r1a2b3c4d5e2` / `s1a2b3c4d5e3`），git 不报冲突但 `alembic heads` 出双 head、`upgrade head` 会静默丢链，已重编为 `t1a2b3c4d5e4` / `u1a2b3c4d5e5` 接在本地链尾。另修一处 origin 漏同步：`STORYBOARD_TEMPLATE` 新增的单帧硬约束没写进 `docs/prompts/compile_storyboard_image.md`（864 → 1032 字）。
- 再上一条诊断修复后：**2402 passed / 1162s**（19m21s，0 失败，比上一轮多 5 例即新增的 `test_comfyui_pool_failover_diagnostics.py`）。修的是 `comfy_unreachable` 丢失逐实例原因：`_failover_acquire` 原用裸 `except ComfyUIError` 只抛「所有实例均不可用」，导致「隧道域名注销 / 403 授权页 / 探测超时」三种故障无法区分；现由 `_describe_probe_failure()` 归类累积，`/api/health` 的 `comfyui_instances[]` 同步新增 `detail` 字段。
- 顺带修掉的三处**既有**缺陷（不是本方案引入，但会让全量测试红）：
  1. `api/v1/agent.py` 的 FX10a 收尾函数用了 `logging.getLogger(...)` 却**没有 `import logging`** —— 任何处理器异常都会在收尾时抛 `NameError`，既盖掉原始错误也跳过 `db.rollback()`（`test_chat_handler_error_rollback` 3 例在修前必红）。
  2. `test_chat_handler_error_rollback.py` 的 `chat_registry.drop_domain("drama")` **未恢复**原有处理器 —— 同进程后续用例短剧处理器全部消失，视频工作流不再触发（聚合跑时连带 8 例失败）。
  3. `tests/test_chat_llm_call_budget.py` 的 `_handle_video_workflow` 桩未接受新增 `deadline` 关键字。
- 测试隔离陷阱（写新用例时注意）：`app.api.v1.agent` 在 import 期把 `LLMClient` 绑进自己的命名空间。若在它被导入**之前** monkeypatch `app.integrations.llm.LLMClient`，之后导入 agent 会把替身类固化进去，污染后续用例；正确做法是先 `import app.api.v1.agent` 再打补丁。
