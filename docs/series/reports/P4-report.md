# P4 阶段报告（浏览器 E2E，mock LLM）

## 1. 运行方式

- Mock LLM：`backend/scripts/e2e/mock_llm_server.py`（OpenAI 兼容 `/v1/chat/completions`，按系统提示词返回孵化 / 剧本 / 事实 / 导演总结四类固定 JSON）
- E2E 后端：`uvicorn app.main:app --port 8010`，`DLAB_DATABASE_URL` 指向 `.e2e/data/e2e.db` 临时库，`DLAB_RENDER_MOCK=true`
- E2E 前端：`vite --port 5174`，`DLAB_E2E_BACKEND_URL=http://127.0.0.1:8010`
- 用例：`frontend/e2e/series-e2e.mjs`（Playwright-core + 本机 Chrome，headless）

> 为避免打扰本机正在运行的用户服务（8000 / 5173），E2E 使用独立端口；`vite.config.ts` 增加 `DLAB_E2E_BACKEND_URL` 覆盖代理目标。

## 2. 覆盖用例（全部通过）

1. 新建系列 → 自动进入孵化页 → 3 张方向卡 + 一条追问 → 门槛未满足时确认按钮禁用
2. 采纳方向卡 → 确认设定 → 自动进入「创作第 1 集」
3. AI 起草第 1 集 → 生成完成进入审核 → 剧本正文来自 LLM → 确认 → 导演总结出现
4. 选方向续写第 2 集（集号自动为 2）→ 审核确认
5. 详情页主按钮为「续写第 3 集」
6. 第 3 集构思页展示上一集结尾；空剧集没有确认按钮
7. 直接访问第 9 集 → 提示集号非法 + 「去第 3 集」按钮
8. 修订第 1 集 → 影响弹窗 → 生成修订草稿 → 重新抽取事实 → 确认 → 第 2 集变为需复核
9. 第 2 集复核通过 → 恢复已确认
10. 桌面 1440×900 与移动端 390×844 截图，页面无运行时报错

## 3. 截图

已保存到 `docs/uiux/screenshots/series-v2/`：

- `setup-desktop.png`、`setup-mobile-chat.png`、`setup-mobile-bible.png`
- `detail-desktop.png`、`detail-mobile.png`
- `episode-idea-desktop.png`、`episode-confirmed-desktop.png`、`episode-mobile.png`

## 4. 过程中修复的问题

- 移动端孵化页 Tab 标签为空：naive-ui `NTabs` 在本页组合下未渲染 label，改为自绘两段式切换按钮。
- 修订后再次确认被 `IMPACT_REVIEW_REQUIRED` 拦截：修订入口已做过影响确认，把 `impact_acknowledged` 写入草稿，确认事务读取后不再重复要求；补充对应单元测试。
- 生成失败后剧集停留在 `analyzing` 导致门禁永远显示「生成中」：执行器失败分支把状态退回 `draft`。

## 5. 备注

- 运行 E2E 时若 CWD 在 `backend/`，`./data/runtime_settings.json` 会被加载，可能连真实 LLM；应把后端进程 CWD 放到临时目录并用 `--app-dir` 启动，确保走 mock。
