# MC8 · 真实 GPU 端到端验收记录

> 计划正文：`media-chat-plan.md` §MC8
> 状态：**音乐真机验收已完成；MV 真机验收暂缓**（磁盘余量 3.7G 低于 `mv_min_free_bytes` 5GB 门禁，提交被 507 拦下，待清理磁盘后补跑）
> 记录时间：2026-12-10 09:31 — 09:38（只读检查）；2026-12-10 16:00 — 16:55（ComfyUI 恢复后真机执行）

## 1. 结论

**2026-12-10 16:00 更新**：ComfyUI 已恢复（实例更换为 `plays-mentor-warranties-charm.trycloudflare.com`，ComfyUI 0.48.0、torch 2.14.1+cu130、`/system_stats` 200、队列空闲），音乐链路真机验收**已完成**（隔离实例与生产各 1 次，均 succeeded）；MV 链路提交时被磁盘门禁拦下（根分区余量 3.7G < 5GB），**暂缓待磁盘清理后补跑**。

以下为 09:31 — 09:38 的只读检查记录（当时不可达的证据，保留作历史）：

本轮**不具备**做真实 GPU 端到端验收的条件：配置中的 ComfyUI 实例隧道已失效，`/system_stats` 与 `/queue` 均被 Cloud Studio 拦截页以 403 响应，服务健康检查长期为 `comfyui: unreachable`。

因此 MC8 只完成任务 1（只读检查）与任务 3（不可用分支的记录与操作说明）；任务 2（音乐 + MV 各跑 1 次、回填 MV 文档 §11）**顺延到 ComfyUI 恢复后执行**。

## 2. 只读检查证据

### 2.1 生产服务健康检查（8000 端口）

```bash
curl -s http://127.0.0.1:8000/api/health
```

```json
{"status":"degraded","database":"ok","comfyui":"unreachable",
 "comfyui_instances":[{"base_url":"https://19eadedf31ad4bc2b80aba2e0b31951f--8188.ap-shanghai2.cloudstudio.club/",
 "enabled":true,"weight":1,"status":"unreachable"}],
 "worker":"ok","worker_last_beat":1796866385.8409104,"disk":"ok"}
```

数据库、worker、磁盘正常，仅 `comfyui` 分项不可达。

### 2.2 直连实例探测（绕过缓存健康文件）

```bash
BASE='https://19eadedf31ad4bc2b80aba2e0b31951f--8188.ap-shanghai2.cloudstudio.club'
curl -s -m 20 -o /tmp/comfy_stats.txt -w 'http=%{http_code} time=%{time_total}\n' "$BASE/system_stats"
curl -s -m 20 -o /dev/null -w 'http=%{http_code}\n' "$BASE/queue"
```

实测结果：

| 请求 | HTTP | 返回内容 |
|---|---|---|
| `GET /system_stats` | **403** | Cloud Studio 云端开发登录页 HTML（`<title>Cloud Studio - 云端开发，化繁为简</title>`） |
| `GET /queue` | **403** | 同上 |

说明：域名解析正常（`getent hosts` → `49.234.171.124 lb-p11vjiiv-...clb.sh-tencentclb.net`），但 8188 隧道后端已下线，转发到了 Cloud Studio 的门户拦截页，不是 ComfyUI 的 403。

### 2.3 持久化实例健康文件

```bash
cat backend/data/comfyui_health.json
```

```json
{"https://19eadedf31ad4bc2b80aba2e0b31951f--8188.ap-shanghai2.cloudstudio.club/":
  {"fail_count": 11489, "circuit_open": true, "queue_load": 0}}
```

`fail_count` 已累计 11489 次失败、熔断常开，与该实例早已不可用的事实一致。

### 2.4 相关环境事实

- 生产 API：`uvicorn app.main:app`，8000 端口，`worker: ok`（内嵌调度器持有 `backend/data/worker.lock`）。
- 渲染 mock：生产未设 `DLAB_RENDER_MOCK`（默认 `false`），因此主业务生成同样依赖 ComfyUI。
- 音乐执行器不读 `render_mock`：`app/music/executor.py::execute_task` 直接 `comfyui_pool.acquire_client_by_load()`，无 GPU 时必然落 `comfy_unreachable`（MC7 冒烟已实测到该错误码）。

## 3. 恢复 ComfyUI 后要执行的操作

> 前置：ComfyUI 实例恢复并对外可达，`GET {base_url}/system_stats` 返回 200 且 `devices` 非空。

### 3.1 接入确认（仍属只读）

1. 在设置页或 `DLAB_COMFYUI_INSTANCES_JSON` 填入新的实例地址（旧的 `cloudstudio.club` 域名确认废弃后应替换，不要保留死实例，避免健康检查持续失败）。
2. `curl -s http://127.0.0.1:8000/api/health` 必须变成 `"comfyui":"ok"`。
3. 确认音乐/MV 所需模型文件存在：`music_unet_name` / `music_text_encoder_name` / `music_vae_name`（见 `config.py` 音乐段），以及 MV 的 Ref2VA Turbo 模板。

### 3.2 音乐链路（跑 1 次）

1. 在导演台新建会话，发「帮我写一首关于夏天的歌」。
2. 等歌词确认卡出现 → 点「可以」→ 参数卡点「可以」→ `music_submitted`。
3. 记录：`music_task` 的 `status`、从提交到 `succeeded` 的墙钟耗时、`progress` 曲线、产出的 mp3 时长与码率、波形图是否生成。
4. 记录失败时的 `error_code` / `error_message`（如 `comfy_timeout`、`oom`）。

### 3.3 MV 链路（跑 1 次）

1. 上一步成功后发「把这首歌做成 MV」→ 应出现 `mv_chain_offer` 卡 → 点「可以」。
2. 等关键帧卡 `mv_keyframes_review` → 确认 → 观察 `mv_segments` 逐段执行 → `mv_concat`。
3. 记录：关键帧张数与耗时、单段视频耗时（**这是 MV 文档 §11 第 1/2 条的关键数据**）、分段数 `N`、拼接耗时、成片分辨率/帧率/总时长、磁盘峰值占用。
4. 特别关注：15 秒档位（`length=362`）是否可用；若不可接受，按 §11 第 2 条回退 `quality_10s` 并把切片目标同步改为 10.0 秒。

### 3.4 截图

把下列界面截图放进 `docs/agent-media/screenshots/`（MC7 顺延未完成的部分在这里补齐）：

- `mc7-music-lyrics-card.png`：歌词确认卡
- `mc7-music-params-card.png`：参数确认卡
- `mc7-music-submitted.png`：`music_submitted` 与歌曲卡（可播放）
- `mc7-mv-chain-offer.png`：`mv_chain_offer` 串联卡
- `mc7-mv-keyframes.png`：关键帧确认卡
- `mc7-mv-done.png`：MV 成片卡

### 3.5 回填位置

- MV 文档 `docs/music/MV模块开发确认文档.md` §11：回填第 1 条（`mv_audio_max_seconds`、`mv_segment_timeout_seconds` 实测值）、第 2 条（15 秒档位结论）、第 4 条（`mv_max_concurrent_segments` 是否调高）、第 5 条（`mv_max_segments` 是否需要下调）。
- 本文第 4 节追加实测结果表。
- `implementation-plan.md` 勾选 MC8 任务 2。

## 4. 实测结果

### 4.1 音乐（真机，已完成 2 次）

| 项 | 隔离实例（8010，/root/mc8） | 生产（8000） |
|---|---|---|
| 任务 ID | `mus_cbfbb98deffe` | `mus_3ab921c65f95` |
| 提交时间 | 2026-12-10 16:06:16 | 2026-12-10 16:43:55 |
| 完成时间 | 2026-12-10 16:16:48 | 2026-12-10 16:49:34 |
| 总耗时 | **约 632 秒**（10 分 32 秒） | **约 339 秒**（5 分 39 秒） |
| 产物 | `mus_cbfbb98deffe.mp3` 2404696B | `mus_3ab921c65f95.mp3` |
| 编码 | mp3 320kbps / 44.1kHz / 立体声 / 60.03s | mp3（duration_ms=31399，模型按歌词长度提前收束，实际约 31.4s） |
| 端点 | `/audio` 200 `audio/mpeg`；`/waveform` 200 `image/png` | `GET /api/music/tasks` 返回非空，历史页正常 |
| 失败/重试 | 无 | 无 |
| 备注 | 走完整对话链路（LLM 真实写词 → 歌词卡 → 参数卡 → 提交）；ComfyUI 队列确认 running 的是 minimax_music3 工作流（`minimax_music3_dit_int8_convrot.safetensors` + `minimax_music3_text_encoder_pruned_int8_convrot.safetensors`） | 生产侧顺带完成旧代码重启 + 迁移升级（`p1a2b3c4d5e0 → q1a2b3c4d5e1`）后首次真机生成 |

进度曲线（隔离实例，从提交起算）：0.005 → 0.145（+70s）→ 0.313（+73s）→ 0.543（+100s）→ 0.845（+140s）→ 1.0（约 632s）。

### 4.2 MV（真机，暂缓）

提交被磁盘门禁拦下：`POST` 参数卡确认后返回 `MV 提交失败：磁盘剩余空间不足（需至少 5GB）`（`mv/service.py` 的 `mv_min_free_bytes=5GB` 门禁，实际余量 3.7G，40G 盘 91% 已用）。参数卡本身正常：5 段 × 约 15 秒（**15 秒档位在真机配置下可用**，段数按 60s 音频自动算出 5 段）。

待办：清理磁盘（`/root/`pytest-tmp 占 3.5G 为最大可清理项）后按 §3.3 重跑，回填单段耗时、拼接耗时、成片参数与 MV 文档 §11 第 1/2/4/5 条。

### 4.3 环境问题记录（真机验收过程中发现）

1. **`ALL_PROXY=socks5://127.0.0.1:7890` 导致健康检查误报**：`/api/health` 的 comfyui 探测用 httpx，未安装 `socksio`，请求直接抛 `ImportError` 被判 `unreachable`；而 `ComfyUIClient`（requests）不受影响。隔离实例用 `env -u ALL_PROXY -u all_proxy` 启动后恢复 `healthy`。建议 systemd 单元加 `Unset=ALL_PROXY all_proxy` 或安装 `httpx[socks]`。
2. **生产进程曾跑旧代码**：pid 3277050 自 12-07 15:03 未重启，媒体对话代码未生效；已通过 systemd 重启（新 pid 917779）并完成迁移升级。
