# P3 阶段报告（系列化创作重设计 · 前端页面与交互改造）

> 本次按 `docs/plan/系类重构.md` 的 §4.9 实施前端三页与交互重构，并补齐这些页面真实依赖的后端接口（对应文档 P1/P2 的必要子集）。
> 没有执行真实数据库迁移，也没有调用真实 LLM 做验收；原因见「遗留问题」。

## 1. 改动范围

### 后端（接口 + 服务 + 迁移）

- 数据层
  - `series` 新增 `setup_status / aspect_ratio / style_config / episode_spec`
  - `series_bible_versions` 新增 `status / confirmed_at`
  - `series_episodes` 新增 `review_reason`，`script_status` 支持 `needs_review`
  - `series_script_versions` 新增 `source / facts_status / is_outline / director_summary`
  - 新增 `series_risk_overrides`、`series_incubation_messages`
  - `story_events.fact_status` 支持 `superseded`
  - `job.project_id` 改为可空
  - 迁移：`alembic/versions/t1a2b3c4d5e4_series_redesign.py`（含回填与 downgrade）
- 服务层
  - 新增 `episode_workflow_service`（next-action 与顺序门禁）
  - 新增 `incubation_service`（孵化轮次、草稿合并、方向卡采纳、确认设定）
  - 新增 `fact_extraction_service`（剧情事实抽取）
  - 新增 `director_summary_service`（导演总结与下一集方向）
  - 新增 `snapshot_service`（第 K-1 集基准快照、按集回放）
  - 新增 `project_sync_service`（确认时创建生产项目并写入剧本正文）
  - 新增 `revision_service`（修订、影响复核通过）
  - `state_commit_service` 增强确认事务（事实门槛、0 事实二次确认、风险绕过、影响确认、回放、快照基准、项目同步）
  - `context_builder_service` 改为第 N-1 集快照、只放 user 来源设定、恢复上一集未确认阻断
  - `episode_writing_service` 系统提示词去掉「儿童成长类」，新增开篇 prompt、大纲模式、来源与事实状态
  - `series_executor` 生成失败时把剧集从 `analyzing` 退回 `draft`，避免门禁误判任务仍在运行
  - `prompt_registry` 补齐 4 个新提示词元数据（孵化、开篇、事实抽取、导演总结）
- 接口
  - 新增 `GET /series/{id}/next-action`
  - 新增 `GET /series/{id}/episodes/by-number/{n}`
  - 新增补：孵化 `GET/POST /series/{id}/incubation*`、`PUT /series/{id}/bible/draft`、`POST /series/{id}/bible/confirm`
  - 新增 `POST /series/{id}/episodes/first`、`POST /series/{id}/episodes/next`
  - 新增 `POST /episodes/{id}/regenerate`、`POST /episodes/{id}/scripts/{sid}/expand`
  - 新增 `POST /episodes/{id}/scripts/{sid}/extract-facts`、`PUT /episodes/{id}/scripts/{sid}/facts`
  - 新增 `GET /episodes/{id}/director-summary`
  - 新增 `POST /episodes/{id}/revisions`、`POST /episodes/{id}/impact-review/accept`
  - 旧 `episodes/continue` 改为内部走同一门禁

### 前端

- 路由：新增 `series-setup`、`series-episode`；`/series/create` 重定向到 `/series?create=1`；`/series/:id/continue`、`/episodes/:id/review` 改为重定向页
- 新建弹窗：系列只保留「名称 + 一句话创意」，创建后直接进孵化页
- 新增页面：`SeriesSetupView.vue`、`SeriesEpisodeView.vue`
- 重写页面：`SeriesDetailView.vue`
- 新增组件：`BibleCard.vue`、`CharacterCardEditor.vue`、`IncubationChat.vue`、`DirectionCards.vue`、`EpisodeIdeaPanel.vue`、`EpisodeReviewPanel.vue`、`EpisodeConfirmedPanel.vue`
- 新增 `composables/useSeriesNextAction.ts`
- `api/series.ts`、`types/series.ts` 按新契约补齐
- 删除：`SeriesCreateView.vue`、`SeriesContinueView.vue`、`EpisodeReviewView.vue`

## 2. 门禁结果

- 后端
  - 系列相关测试（全量）：`test_series_redesign.py`、`test_series_api_flow.py`、`test_series_management.py`、`test_series_mock_e2e.py`、`test_series_impact_analysis.py` 共 **47 passed**
  - 全仓全量：**2319 passed / 3 failed**（耗时 17 分 33 秒）
    - `test_prompt_docs_sync.py::test_doc_template_matches_runtime[compile_storyboard_image]`：`docs/prompts/compile_storyboard_image.md` 与运行时常量此前已不一致，本次未改这两处
    - `test_music_audio_content_type.py` 2 条：断言 `audio/x-wav`，当前 Python `mimetypes` 返回 `audio/wav`，属环境差异
  - 以上 3 条均与本次系列改动无关，系列相关用例全部通过
- 前端
  - `npx vue-tsc --noEmit`：通过（0 错误）
  - `npx vite build`：通过
  - 浏览器 E2E（mock LLM）：全部通过，详见 `P4-report.md` 与 `docs/uiux/screenshots/series-v2/`
- 迁移
  - 临时 SQLite 库验证 `upgrade head → downgrade -1 → upgrade head` 全部成功
  - **真实库未执行**

## 3. 偏离文档之处

1. 导演总结惰性生成而非后台队列（AG-90）。
2. 事实抽取为同步接口，前端保存后显式触发（AG-91）。
3. 修订只生成基于原稿的手写草稿，不直接 AI 重写（AG-92）。
4. 移动端孵化页的双 Tab 已补齐（自绘切换按钮，未使用 naive-ui Tabs）。
5. 带 `next_action` 的业务错误已统一处理：`useSeriesBusinessError` 弹「去处理」按钮并跳转。

## 4. 遗留问题

1. **真实库迁移未执行**：需用户在自己的环境执行
   `cd backend && python -m alembic upgrade head`（执行前建议备份 `data/director_lab.db`）。
2. **真实 LLM 端到端未验收**：孵化、事实抽取、导演总结、AI 起草均未调用真实模型；验收要求的总调用上限 50 次与隔离验收系列尚未执行。
3. **ComfyUI 相关步骤未执行**：确认剧本后的解析、资产、分镜、视频、合成均标注为「待恢复 ComfyUI 后执行」。
4. **浏览器 E2E 未跑**：仓库未配置 Playwright 测试工程，本次未新增；建议在 P4 补齐。
5. `docs/series/04-frontend-design.md` 描述的旧三页交互已被本次重写覆盖，后续需要按新页面结构再更新该文档。
