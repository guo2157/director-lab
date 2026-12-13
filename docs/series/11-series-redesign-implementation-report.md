# 系列化创作重设计 · 实施报告

> 对应 `docs/plan/系类重构.md`。本报告只写实际完成的内容，未完成项明确标注。

## 1. 已完成

### P0 · 现状复核与止血
- B1–B12 逐条复核结论：`docs/series/10-redesign-current-gap.md`
- 顺序门禁：`episode_workflow_service`，旧 `episodes/continue` 一并走门禁
- 上下文构建恢复「上一集未确认」阻断
- 错误码：`SERIES_NOT_READY`、`FIRST_EPISODE_REQUIRED`、`EPISODE_SEQUENCE_INVALID`、`EPISODE_ALREADY_RUNNING`、`PREVIOUS_EPISODE_NOT_CONFIRMED`、`IMPACT_REVIEW_REQUIRED`、`FACTS_NOT_EXTRACTED`、`EMPTY_FACTS_CONFIRM_REQUIRED`、`RISK_OVERRIDE_REQUIRED`、`ASPECT_RATIO_LOCKED`
- 系统提示词去掉「儿童成长类」

### P1 · 数据与状态
- Alembic `t1a2b3c4d5e4`：series / bible / episode / script 字段、`series_risk_overrides`、`series_incubation_messages`、`job.project_id` 可空，含回填与 downgrade
- Bible v2 读写、`bible_ready()`、旧数据兼容、锁定字段合并
- `style_config` 为唯一来源，`genre/style/target_audience` 由服务层派生
- `GET /series/{id}/next-action`、`GET /series/{id}/episodes/by-number/{n}`
- 画幅锁定：第 1 集开始制作后 `PATCH /series` 返回 `ASPECT_RATIO_LOCKED`

### P2 · 后端流程与 AI 能力
- 5 个提示词：`series_incubation_system`、`episode_opening_system`、`episode_continue_system`、`episode_fact_extraction_system`、`episode_director_summary_system`，并登记到 `prompt_registry`
- 孵化：轮次、记录、草稿保存、方向采纳、确认设定
- 首集/续写/重新生成/大纲展开，全部走门禁与幂等
- 事实抽取与人工修改
- 确认事务：K-1 基准快照、回放并标 `needs_review`、0 事实二次确认、风险绕过留痕、确认时创建生产项目并写入剧本正文
- 上下文：第 N-1 集快照、只放 user 来源设定、已知风险
- 修订与影响复核；导演总结
- 测试：`test_series_redesign.py`（19 条）、`test_series_api_flow.py`（1 条）+ 既有系列测试更新

### P3 · 前端三页
- 新建弹窗、孵化页、详情页、单集页、移动端双 Tab
- `useSeriesNextAction`、`useSeriesBusinessError`（带 `next_action` 的错误弹「去处理」）
- 旧三页删除，路由重定向

### P4 · 浏览器 E2E（mock LLM）
- 见 `docs/series/reports/P4-report.md`，全流程通过，截图在 `docs/uiux/screenshots/series-v2/`

## 2. 部分完成 / 未完成
- **真实 LLM 端到端**：已完成。`backend/scripts/e2e/real_llm_acceptance.py` 在临时库上跑通「孵化 → 确认设定 → AI 起草第 1 集 → 确认 → 导演总结 → 续写第 2 集 → 确认」，共 4 次 LLM 调用、159.5 秒，无题材偏移；报告见 `docs/series/eval/real-llm-e2e.md`。
- **图片 / 视频生成**：ComfyUI 已移除，按要求不恢复；确认剧本后的解析、资产、分镜、视频、合成标注为「待恢复 ComfyUI 后执行」。
- **全量后端测试基线对比**：已完成。全仓 `2319 passed / 3 failed`（17 分 33 秒）；3 条失败均与本次无关：`compile_storyboard_image.md` 文档漂移（改动前已存在）、`test_music_audio_content_type` 2 条（Python `mimetypes` 返回 `audio/wav` 而非 `audio/x-wav`）。系列相关 47 条全部通过。
- **真实库迁移**：未执行，命令交给用户。

## 3. 证据
- 前端：`vue-tsc --noEmit` 0 错误；`vite build` 通过
- 后端：系列相关 47 passed；回归子集 137 passed / 1 个既有失败
- 迁移：临时库 upgrade → downgrade → upgrade 通过
- E2E：10 个场景全部通过

## 4. 自主决定
见 `docs/DECISIONS.md` 第 6 节 AG-88～AG-98，以及 P4 报告中记录的两处实现修正。
