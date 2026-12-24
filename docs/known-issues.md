# 剩余问题、限制和后续建议

- 记录日期：2026-10-26

## 一、进行中事项（非故障）

1. **分镜视频生成（阶段 F）后台进行中**
   - 8 镜头任务已提交（ref2va 工作流），镜头 1 运行中，其余 7 个排队
   - H3 单镜约 20-25 分钟（A10），串行预计约 3 小时完成
   - 监控方式：`tail -f /tmp/clip_monitor2.log`（每 60 秒记录任务状态分布）
   - 完成后可执行：`POST /api/projects/prj_c4d1175b2c70/compose`（合成）→ `POST /api/projects/prj_c4d1175b2c70/export`（导出，需 composition_id）

2. **镜头 1 TTS 音频任务排队中**（job_61462f84eb7b），worker 串行调度，排在 clip 任务之后

3. **合成任务排队中**（job_2947fc9e68ed），依赖 clip 完成

## 二、本次修复引入的变更（需知悉）

1. **executor.py 新增 clip 自动参数注入**（已备份 executor.py.bak_20261026）
   - ref_image（当前镜头分镜图）/ ref_prev_frame（上镜末帧）/ H3 width/height / length（帧数换算）
   - 回归测试 59 passed；建议后续补充针对该逻辑的单元测试
2. **ref2va 设为 video 类型默认工作流**（原三个 video 工作流均无默认标记，兜底匹配不可控）
3. **comfyui_job_timeout_seconds 600→1800**（H3 真实生成时长约 20-25 分钟）
4. **alembic 迁移 1283779e3172 已应用**（asset.quality_status 列）
5. **frontend/dist 属主修正为 ubuntu**

## 三、遗留问题与建议

1. **工作流默认标记缺失**：建议为各类型工作流显式设置 is_default（image/tts 类型同样存在兜底匹配不可控问题）
2. **retry 产生新任务 ID**：多次重试会产生重复任务（本次已手动取消 2 个）；建议前端重试时提示已有排队中的重试任务
3. **H3 硬件基准未校准**：工作流 meta 标注 pending_benchmark；本次实测 A10 单镜约 20-25 分钟，建议回填 meta
4. **worker 日志信息量少**：dlab_worker.log 仅记录调度行，建议补充任务级错误详情（当前需查 API/数据库）
5. **runtime_settings.json 属主 root**：与运行进程一致无功能问题，但建议统一为服务专用用户管理
6. **历史失败任务残留**：数据库中存在早期失败记录（LLM 401/502、参数缺失等），均为修复前产生，不影响当前流程

## 四、从剧本输入重新运行全流程的方法

1. 创建项目：`POST /api/projects`（creation_type=script，aspect_ratio）
2. 输入剧本并评估：`POST /api/projects/{id}/script`（estimate）
3. 选择范围并解析：parse（LLM 生成角色/场景/道具/镜头）
4. 资产图：逐个 `POST /api/characters/{id}/generate`、`/api/scenes/{id}/generate-baseline`、`/api/props/{id}/generate`
5. 分镜图：`POST /api/projects/{id}/generate`（target=keyframe）→ 确认 `POST /api/projects/{id}/keyframe/confirm`
6. 分镜视频：`POST /api/projects/{id}/generate`（target=clip，默认 ref2va 工作流）
7. 音频：`POST /api/shots/{id}/generate`（target=audio）
8. 合成：`POST /api/projects/{id}/compose` → 导出：`POST /api/projects/{id}/export`（composition_id）

## 五、需要人工介入的事项

- 等待 8 镜视频生成完成后，人工审核视频质量（人物一致性/镜头衔接/音画同步）
- 合成与导出完成后，人工确认成片并下载（GET /api/exports/{id}/download）

---

## 2026-10-26 修复记录（代码层修复与测试）

1. 工作流默认标记补齐：image 类型默认 wf_image_ref_qwen_edit（wf_8f52e2b0512c），tts 类型默认 wf_tts_qwen3_custom_voice（wf_ccf45b3f0c1a），video 默认保持 wf_video_h3_ref2va。
2. 在途任务去重（幂等性）：
   - 单镜生成/重做：同镜头同目标已有 queued/running 任务时返回 409 job_in_flight（generate.py _check_inflight_duplicate）。
   - 批量生成（场景/项目）：跳过在途镜头，响应新增 skipped 字段报告原因（generate.py _filter_inflight）。
   - 任务重试/批量重试：同镜头同目标在途时拒绝或跳过（jobs.py）。
3. worker 任务级日志：executor.py 在任务成功/失败时输出任务 ID、类型、镜头、错误码与消息（dlab_worker.log 可诊断性）。
4. clip 自动参数注入可追溯：注入的 width/height/length 与 ref_image/ref_prev_frame 持久化到 job.input_snapshot（injected_params/injected_media）。
5. 新增单元测试 tests/test_clip_inject_and_dedup.py（5 个用例：注入参数、length 收敛、单镜去重、重试去重、批量跳过）；全量回归 94 passed。
6. 服务已重启加载新代码（uvicorn :8000 + worker.scheduler），API 健康检查 200。

### 未解决（外部依赖阻塞）
- ComfyUI 实例（cloudstudio）已失效（HTTP 403），8 个 clip 任务、TTS、合成任务失败（comfy_timeout/comfy_unreachable/output_missing）。实例恢复后可通过 POST /api/jobs/{id}/retry 或 /api/jobs/projects/{id}/retry-failed 重跑，去重逻辑已保证不会产生重复任务。
- H3 硬件基准未校准（A10 单镜 20-25 分钟，建议回填 meta）。
- runtime_settings.json 属主 root，建议统一服务用户。

---

## 2026-12-24 修复记录（迁移外键 + ComfyUI 实例状态）

### 已修
1. 迁移 `i3a1b4c5d6e8`（全局音色库三来源）在真库上静默失败：`batch_alter_table('job')` 重建表时，`job_event` / `job_input_ref` 有行引用 job，而 `alembic/env.py` 的迁移连接开了 `PRAGMA foreign_keys=ON`，`DROP TABLE job` 报 `FOREIGN KEY constraint failed`；SQLite 非事务 DDL 让 voice_library 的 6 个新列已落库、`alembic_version` 却停在 `h2a1b3c4d5e7`，每次启动重跑都失败（`自动迁移失败（不阻断启动）`），并且残留 `_alembic_tmp_job`。
   - 修复：`alembic/env.py` 迁移连接改为 `PRAGMA foreign_keys=OFF`（应用运行时 `app/core/database.py` 仍 ON，外键纪律不变）；`i3a1b4c5d6e8` 自身幂等（列/可空性已到位则跳过，downgrade 有 `project_id IS NULL` 行时不回缩 NOT NULL）。
   - 真库已补齐：停服备份 `/home/ubuntu/backups/director_lab_20261224_105547_pre_voicefix.db` → 重建 job（project_id 可空，12 个索引重建，440 行不丢）→ 版本号提到 head → `PRAGMA foreign_key_check` 0 违规。
   - 回归测试 `tests/test_global_voice_library_migration.py`（带子表行数据升级+往返、半成品列幂等）；`tests/test_series_novel_migration.py` 的 `NEW_REVISION` 同步到 `i3a1b4c5d6e8`。
   - 顺手清掉上游提交带进 ruff 基线的 16 条新增告警（voice_library.py B008×8 + I001 + UP017、main.py I001、两个音色库测试的 C408/UP017/RUF059×2），`ruff_baseline.py --check` 重新通过。

### 未解决（外部依赖阻塞，需要人工起云端 GPU）
- 两个 ComfyUI 实例都不可达（2026-12-24 13:5x 实测）：
  - `https://19eadedf31ad4bc2b80aba2e0b31951f--8188.ap-shanghai2.cloudstudio.club/` → HTTP 403 Cloud Studio 门户拦截页（工作空间未启动/已过期，DNS 正常解析到腾讯云 CLB）。配置里本来就是 `enabled:false`。
  - `https://december-efficiently-instead-freedom.trycloudflare.com/` → 域名无法解析（cloudflared 隧道随源机关机失效），当前是唯一 `enabled:true` 实例。
  - 仓库与 health 记录里出现过的 44 个候选地址全部探活 `/system_stats`：无一存活（colab.dev / seetacloud 8080 / 其余 trycloudflare 均 404 或 TLS 断开）。本机无 GPU、无本地 ComfyUI，docker 里只有 agent2api，无法自建。
- 恢复步骤（有新地址后一条命令即可）：把新的 ComfyUI 地址交给服务，然后重启 worker 让在途失败任务按 stall 规则重跑或手动重试：
  ```bash
  curl -X PUT http://127.0.0.1/api/settings/comfyui-instances \
    -H 'Content-Type: application/json' \
    -d '[{"base_url":"<新的 ComfyUI 地址>/","weight":1,"enabled":true}]'
  curl -X POST http://127.0.0.1/api/settings/comfyui-instances/test   # 探活
  ```
  注意：Cloud Studio 工作空间启动后的固定域名与旧地址一致（`<workspace-id>--8188.ap-shanghai2.cloudstudio.club`）时，只需把该条目改回 `enabled:true`；换 trycloudflare 隧道的话每次隧道重启域名都会轮换，必须重新填。
- GPU 侧起服务与模型下载脚本：`docs/model/cloudstudio_comfyui_qwen21_h3_setup.py`（或 `autodl_comfyui_qwen21_h3_setup.py`），隧道 `cloudflared tunnel --url http://127.0.0.1:8188`。

---

## 2026-12-24 音色库试听链路修复（浏览器实测驱动）

背景：ComfyUI 实例恢复后，用 Playwright 实测 `/voices` 页面的系统音色 / 设计音色 / 克隆音色。

### 已修
1. `GET /api/jobs/{id}` 对试听任务 500：`JobOut.project_id` 仍是必填 `str`，而迁移 `i3a1b4c5d6e8` 已把 `job.project_id` 放松为可空（全局试听任务 `project_id=None`）。改为 `str | None`。
2. 预设音色试听提交 ComfyUI 报 `value_not_in_list: speaker 'female_f'`：`_tts_snapshot` 用 `voice_code`（库内编号）当 speaker，工作流只认模型别名。预设来源改用 `speaker_id`（Vivian / Uncle_Fu …）。
3. 试听缓存 URL 缺 `/api` 前缀（`/assets/{id}/file` 被 nginx 当成前端静态资源 404）：`voice_library` 的 `preview_url` 与缓存命中响应改为 `/api/assets/{id}/file`；缓存命中前校验音频文件存在，丢了就回退重新合成。
4. 全局试听任务无限 `requeued_after_exception`：`asset.project_id NOT NULL` + 试听任务 `project_id=None` → 产物落库必然 IntegrityError，worker 每 2s 重排队（266s 才跑完）。新增 `executor._asset_owner_project_id`，全局试听产物挂到软删除系统项目 `prj_voice_library_cache`（列表/选择器不可见，FK 成立）。
5. 草稿试听音频保存后不再重复合成：`POST /api/voice-library` 新增可选 `preview_job_id`，校验来源/提示词/参考音频一致后把草稿任务的音频资产直接写成音色的 `preview_asset_id`；前端 `VoicePreviewControls` 的 `ready` 事件带上 `job_id`，`VoiceEditorModal` 保存时传 `preview_job_id`。
6. 数据修复：`女性音色 F` / `女性音色 H` 的 `preview_asset_id` 指向的 asset 行丢失（mp3 仍在盘上），按兄弟行结构补回，未重新生成。备份 `backend/data/backups/director_lab.db.bak-voice-preview-repair-*`。
7. `男性音色 E` 原本没有试听音频，实测生成一次并回写缓存（`ast_518c7ec25f0d`）。
8. 克隆音色「参考文本选填」是错的：`Qwen3VoiceClone` 节点没有 `ref_text` 直接 `ValueError`；留空时工作流模板里的示例 `ref_text: "你好。"` 会留着，与参考音频内容不符，实测 7 字试听合成出 **163.8s**（= 2048 max_new_tokens ÷ 12.5Hz 打满）的循环长音。
   - 修：`_source_values(clone)` 要求 `reference_text` 非空（422 `voice_reference_text_required`），`capabilities.clone_upload.reference_text_optional=False`；前端 `VoiceEditorModal` 参考文本标必填并纳入 `canPreviewDraft`；`tts_params.build_preview_params` 克隆分支始终显式写 `tts_ref_text`（与 `build_params` 同口径），不再让模板默认值漏进提交参数。
   - 实测：上传 3.4s 参考音频 + 对应文本 → 草稿试听 2.32s 正常音频；留空时草稿按钮禁用、接口 422。
9. 预设音色重复建档：唯一性只校验 `voice_code`，而「新建音色 → 模型音色」下拉在新条目里写的是模型别名（`voice_code=Sohee`），与历史条目（`voice_code=female_i` + `speaker_id=Sohee`）不同键 → 同一模型音色可在库里存两条（实测建出 `素熙` 与 `女性音色 I` 同声）。改为预设来源同时按 `speaker_id` 唯一（409 `voice_preset_exists`，消息带上已有条目名）。测试条目已删，库回到 9 预设 + 1 设计 + 1 克隆。
   - 管理类交互实测（Playwright）：来源页签计数、关键词搜索、性别筛选、已停用筛选空态、编辑资料（风格改后复原，接口落库一致）、启停开关（停用后卡片置灰 + 状态「已停用」，接口 enabled=False）、删除确认弹窗与删除生效，控制台仅有预期的那条 409。
   - 外网真实录音实测：下载 OSR 哈佛句 `OSR_us_000_0010_8k.wav`（8k wav，33.6s）截 0–10.85s（哈佛句 1–3，whisper tiny.en 转写核对），经浏览器「声音克隆」上传 11.0s + 参考文本 + 英文 → 草稿试听 36.3s 生成 2.86s mp3 → 保存 → 标准试听 `cached:true`（`ast_7ae56a72d8b0`）→ 刷新仍命中；产物经 whisper 回听为「你好，这是音色试听。」音色条目 `vl_f1f81ea682fb`。
   - 自定义试听/错误态/上传补充实测：预设与克隆卡片「自定义试听」换文案分别 32.2s→7.92s、24.1s→4.0s，标准缓存仍为原 asset（`ast_20bc1aba6f78` / `ast_7ae56a72d8b0`）；拦截任务轮询返回 failed 时卡片显示 `.preview-error`「ComfyUI 实例不可达（客户端模拟失败）」且按钮回到「生成并试听」，取消拦截后重试成功（14.1s→1.52s）；上传 22MB 拒绝「音频不能超过 20MB」，flac / m4a 均接受（11.0 秒）；编辑弹窗对预设/克隆的「模型音色/参考文本」只读，名称/风格/资料描述可改并回写。
   - 跨页调用方实测：`/digital`（音频来源「生成音频」）里的 `VoiceLibraryPicker` 列出 12 条启用音色、搜「哈佛」命中 1 条、选中克隆音色并试听 `cached:true`（2.8s 自动播放）、点「管理音色库」跳 `/voices`；`/project/{id}/assets` 角色卡片「音色」→ VoiceConfigDrawer（标题「角色配音 · 全局音色」）内 picker 12 条、选中设计音色、试听 `cached:true`（`ast_fa8b49c0ea44`）。测试项目/角色已删。
   - 边界路径实测：被引用音色点删除 → 提示「该音色已被作品引用，禁止删除，已保持为停用状态」并置灰（条目保留，未删）；参考音频 1.2s / 35.0s / .txt 分别提示时长与格式错误，后端 `/upload` 对应 422 `voice_reference_duration` / `voice_reference_format`；768 / 480 视口单列无横向溢出；项目列表「音色库」入口跳转 `/voices` 正常。测试用的临时音色/项目/角色已清理，库回到 11 条（9 预设 + 1 设计 + 1 克隆，全部启用且有试听缓存）。

10. 同源缺陷（沿用上面同一类根因，本轮一并修掉）：
   - `api/v1/audio.py` ×2（`voices/{id}/preview`、`voices/{id}/preview/cache`）与 `api/v1/voice_matching.py` ×1 的 `audio_url` 缺 `/api` 前缀 → 前端拿到 404 静音地址（实测 `/assets/ast_xx/file` 404 而 `/api/assets/ast_xx/file` 200）。
   - `tts_params.resolve_voice_profile` 对预设库条目把 `voice_id` 写成库内编号 `voice_code`（female_f / female_g）→ 角色/旁白生成提 `value_not_in_list`；改为预设取 `speaker_id`（Vivian / Serena），设计/克隆仍取 `voice_code`。实测库里唯一的引用条目 `vp_5b33cddb62de` 解析后 `voice_id=Serena`。
   - `POST /api/audio/characters/{id}/voices` 未按库来源写 `mode`（默认 custom_voice）+ 两个 preview 端点直接用未解析的 `VoiceProfile` → 抽屉里选的设计/克隆音色试听时按「预设工作流 + speaker=global_design_vl_xxx」提交，ComfyUI `value_not_in_list`（实测 job 3 秒即失败）。改为创建时按库来源落 mode（preset→custom_voice / design→voice_design / clone→voice_clone）与 voice_id，且 preview / preview-cache 一律先 `resolve_voice_profile`。修复后设计音色配置试听 9s 成功，`preview/cache` 返回 `/api/assets/ast_5c1a0a595ee6/file`（200）。
   - 单测新增 `test_preset_library_voice_uses_speaker_alias_for_generation`、`preview/cache` 的 `audio_url` 前缀断言；相关 9 个测试文件 **72 passed**。

   - 角色音色抽屉实测（改 create_voice 后回归）：`/project/{id}/assets` → 角色卡片「音色」→ 选「设计音色-清亮女声」→「保存配音」→ toast「音色已设置」，DB 行 `mode=voice_design`、`voice_id=global_design_vl_805715cfbe8f`；抽屉 hero 出现「试听」→ `cached:true`（`ast_fa8b49c0ea44`，1.6s）；重开抽屉显示音色名/来源标签/元信息，按钮变「更新配音（覆盖原配置）」；换「哈佛句样本」再存 → `mode=voice_clone`、`voice_id=global_clone_vl_f1f81ea682fb`；console 0 报错。测试项目/角色已删。

11. 系列公共资产库「角色音色」弹窗实测（`/series/{id}/library` + `POST .../voice/preview`）：设计来源「试听当前音色」12.6s 生成并写入 `voice_audition_path`/`audition_text`，`GET .../voice/audition` 200；「保存」后 `voice_id` 变为 `design_{item_id}` 并同步。测试中暴露一个 500：`GET /api/series/{id}/library/{item}/file` 在 `file_path` 为空时 `stored_path("")` 落到 media 目录、`exists()` 为真 → FileResponse 抛 `RuntimeError: File at path . is not a file` 500。改 `is_file()`（`series_v3.py` 与同类 `assets.py` 文件端点）→ 现在返回 404。测试用系列/素材行已清理。

### 观察到的事实
- 全局试听任务在 Cloud Studio GPU 上：设计音色约 30s（冷启动）≈16s（热）；克隆音色（Qwen3-TTS-1.7B-Base）冷加载约 10 分钟/次，模型已在显存里后约 16s/次（每次任务仍重新 `Qwen3Loader` 加载）。
- 浏览器实测（Playwright + Chrome，1440×1100）：11 个音色（9 预设 + 1 设计 + 1 克隆）标准试听全部 `cached:true` 立即出声；自定义试听合成 4.08s 且不覆盖标准缓存；`console` 0 报错。
- 同类残留问题（未改，不在本次页面范围）：`api/v1/audio.py` 两处、`api/v1/voice_matching.py` 一处 `audio_url` 同样缺 `/api` 前缀；`tts_params.resolve_voice_profile` 对 preset 库音色仍把 `voice_id` 写成 `voice_code`。
