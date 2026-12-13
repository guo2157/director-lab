# 系列重构 · 现状复核与缺口（P0）

> 复核对象：`docs/plan/系类重构.md` §1 的 B1–B12。
> 结论以实施前的代码为准；「处理」列说明本次是否修复及落点。

| # | 问题 | 复核结论 | 处理 |
| --- | --- | --- | --- |
| B1 | 正式续写流程排除 `previous_episode_not_confirmed` | 属实：`build_and_persist_for_episode` 显式过滤该 code | 已修复：恢复为阻断项，并补系列测试 |
| B2 | 续写接口接受任意 `target_episode_number`，缺失会建集 | 属实 | 已修复：`episode_workflow_service.assert_can_continue` 计算集号并拒绝不一致；旧接口保留一版但走同一门禁 |
| B3 | 续写页目标集号取「最大集号 + 1」 | 属实 | 已修复：续写页删除，统一由 `next-action` + 后端集号决定 |
| B4 | 无剧集时按钮叫「续写第 1 集」，用续写 prompt | 属实 | 已修复：第 1 集走 `episodes/first` + `episode_opening_system`；文案改为「创作第 1 集」 |
| B5 | 弹窗建系列不传设定、详情页把设定写死为已完成 | 属实 | 已修复：新建只填名称/创意，进入孵化；`setup_status` 由 `bible_ready` 驱动 |
| B6 | 前端无 `saveScript` 调用；手写剧本确认后 0 事实 | 属实 | 已修复：新增保存编辑、事实抽取/修改接口；确认要求 `facts_status ≥ extracted`，0 事实二次确认 |
| B7 | 确认/上下文总读全局最新快照 | 属实 | 已修复：基准快照取第 K-1 集；后续集按序回放并标 `needs_review` |
| B8 | `ensure_project` 写死 `novel` / `16:9`，确认不写正文 | 属实 | 已修复：删除 `ensure_project`；确认时创建 `creation_type=script` 项目、复制系列画幅与风格并写入剧本正文 |
| B9 | 系统提示词写死「儿童成长类」 | 属实 | 已修复：改为通用短剧编剧，题材作为数据注入 |
| B10 | 系列风格存展示名、题材单选，与单集项目不一致 | 属实 | 已修复：`style_config` 为唯一来源（存 value），旧字段服务层派生；迁移回填展示名→value |
| B11 | 「仅新建空剧集」产生占位集 | 属实 | 已修复：按钮删除；空剧集只作为失败重试的复用对象 |
| B12 | 影响分析只读且前端未接入 | 属实 | 已接入：修订入口先展示影响分析，确认后才生成草稿 |

## 额外核实

- **单集 Project 的剧本正文存储**：`script_version.content_snapshot` + `project.current_script_version_id`（单版本覆盖）。确认同步走该结构，未直接写 SQL。
- **AgentSession / AgentMessage 存在**，但其用途是导演台会话；孵化消息语义独立，新建 `series_incubation_messages`（记录在 DECISIONS AG-93 附近）。
- **E2E 工具**：仓库此前没有 Playwright 测试工程；本次新增 `frontend/e2e/series-e2e.mjs`（playwright-core + 本机 Chrome），未引入 `@playwright/test`。
- **真实库迁移**：只在临时库验证；真实库升级命令交给用户执行。
