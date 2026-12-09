# Director-Lab × AutoDL Art 应用广场部署

把 Director-Lab 做成和 `zealman-ComfyUI` 一样「开机即用」的应用镜像：用户在应用广场点
「部署应用」，选卡开机，打开平台给的 6006 地址就是完整工作台（ComfyUI 已随开自启）。

> 这套东西的存在原因：AutoDL **不支持导入自定义镜像**（官方文档 `/docs/image/` 原话），
> 应用镜像只有一个来源——在一台实例里把环境装好，关机，然后「保存镜像」。
> 所以下面所有步骤都是「在一台一次性实例里做，做完存成镜像」。

## 0. 和 zealman-ComfyUI 的对应关系

| zealman-ComfyUI | Director-Lab（本目录） |
| --- | --- |
| 应用 ID `BmAgGF99mx:v9.53`（私有镜像 + 版本 tag） | 你保存的镜像 + 发布时填的版本号 |
| 开机启动命令 `bash /root/zealman-app/scripts/improved-autostart.sh` | `bash /root/director-lab/deploy/autodl/autostart.sh` |
| 6006 → Web UI | 6006 → Director-Lab 工作台 |
| 内置 ComfyUI + 插件 + 8T 模型 | 内置 ComfyUI + 工作流；模型走公共模型库软链 / 首次下载 |
| 应用详情页写清用法、社群、网盘 | `market_listing.md`（可直接粘贴的详情页正文） |

差别：zealman 把模型塞进了镜像/公共仓；Director-Lab 的模型不塞系统盘（60–70GB 塞不进
30GB 系统盘），而是**首次开机软链公共模型库、缺的才下载到数据盘**。数据盘按实例独立，
重启保留，不进镜像——这也是应用广场上「镜像 19GB 秒拉、开机自动就位」的通行做法。

## 1. 目录内容

| 文件 | 作用 |
| --- | --- |
| `prepare_instance.sh` | **在实例里跑一次**：系统依赖、后端 venv、前端 dist、ComfyUI+torch+TTS 节点、数据目录、`/root/下载模型.sh` |
| `autostart.sh` | 发布应用时填的「开机启动命令」入口；幂等，可重复执行 |
| `dlab_daemon.sh` | 工作台守护循环（崩溃 10s 重启），被 autostart 用 setsid 拉起 |
| `comfyui_daemon.sh` | ComfyUI 守护循环（只监听 8188 内网），复用 `docs/model/` 里的 launch() |
| `dlab_server.py` | 服务端启动器：0.0.0.0:6006、数据落数据盘、首启写 runtime_settings |
| `Dockerfile` | 可选：非 AutoDL 环境（自建服务器/其他云）用的通用镜像，只含工作台 |
| `market_listing.md` | 应用广场上架文案（名称/简介/标签/详情页/封面建议） |

## 2. 制作镜像（约 30–50 分钟，一次性）

### 2.1 开一台「制作机」

- 按目标用户最低配开（比如 4090-24G 或 3090-48G），**系统盘扩到 50GB**，挂数据盘。
- 镜像选干净的 `Ubuntu 22.04 + Python(conda)` 基础镜像即可，不要选带 ComfyUI 的（版本不可控）。

### 2.2 把代码放进实例

仓库在 Gitee / GitHub 都是公开可读的，实例里直接拉（prepare 检测到代码不在也会自动拉）：

```bash
git clone --depth 1 https://gitee.com/gh_ehome/director-lab.git /root/director-lab
# GitHub 慢的话用镜像：git clone --depth 1 https://ghfast.top/https://github.com/guo2157/director-lab.git /root/director-lab
```

要发布**尚未推送的本地改动**时才用 rsync：

```bash
rsync -avz --exclude node_modules --exclude .git --exclude 'backend/data/*.db*' \
  ./director-lab/ root@<实例SSH>:/root/director-lab/
```

### 2.3 一键准备

```bash
cd /root/director-lab
bash deploy/autodl/prepare_instance.sh
```

它会打印每一步的耗时和自检结果。结束时应该看到：

```
后端 python  : 3.11.x
fastapi      : 0.1xx
前端 dist  : OK
ComfyUI     : /root/ComfyUI
  torch       : 2.x.x | cuda True
ffmpeg      : ffmpeg version 6.x
```

> 只改工作台代码时用 `--skip-comfyui`；只补 ComfyUI/节点时用 `--only-comfyui`。

### 2.4 冒烟（**必做**，不做就别存镜像）

```bash
bash /root/director-lab/deploy/autodl/autostart.sh
curl -s localhost:6006/api/health
# 浏览器打开平台「自定义服务 6006」地址，能看到作品列表页即通过
```

看两个日志确认没有静默降级：

```bash
tail -50 /root/autodl-tmp/logs/dlab.log     # 应有 migrated=True、worker 起来
tail -30 /root/autodl-tmp/logs/comfyui.log  # 应有 "To see the GUI go to: http://0.0.0.0:8188"
```

### 2.5 存镜像

```bash
# 先把冒烟进程停干净，否则镜像里会残留 pid/锁文件
pkill -f dlab_server.py; pkill -f dlab_daemon.sh
pkill -f comfyui_daemon.sh; pkill -f "ComfyUI/main.py"
rm -f /root/autodl-tmp/director-lab-data/data/*.db-wal /root/autodl-tmp/director-lab-data/data/*.db-shm
```

然后控制台 → 关机 → 更多操作 → **保存镜像**。

> 保存镜像只保存**系统盘**。`/root/autodl-tmp` 里的东西（模型、作品）不会进镜像——
> 这正是我们要的：模型不该让每个用户重下 60GB 镜像。

## 3. 发布应用

1. 登录 autodl.art → 页头「+」→ 发布应用。
2. 应用版本选刚保存的镜像；**开机启动命令**填：
   `bash /root/director-lab/deploy/autodl/autostart.sh`
3. 默认端口 6006；标签/简介/详情页照 `market_listing.md` 粘贴。
4. 提交审核。审核通过后自动参与激励活动（应用默认 0.1 元/小时）。

## 4. 用户侧首次使用流程（写进详情页）

1. 部署应用 → 选卡 → 开机（ComfyUI 与工作台自启，1–3 分钟）。
2. 打开 6006 → 设置页填自己的 LLM 地址与 Key。
3. 终端执行一次 `bash /root/下载模型.sh`（约 60–70GB，优先公共模型库软链）。
4. 建项目 → 写剧本 → 解析 → 出图 → 出片。

## 5. 坑与对策（都是 AutoDL 特有的）

| 现象 | 原因 | 对策 |
| --- | --- | --- |
| 页面 502 / 打不开 | 工作台还没起来，或起在了别的端口 | 只认 6006；`curl localhost:6006/api/health`，看 `logs/dlab.log` |
| 开机后 ComfyUI 不见了 | 前端进程被 OOM 杀 | `comfyui_daemon.sh` 每 20s 复查并重启；H3 生成建议 ≥40G 显存 |
| 出图报 `missing_node_type` | Qwen3-TTS 自定义节点没装 | `bash deploy/autodl/prepare_instance.sh --only-comfyui` |
| 出图报模型不存在 | 数据盘是新的，模型没同步 | `bash /root/下载模型.sh`（幂等，已下的会跳过） |
| 保存镜像后开机端口被占 | 镜像里残留上次的进程 | 2.5 的 pkill 步骤别省 |
| 系统盘爆了 | 模型/作品写进了 `/root` | 模型固定在 `/root/autodl-tmp`；`df -h` 复核 |
| 换镜像后作品丢了 | 数据在系统盘 | `DLAB_HOME` 必须在 `/root/autodl-tmp/...`（`dlab.env` 已固定） |
| 多人公网使用 | 工作台默认无鉴权（单用户定位） | 前面加一层反代鉴权，别裸奔对外 |

## 6. 版本发布节奏（建议）

- 每次 `main` 上有可用改动 → 开一台临时实例 → rsync 代码 → `prepare_instance.sh --skip-comfyui`
  → 冒烟 → 存镜像 → 发布新版本（版本号跟 git tag 一致）。
- 数据库迁移在启动时自动跑（`_startup_selfcheck` → alembic upgrade head），用户换镜像后作品不丢；
  但**不可回滚**，破坏性迁移要在版本说明里写清楚。
