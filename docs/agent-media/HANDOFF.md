# 音乐与 MV 对话化 · 交接说明（HANDOFF）

> 计划正文：`docs/agent-media/media-chat-plan.md`（v3 定稿，2026-12-08）
> 任务清单：`docs/agent-media/implementation-plan.md`
> 基线：`main@6db2830`

## 1. 这次要做什么

在同一个导演台会话里，让用户能完成短剧、音乐、MV 三类任务。音乐和 MV 都走对话：歌词确认、参数确认、关键帧确认、成片播放，进度显示在任务卡上。短剧增加「下一步」按钮，可以一路推进到导出。

## 2. 基线（MC0 实测，2026-12-08）

| 项目 | 结果 |
|---|---|
| 后端全量 pytest | 1957 passed / 0 failed，584.86s |
| 前端 `npx vue-tsc --noEmit` | 通过（无报错） |
| 起始工作区 | 干净（`main@6db2830`） |
| 真实库 | 未触碰 |

后续每个阶段的门禁都以这条基线为准：通过数不少于 1957，失败数为 0。

**最新全量（MC9 收尾，2026-12-10）**：后端 **2279 passed / 0 failed**（671.14s）；`vue-tsc -b` 退出码 0。较 MC7 的 2264 增加 15 条，来自 `test_chat_media_switch.py` 与注册表测试的补充。

## 3. 硬性约束速查

- 直接在 `main` 上工作，每个任务一次本地提交，提交信息以 `MC<n>` 开头。不推送、不开 PR、不建 worktree。
- 测试命令：后端 `cd backend && .venv/bin/python -m pytest -q`；前端 `cd frontend && npx vue-tsc --noEmit`。
- 已有测试不删除、不跳过、不放宽断言。
- 迁移只加可空列或索引，必须带回退。
- **禁止修改**：`services/planner.py`、`services/agent_runtime.py`、`services/goal_spec.py`；资产库和审核的表结构；`worker/scheduler.py` 的调度优先级；`music/executor.py` 和 `mv/executor.py` 的生成与拼接核心逻辑。
- **只允许**在音乐和 MV 的 executor / service 里加钩子、只读函数和 `create_task_from_paths`。
- **不能打开的开关**：`agent_runtime_chat_enabled`、全局审核开关。
  - `DLAB_AGENT_MEDIA_CHAT_ENABLED` 已在 MC9 落地（默认 `false`），代码可随时打开；但**生产环境建议等 MC8 真机验收通过后再开**（见 DECISIONS AG-85）。关闭时媒体处理器不注册，命中音乐 / MV 直接回提示语。

## 4. 只有这 4 种情况必须停下

1. 真实库 `backend/data/director_lab.db` 的业务数据可能被修改
2. 需要重启、停止或重载线上服务
3. 需要推送到远端
4. 需要修改 `.env` 或 `data/runtime_settings.json`

其余问题自己找根因解决，自主决定写进 `docs/DECISIONS.md`（标「Agent 自主决定，待用户复核」）。

## 5. 阶段顺序与依赖

```
MC0 基线 → MC1a 路由修正 → MC1b 处理器注册化 → MC2 待确认卡统一
 → MC2b 短剧下一步 → MC3 媒体任务桥 → MC4 音乐对话 → MC5 MV 对话
 → MC6 串联 → MC7 mock 端到端 → MC8 真机验收 → MC9 文档和开关
```

依赖关系：
- MC2 的隔离门禁 `test_chat_pending_domain_isolation.py` 不通过，不能进入 MC4。
- MC3 是 MC4、MC5 的前置（任务桥和产物构造函数）。回滚 MC3 时，要连同 MC4–MC6 一起回滚。
- MC8 需要真实 ComfyUI：先只读检查，不可用就标「待恢复 ComfyUI 后执行」，继续 MC9。

## 6. 接手方式

1. 先读 `media-chat-plan.md` 的 §1（完成标准）、§2（决策）、§3（硬性约束）、§4（问题清单）。
2. 再看 `implementation-plan.md` 顶部的「当前进度」，从未勾选的第一个阶段继续。
3. 每完成一个任务，在同一次提交里勾选清单并写上提交号。
4. 每个阶段结束按计划 §12 的模板写阶段报告，然后自动进入下一阶段。

## 8. 当前状态（MC7～MC9 之后）

| 阶段 | 状态 | 关键产出 |
|---|---|---|
| MC1a～MC6 | 已完成 | 见各阶段提交 |
| MC7 mock 端到端 | 已完成（`31ff8de`） | `test_chat_media_e2e.py` 33 场景；修出并修掉 3 处真实缺陷 |
| MC8 真机验收 | **待恢复 ComfyUI 后执行** | `real-gpu-acceptance.md` 记录只读检查证据与恢复后操作步骤 |
| MC9 文档和开关 | 已完成 | `DLAB_AGENT_MEDIA_CHAT_ENABLED`（默认关闭）+ `test_chat_media_switch.py` |

**MC8 顺延原因**：配置中的 ComfyUI 实例隧道已失效——`GET {base_url}/system_stats` 与 `/queue` 均返回 403（Cloud Studio 门户拦截页而非 ComfyUI），`comfyui_health.json` 中该实例 `fail_count=11489`、熔断常开。音乐执行器不读 `render_mock`，无 GPU 时必然 `comfy_unreachable`，因此成片验收与截图只能等实例恢复。

**MC9 开关行为**：
- 生产默认关闭（`config.py::agent_media_chat_enabled = False`）；测试环境由 `conftest.py` 默认打开，保住宿主媒体对话用例的断言。
- 每次 `/chat` 前调用 `handlers.sync_media_handlers()` 同步注册表（幂等），因此经 `PUT /api/settings` 改动免重启生效，且持久化到 `data/runtime_settings.json`。
- 关闭时命中音乐 / MV 领域直接返回 `route_action=media_chat_disabled`，拦截点位于**焦点切换之前**，不写任务、不调模型、不改焦点。

**恢复 ComfyUI 后要做的事**：按 `real-gpu-acceptance.md` §3 执行（接入确认 → 音乐跑 1 次 → MV 跑 1 次 → 截图 → 回填 MV 文档 §11），然后才能把 `DLAB_AGENT_MEDIA_CHAT_ENABLED` 打开。

## 7. 开工前要读的既有文档

- `docs/agent-runtime/HANDOFF.md` §2–§4（工作方式）
- `docs/music/音乐模块开发确认文档.md`（音乐模块 V1 边界）
- `docs/music/MV模块开发确认文档.md`（MV 模块 V1 边界，§11 分段档位门禁）
- `docs/DECISIONS.md` §6（AG-65～AG-77 为本计划对应的用户决定，AG-78～AG-86 为实现期补充的决策记录）
