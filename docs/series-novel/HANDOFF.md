# series-novel 交接说明（HANDOFF）

> 给自己/下一个接手 agent：先读本文件、`docs/series-novel/implementation-plan.md`、
> `docs/DECISIONS.md`（末尾「连续集小说前置层重构记录（series-novel）」条目）。

## 1. 任务目标

在现有连续集（基线 `686bacb`）之上增加「小说导入 → 切章 → 实体表 → 生成剧本 → 分析 →
按实体出图」前置层，不推翻系列层和单集流程。完整需求与已定决策见
`docs/series-novel/implementation-plan.md`（不是猜测，按它执行）。

## 2. 工作约定

- 在 `/home/ubuntu/director-lab` 直接工作，不建 worktree / clone。
- 每完成一个任务立即提交本地 `main`，提交信息前缀：
  `feat(series-novel):` / `fix(series-novel):` / `test(series-novel):` / `docs(series-novel):`；
  不推送、不建 PR。
- 每个任务的同一提交里更新本文件与 `implementation-plan.md` 顶部进度区块。
- 自主决定写入 `docs/DECISIONS.md` 并标注「Agent 自主决定，待用户复核」。
- 不碰真实数据库（测试/迁移只跑临时库）；不重启/停止服务；不推送远端；不改服务器配置。
- 真实 LLM 只在 P7 隔离验收系列使用，总数 ≤ 200；ComfyUI 不可用不尝试安装恢复。
- 不编造函数/接口/测试结果/提交号；敏感信息不写入任何文件或日志。

## 3. 环境与测试注意事项

- 后端虚拟环境：`backend/.venv`（Python 3.12）。直接运行会因系统 `LD_LIBRARY_PATH`
  优先加载 Trae 自带 `libsqlite3` 导致 `undefined symbol: sqlite3_deserialize`，
  **必须加前缀**：
  ```bash
  cd backend && LD_LIBRARY_PATH=/usr/lib/x86_64-linux-gnu .venv/bin/python -m pytest -q
  ```
- 运行 alembic 同理：`LD_LIBRARY_PATH=/usr/lib/x86_64-linux-gnu .venv/bin/alembic heads`。
- 前端：`cd frontend && npm run type-check` / 构建 / `node scripts/verify-series-v3.mjs`（视环境）。
- 测试会话已把 `DLAB_DATABASE_URL` 钉在临时目录，并禁止外部真实网络请求；真实 LLM 调用
  只能通过隔离验收脚本显式绕过测试守卫，不要在测试里发起真实请求。

## 4. 已做的自主决定索引

见 `docs/DECISIONS.md` 末尾「连续集小说前置层重构记录（series-novel）」小节，
每条 AG-xxx 均有：背景、选项、选择、理由、影响文件。

## 5. 如何恢复

1. 读 `docs/series-novel/implementation-plan.md` 顶部「当前进度」区块（当前阶段、下一项任务、
   最新提交、最新测试结果）。
2. 读 `docs/DECISIONS.md` series-novel 小节（AG-122 ~ AG-130）。
3. 跑 `git log --oneline -20` 与 `git status --porcelain`。
4. 若有未提交半成品：审查完整性，可用则补完提交，不可用则记录后回退。
5. 从「下一项任务」继续，按 P0 → P7 顺序推进。

## 6. 当前完成状态（2026-12-16）

- P0 → P7 已全部完成并本地提交（7 个提交：P1–P6 + P7）。
- 全量后端测试：2564 passed / 47 skipped / 0 failed（P0 基线 2492 / 47）。
- 前端：`npm run build` 通过；对比度检查通过；新增前端文件无硬编码色值、仅标准断点。
- 隔离验收报告：`docs/series-novel/acceptance.md`（真实 LLM 正式验收计数 15 次，未触碰真实库，未重启服务）。
- 待办：用户复核 `docs/DECISIONS.md` 中 AG-122 ~ AG-130（均标注「Agent 自主决定，待用户复核」）；
  ComfyUI 恢复后执行真实按实体出图 / 出片验收（当前标记待执行）；需要时在服务运行环境执行
  `verify-series-v3.mjs` 与 `SELFTEST_NOVEL=1 node backend/scripts/selftest_series_3ep.mjs`。
