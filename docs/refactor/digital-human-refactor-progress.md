# 数字人口播模块重构 · 实施进度

方案全文见用户提供的《数字人口播模块重构与优化执行方案》。本文件只记**已落地的提交、实测证据与自主决定**，滚动更新。

基线：`main` @ `0a4ebe9`；后端全量基线 `2998 passed / 47 skipped / 0 failed`（1171s）。

## 进度表

| 阶段 | 项 | 状态 | 提交 |
| --- | --- | --- | --- |
| Phase 0 | 全量基线实测 + TTS 声明参数 / H3 槽位 / Qwen 压缩快照 | 完成 | `8fb2bd5` |
| Phase 0 | 真实 ComfyUI 生成耗时 / 显存对照组 | 未做（本机无 GPU，ComfyUI 在云端） | — |
| Phase 1 | P0-1 双图融合画幅 + `build_digital_master_workflow` + 尺寸归一化 | 完成 | `fb46b14` |
| Phase 1 | P0-2 参考图角色清单（composite/portrait/scene/prop/style）+ 旧请求兼容 | 完成 | `d50dd98` |
| Phase 1 | P0-3 `awaiting_master_confirmation` + confirm/regenerate API | 完成 | `d50dd98` |
| Phase 1 | P0-4 TTS 能力按工作流声明 + 未声明参数可追踪 | 完成 | `d50dd98` |
| Phase 1 | P0-6 / P0-7 校验统一（script 长度、角色组合、sing 张数） | 完成 | `d50dd98` / `fbf99eb` |
| Phase 1 | 前端：角色标签、能力驱动控件、母版确认、审核模式 | 完成（未浏览器实测） | `fbf99eb` |
| Phase 2 | TTS 持久化 job / 音频 draft 生命周期（`DigitalAudioJob` + 迁移 `k6a1b2c3d4f0`） | 完成 | `b65a965` |
| Phase 2 | 数字人档案库（`DigitalAvatarProfile` + CRUD + 建任务时快照为参考图） | 完成（后端） | `425a2f6` `de58f8b` |
| Phase 3 | 分镜/字幕/时间线确定性校验模块（纯函数） | 完成 | `35ffed0` `864e1f6` |
| Phase 3 | 文案→语义分镜（LLM 对齐 + 回退）+ `POST /digital/plan` | 完成 | `86aa308` |
| Phase 3 | `digital_shot`/`digital_caption` 落库 + `GET/PUT storyboard` + `PATCH shots/{id}` | 完成 | `b088470` |
| Phase 3 | 分镜接入任务状态机（分段视频全部成功 → `awaiting_storyboard_review`（仅 manual）；`POST /tasks/{id}/storyboard/confirm` → `concatenating`；前端「确认分镜」按钮） | 完成 | `bdde002` |
| Phase 4 | 镜头级配图重绘（`POST /tasks/{id}/shots/{shot_id}/image/generate`，先写临时文件再原子替换，失败保留旧图并写镜头 error_*；前端插图镜头行内「生成配图/重新生成」按钮） | 完成（替身客户端测试，未真机跑 T2I） | `e4cffd3` |
| Phase 3 | 镜头级体检与重试（`GET /storyboard/readiness` 逐镜缺料清单；`POST /shots/{id}/retry`：插图→重生成配图、主播→重试失败分段；合成遇缺料返回 422 `digital_shot_material_missing` 带 `missing_shots`；前端缺料标签 + 缺料时禁用「合成成片」+「重试分段」按钮） | 完成 | `daf6e94` |
| Phase 3 | 语义分镜、字幕时间轴、ASR/对齐 | 未开始 | — |
| Phase 4 | 时间线合成器（Ken Burns 静态 B-roll + concat + 一次性主音轨，纯模块未接线） | 完成 | `4357003` |
| Phase 4 | 字幕烧录（libass/ASS）+ 标题卡程序化文字渲染 | 完成 | `a49f40f` |
| Phase 4 | 字幕烧录接入时间线合成（`compose_timeline(..., captions=, caption_style=)`：mux 后烧录并保留主音轨；全部禁用/空字幕跳过） | 完成 | 本轮 |
| Phase 4 | 时间线装配器 `digital_render.py`（分镜+片段裁剪+B-roll+标题卡+字幕） | 完成 | `6ac23d0` |
| Phase 4 | 分镜成片接口 `POST /tasks/{id}/storyboard/render`（只跑合成） | 完成 | `5941383` |
| Phase 4 | 镜头图片素材绑定接口（B-roll 上传/读取） | 完成 | `c88bff8` |
| 云端兼容 | H3 标准节点模板 `wf_video_h3_ref2va_cloud_10s.json` + 按实例能力自动选模板 | 完成（真机视频待队列） | `de3634b` |
| 前端 | 数字人档案库面板 + 档案建任务 | 完成 | `eb56197` |
| 前端 | 分镜面板（生成/编辑/换图/合成） | 进行中（子任务） | — |
| Phase 4 | 字幕轨编辑接口（整轨替换 + 单条 PATCH） | 完成 | `66f3c49` |
| Phase 4 | B-roll 插图生成（T2I 工作流 + 生成器 + 批量补图接口/服务） | 完成（替身客户端测试，未真机跑 T2I） | `9b6d634` `15146ef` `36631a5` |
| Phase 4 | 时间线装配支持 broll_video 镜头 | 完成 | `73ec668` |
| Phase 4 | 拼接阶段接入分镜时间线（含 B-roll/标题卡走新装配，纯主播与 mv/sing 仍走旧拼接） | 完成 | `466b3fe` |
| Phase 4 | 分镜生成自动触发（母版关键帧完成后：有文案+有时长+尚无分镜时自动规划，LLM 失败回退模板，不覆盖已有分镜；`review_mode=auto` 也生成但不在分镜处停顿，待确认分镜关口仅限 manual） | 完成 | 本轮 |
| 验证 | 后端全量 3166 passed / 47 skipped（EXIT=0，19m19s） | 通过 | — |
| Phase 5 | Provider 抽象 + 候选引擎基准 | 未开始 | — |

## 自主决定（待用户复核）

| 编号 | 决定 | 理由 / 影响 |
| --- | --- | --- |
| D1 | `review_mode` 列默认 `auto`，但 POST 创建 digital 任务未传时按 `manual` 落库 | 历史任务行为不变；新口播默认走母版确认（方案 §2.3 推荐 manual） |
| D2 | 单图 `composite` 与「仅 portrait」都直接作为母版（不重绘），只做尺寸归一化后复制到 `keyframes/keyframe_001.png` | 方案 §3.1 要求单图不重绘；复制而非指向上传文件，避免更换参考图污染母版，也让 master_url 统一 |
| D3 | `fingerprint` 只在「非 16:9 画幅」或「显式角色清单」时追加新字段 | 旧任务指纹不变，历史同内容复用不失效（方案 §2.8 要求画幅/角色入指纹） |
| D4 | 数字人口播参考图上限放到 3 张（portrait + scene + prop），sing 仍 1–2 张 | prop 为可选素材；sing 保持旧约束避免回归 |
| D5 | `/api/mv/digital/audio` 的默认 CustomVoice 模板不再注入 `tts_speed`；语速只通过 `tts_emotion`（instruct）文案表达 | 模板未声明 `$tts_speed`，旧行为是静默丢弃；现在写入 `ignored_params` 可追踪 |
| D6 | 不加 `app/digital_human/` 新包，Phase 1 仍在 `app/mv/` 内新增 `references.py`，接口挂 `/api/mv` 下 | 方案 §4.2 允许第一阶段走 `/api/mv` 路由转发，避免一次性大搬迁 |
| D8 | 档案素材解析规则：有 `composite` 只用它；否则 `portrait` + 可选 `default_scene`；档案素材在建任务时**快照**进任务目录，不长期依赖档案文件 | 档案可改名换图而不影响历史任务；`reference_manifest` 与 `input_schema_version=roles` 语义一致 | `app/mv/avatars.py` |
| D9 | 档案用软归档（`archived=1`）而非物理删除，归档后名称可复用、文件保留 | 历史任务仍引用素材路径，物理删会导致回看 404 | `app/mv/avatars.py` |
| D7 | 迁移 `j5a1b2c3d4e9` 在 `mv_task` 表不存在时直接返回 | `mv_task` 历史上由 `create_all` 建立，全新库无该表，迁移必须可跳过 |

## 已知遗留 / 风险

- 真实 ComfyUI 端到端（三种画幅 × 三种人物图、5–10s A/B、显存峰值）未执行，不能声称性能/画质达标。
- 前端母版确认与角色下拉已补浏览器实测（见下「接管补充」）；仍只有 vue-tsc + vitest 覆盖的是：任务详情里母版确认/重绘按钮的点击回路（需要真实生成一份母版）。
- TTS job 状态仍在进程内内存（`app/mv/progress.py::_DIGITAL_AUDIO`），重启丢失 —— Phase 2 处理。
- 音频草稿 `media/mv/_uploads/digital_tts_*.wav` 仍受 24h 孤儿清理影响 —— Phase 2 处理。

## 接管补充（浏览器实测 / 静态检查）

- 数字人档案库面板（`/digital`）浏览器实测通过：空态「暂无数字人档案，可在右侧新建。」；
  未填名称点「创建档案」→ 提示「请填写档案名称」；3 个图片位（完整画面/身份图/场景基线）+
  2 张上传 → 创建 → toast「数字人档案已创建」→ 卡片「知识主播 · 浏览器验证 / 就绪 · 完整画面 · 人物图」，
  `GET /api/mv/digital/avatars` 落库 `dap_3818c2e5fa92`（`has_composite/has_portrait=true`、
  `voice_library_id=vl_805715cfbe8f`）；缩略图 `/api/mv/digital/avatars/{id}/image/composite` 720px；
  「使用」→ 选中态；「归档」→ 确认弹窗 → toast「档案已归档」→ 列表 0 条、API `items: []`；console 0 报错。
- Phase 1 前端（`/digital`）浏览器实测通过：母版审核方式默认「手动确认母版」+ 说明文案随选项切换（选项：手动确认母版 / 自动继续）；
  预设工作流 `supports_speed=false` → 页面无「语速」控件；上传 2 张参考图 → 角色标签自动「场景 / 人物」，
  角色下拉选项为 完整画面 / 人物 / 场景 / 道具 / 风格；选中档案后显示「已使用数字人档案：…（参考图由档案素材提供，无需再上传）」
  且参考图上传区消失；console 0 报错。测试档案已归档清理。
- 静态检查：`ruff_baseline --check` 通过（无新增；较基线少 27 条），提交 `a94bf7d`（`mv/api.py` 7 处参数转
  `Annotated`，`mv/media.py` 2 处多余 `int()`；注意 ruff 的不可变豁免不覆盖 `list[...]` 型参数）。
- 生产库迁移：`l7a1b2c3d4f1`（数字人档案库）与 `m8a1b2c3d4f2`（分镜/字幕）已应用到 `data/director_lab.db`。
- 回归：digital/mv/sing 相关测试 **183 passed**（含 `test_digital_avatar_profiles.py`、`test_digital_audio_jobs.py`）。

## 并发会话记录

- 2026-12-24 期间另一会话在同一仓库做唱歌（sing）改造：`d93375a`、`4123822`、`43f9cab` 等，
  并把 sing 也纳入 `awaiting_keyframe_confirmation` 关口（与 Phase 1 原「sing 自动继续」相反，
  已由其同步更新 `tests/test_digital_master_confirmation.py`）。需用户确认该行为是否保留。
- 为避免交叉污染：Phase 2/3/4 期间只提交本会话改动的具体路径，另一会话未提交的
  `api/v1/audio.py`、`voice_matching.py`、`services/tts_params.py`、`series_v3.py`、`assets.py` 等保持未暂存。
