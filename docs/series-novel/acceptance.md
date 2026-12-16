# 小说前置层（series-novel）端到端验收报告

> 执行计划：`docs/series-novel/implementation-plan.md`；实现说明：`docs/series/16-novel-prelayer-implementation.md`；
> 决策记录：`docs/DECISIONS.md` 末尾 AG-122 ~ AG-130。
> 验收日期：2026-12-16。

## 1. 验收环境与隔离

- **真实数据库**：未触碰（验收使用新建临时 SQLite，脚本内断言 `engine.url.database` 位于 `/tmp/series-novel-accept-*`）。
- **临时库路径**：`/tmp/series-novel-accept-v2frcgwk/accept.db`（媒体目录同隔离目录下 `media/`）。
- **LLM**：使用服务器已配置的真实模型（runtime settings，`deepseek-v4.1-flash`），未写入任何密钥或登录信息。
- **ComfyUI**：隔离临时环境未配置/未启动 ComfyUI，未尝试安装或恢复；出图与出片步骤标记为 **「待恢复 ComfyUI 后执行」**。
- **验证脚本**：`/tmp/acceptance_run.py`（隔离临时环境一次性驱动脚本，不提交入库；流程与生产服务层一致）。

## 2. 端到端流程结果

| 步骤 | 结果 | 证据 |
| --- | --- | --- |
| 新建隔离系列 | 通过 | 仅写入临时库，真实库未连接 |
| 导入 3 章样例小说（txt 文本）并切章 | 通过 | 切出 3 章、清洗后 778 字；原文回环断言通过（除换行/缩进清洗外一字不改）；导入批次 `acceptance_novel.txt`（utf-8 / auto / 3 章 / imported） |
| 逐章实体提取（真实 LLM，每次只装一章） | 通过 | 3 章均产出 characters/scenes/props/costumes/summary；见下方实体表 |
| 精确合并 + 合并候选 | 通过 | 3 个角色、5 个场景、4 个道具（active 12 个）；`铜哨` 按精确合并吸收到 `旧铜哨`（exact/merged 记录 1 条）；无未处理候选对 |
| 确认实体表 + 全书梗概 | 通过 | 12 个实体全部 confirmed；map-reduce 生成全书梗概（见临时库 `series.book_summary`） |
| 批量生成剧本（生成循环） | **3/3 通过** | 见下表；共保留 7 条过程稿（3 条 adapt + 4 条 normalize）；每轮报告与预算报告随稿留存 |
| 确认保存 | 通过 | 3 集 `generation_status=confirmed`；`series_script_versions` 3 条 + 项目 `script_version` 3 条，hash 一致 |
| 批量分析 | 通过（父任务 3/3 succeeded，0 skipped） | 3 个 `script_agent` 解析子任务入队；首集解析执行成功并确认解析版本 `current`（coverage passed） |
| 解析确认后的实体绑定钩子 | 通过 | 首集项目实体绑定到系列实体表 6 个（林动/苏婉/山门前/长廊/旧铜哨/提灯），0 新建重复实体；公共库暂无审核图片故引入 0（预期） |
| 按实体出图 / 审核入库 / 快照引用 | **待恢复 ComfyUI 后执行** | 单元与集成测试 `test_series_library_approval.py` 已覆盖同名不覆盖、审核后才入库、快照引用、别名引入与只出图一次；真实 GPU 出图待 ComfyUI 恢复后执行 |

### 实体提取结果（临时库）

- 角色：林动（1/2/3 章）、苏婉（1/2/3 章）、李明（2/3 章，别名含「戴斗笠的男人」）
- 场景：山门前（1）、长廊（1）、山脚客栈（2）、林动住处（3）、山道（3）
- 道具：旧铜哨（1/2/3，合并吸收「铜哨」）、提灯（1）、行囊（1/3）、地图（3）
- 造型/变体：由逐章提取结果进入实体表确认流程（无新增重复人物）

### 生成循环结果（真实 LLM）

| 集 | 结果 | 轮次 | 预估时长/镜头 | 说明 |
| --- | --- | --- | --- | --- |
| 第 1 集 | passed | 第 1 轮通过 | 88s / 26 镜 | adapt 1305 字 → normalize 1354 字，代码检查通过 |
| 第 2 集 | passed | 第 2 轮通过 | 第 1 轮 145s/45 镜（仅 budget error）→ 回灌后 79s/23 镜 | 真实触发「回灌只改 error 清单」闭环并收敛 |
| 第 3 集 | passed | 第 1 轮通过 | 74s / 21 镜 | adapt 1130 字 → normalize 1199 字，代码检查通过 |

### 真实 LLM 调用计数

- 正式验收运行：**15 次**（脚本对 `LLMClient.chat` 计数并在 >200 时抛错；14 次完成实体/剧本/确认，+1 次首集解析）。
- 验收前预跑（发现并修复「分镜字段标签被当对白」问题前）按调用路径上界估算 ≤ 15 次；两次合计 **< 30 次，远低于 200 次上限**。
- 为控制调用与耗时，验收在首集解析确认并验证绑定钩子后停止了后续两集已入队解析子任务（隔离临时库中状态为 running/queued，非失败）；不影响已完成的批量分析编排与首集真实解析证据。

## 3. 验收中发现并修复的问题

1. **真实 LLM 改写稿带分镜字段标签污染对白守恒**：adapt 模型输出 `镜头1 / 画面： / 运镜： / 光线： / 声音：` 等行，被 `_DIALOGUE_RE` 当作对白说话人，导致检查误报缺失 81 条台词。
   - 修复：扩展 `script_writing` / `dialogue_audit` / `source_index` / `coverage` / `script_checks` / `script_parse` 的保留前缀（含 `镜头N`、`画面/运镜/光线/声音/景别/时长/动作/人物/对白/台词/备注/环境声` 等）；`script_adapt_system` 提示词明确禁止输出分镜字段标签；外部提示词 `backend/workspace/prompts/parse_system.md` 同步造型行规则。
   - 复验：重新执行隔离验收，3 集剧本全部通过代码检查（第 2 集真实经历 1 轮回灌）。
2. **外置解析提示词漂移**：全量测试发现 `backend/workspace/prompts/parse_system.md` 未同步内置 `parse_system` 的造型行映射规则；已同步，`tests/test_prompt_store_consistency.py` 3 passed。

## 4. 门禁与测试

| 项 | 基线（P0） | 最终 |
| --- | --- | --- |
| 后端全量测试 | 2492 passed / 47 skipped | **2564 passed / 47 skipped / 0 failed**（834.41s；含新增 9 个专项测试文件；≥ 基线） |
| 新增专项测试 | — | 9 个测试文件（迁移、切章、实体合并、上下文预算、代码检查、生成循环、批量作业、审核入库、过期传播）全部通过 |
| 前端 `npm run build` | — | 通过（vue-tsc + vite） |
| 前端对比度检查 | — | `node scripts/check-contrast.mjs --fail` 通过 |
| 新增前端文件颜色/断点 | — | 新增 9 个视图/组件 0 处硬编码色值，仅使用 1100/768/480 标准断点 |
| 既有严格色值/断点检查 | 基线已有 9 个文件存在色值字面量、3 处非标准断点 | 未新增；按计划不改动无关历史文件 |
| `verify-series-v3.mjs` | — | 已增加 7 个新路由/保留路由冒烟；需已启动服务与浏览器，按硬停规则本次未启动/重启服务，未执行 |
| `backend/scripts/selftest_series_3ep.mjs` | — | 已扩展 `SELFTEST_NOVEL=1` 新流程全链路自测（`node --check` 通过） |

## 5. 结论

- 隔离临时库 + 真实 LLM 跑通「导入 3 章 → 切章 → 实体表（含合并）→ 批量生成剧本（第 2 集真实回灌通过）→ 确认 → 批量分析入队 → 首集解析确认 → 实体绑定钩子」；
- 真实 LLM 调用与 ComfyUI 约束均遵守：调用总数远低于 200，未触碰真实数据库，未重启服务，ComfyUI 相关出图/出片标记待恢复后执行；
- 前端完成流程栏、6 个流程视图、批量任务面板与单集详情抽屉，类型检查与构建通过。
