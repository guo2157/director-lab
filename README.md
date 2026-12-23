<div align="center">

<h1>Director-Lab</h1>

<p><strong>从一句剧本到一部短剧：AI Agent 驱动的自托管漫剧生产工作台</strong></p>

<p>剧本 · 角色 · 场景 · 道具 · 分镜 · 视频 · 配音 · 成片，在同一个工作台里完成</p>

<p>
<img src="https://img.shields.io/badge/GitHub-Private%20Repository-6e7681?style=flat-square&amp;logo=github&amp;logoColor=white" alt="Private Repository">
<img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&amp;logo=python&amp;logoColor=white" alt="Python">
<img src="https://img.shields.io/badge/Node.js-20%2B-339933?style=flat-square&amp;logo=node.js&amp;logoColor=white" alt="Node.js">
<img src="https://img.shields.io/badge/FastAPI-Web%20API-009688?style=flat-square&amp;logo=fastapi&amp;logoColor=white" alt="FastAPI">
<img src="https://img.shields.io/badge/Vue-3-42B883?style=flat-square&amp;logo=vue.js&amp;logoColor=white" alt="Vue">
<img src="https://img.shields.io/badge/ComfyUI-Self--Hosted-orange?style=flat-square" alt="ComfyUI">
</p>

<a href="https://gitee.com/gh_ehome/director-lab/blob/main/assets/readme/gallery/video/demo-final.mp4">
  <img src="assets/readme/gallery/video/demo-final-preview.gif" width="270" alt="Director-Lab 最终成片预览">
</a>

<sub>示例项目《游乐场》成片 · 点击封面在 Gitee 查看 2:12 完整成片 · 26 个镜头自动串联</sub>

<p>
<a href="https://github.com/guo2157/director-lab/releases/latest"><img src="https://img.shields.io/badge/Windows-下载%20DirectorLab.exe-38bdf8?style=flat-square&amp;logo=windows&amp;logoColor=white" alt="Windows 免安装版"></a>
</p>

<sub>单文件 exe，免安装、免配置 Python / Node / ffmpeg，双击即可在浏览器中使用 · 版本按 v主.次.补丁 归档</sub>

</div>

---

## 这是什么

Director-Lab 是一个**自托管、可落地的 AI 漫剧 / 短剧生产系统**。

它不是一个“输入一句话，等一个视频”的黑盒生成器，而是把短剧生产中真正繁琐、重复、需要保持一致性的环节拆开，做成一条可审核、可回滚、可续跑的生产流水线：

- 剧本不只被“发送给模型”，而是被解析成**剧集、场景、角色、道具、对白和分镜**；
- 角色、场景、道具会先生成**可复用的参考资产**，再被分镜和视频反复引用，保证跨镜头一致性；
- 分镜图、视频、配音都是**独立可重生成**的版本化产物，不满意可以只重做某一个镜头；
- 视频按镜头串行生成，上一镜的尾帧会自动成为下一镜的首帧参考；
- 最终由 FFmpeg 完成字幕、音轨、时长对齐和成片导出。

所有渲染都来自你自己部署的 **ComfyUI**，不需要云端视频 API，也没有按秒计费。

> 当前仓库中的示例项目《游乐场》已完成从剧本解析到成片导出的完整链路：**11/11 公共资产、26/26 分镜图、26 个视频镜头、2:17 成片**。本 README 中的界面与作品均来自该示例项目。

<div align="center">
<img src="assets/readme/screenshots/01-project-list.webp" alt="作品列表" width="100%">
<sub>作品列表：多作品管理、草稿 / 进行中 / 已归档筛选、最近更新排序</sub>
</div>

## 它解决了什么问题

传统 AI 视频创作往往要在多个工具之间来回切换：

| 传统做法 | 在 Director-Lab 中 |
| --- | --- |
| 手工整理剧本、拆场景、记人物设定 | 剧本解析自动产出分集 / 场景 / 角色 / 道具 / 对白 |
| 每个镜头重新描述角色长相 | 角色定妆图作为公共资产，多参考图绑定到每个镜头 |
| 手工挑参考图、写图片提示词 | 分镜规划自动生成镜头提示词与参考图职责 |
| 逐条复制提示词到视频工具 | 分镜看板一键提交，按镜头序号串行生成 |
| 上一镜和下一镜人物、场景接不上 | 尾帧自动提取并绑定为下一镜首帧 |
| 配音、BGM、字幕、拼接各做一遍 | 音频规划 + TTS + FFmpeg 合成统一处理 |
| 生成失败从头再来 | 任务队列、重试熔断、版本化重生成、断点续跑 |

Director-Lab 的目标不是替代导演，而是把导演从**重复劳动和一致性维护**中解放出来，让创作者把时间花在判断和审美上。

## 核心能力

<table>
<tr>
<td width="50%">

<h3>01 剧本工作台</h3>
<p>Markdown 剧本编辑、创作配置、剧本评估与分步流程。支持小说改编、原创剧本和系列续写入口。</p>
<p><code>已实现</code></p>

</td>
<td width="50%">

<img src="assets/readme/screenshots/02-script.webp" alt="剧本工作台">

</td>
</tr>
<tr>
<td width="50%">

<img src="assets/readme/screenshots/03-parse.webp" alt="剧本解析">

</td>
<td width="50%">

<h3>02 剧本解析与音频规划</h3>
<p>一次解析自动拆分集数、场景、角色、道具、分镜和对白；示例项目解析出 1 集、5 场景、2 角色、4 道具、26 个分镜。</p>
<p>同时生成对白 / 旁白 / BGM / SFX / 环境声的音频规划。</p>
<p><code>已实现</code></p>

</td>
</tr>
<tr>
<td width="50%">

<h3>03 角色 / 场景 / 道具资产库</h3>
<p>角色定妆图、场景基准图、道具锚定图统一管理，支持审核、重新生成、批量生成和跨镜头复用。</p>
<p>示例项目：2 个角色、5 个场景、4 个道具全部完成并通过审核。</p>
<p><code>已实现</code></p>

</td>
<td width="50%">

<img src="assets/readme/screenshots/04-assets.webp" alt="资产库">

</td>
</tr>
<tr>
<td width="50%">

<img src="assets/readme/screenshots/05-storyboard-images.webp" alt="分镜图批量生成">

</td>
<td width="50%">

<h3>04 分镜图批量生成</h3>
<p>基于已审核公共资产批量生成分镜参考图，支持多参考图绑定、角色 / 场景 / 道具一致性校验和单镜头重生成。</p>
<p><code>已实现</code></p>

</td>
</tr>
<tr>
<td width="50%">

<h3>05 分镜看板与链式视频</h3>
<p>镜头详情包含景别、时长、人物动作、站位、道具、对白、参考图职责和视频提示词。</p>
<p>视频按镜头序号串行生成，上一镜尾帧自动绑定为下一镜首帧；失败会级联取消，避免缺参数生成。</p>
<p><code>已实现</code></p>

</td>
<td width="50%">

<img src="assets/readme/screenshots/06-storyboard.webp" alt="分镜看板">

</td>
</tr>
<tr>
<td width="50%">

<img src="assets/readme/screenshots/10-director.webp" alt="AI 导演台">

</td>
<td width="50%">

<h3>06 AI 导演台</h3>
<p>内置单 Agent 助手：意图识别、项目上下文、51 个注册工具调用、会话记忆和人工审批门控。</p>
<p>高风险操作先生成任务卡，经确认后才真正执行；执行过程通过事件流回传。</p>
<p>多步生产可以交给 Agent Runtime：说清目标阶段（例如「把这个项目的分镜视频做完」），它会按项目真实进度只补缺失的部分，审批或审核通过后自动继续，后台跑完会回来汇报进度，也可以随时暂停或取消，服务重启后可恢复未完成的目标。</p>
<p>计划由代码按项目状态生成，模型只负责理解目标；已有产物不会重做，在途任务只跟踪不重复提交，目标级预算超限会停下来问你。</p>
<p><code>部分实现</code>（运行时已覆盖剧本解析 → 资产 → 分镜图 → 分镜视频 → 合成 → 导出；审核门禁、拒绝后重新生成与前端目标卡片仍在开发，功能由 <code>DLAB_AGENT_RUNTIME_CHAT_ENABLED</code> 控制，默认关闭；详见 docs/agent-runtime/README.md）</p>

</td>
</tr>
<tr>
<td width="50%">

<h3>07 配音与音频处理</h3>
<p>角色音色绑定、Qwen3-TTS 台词生成、Stable Audio BGM。视频与配音解耦：H3 原生音频可按策略保留或丢弃，TTS 独立生成后进入最终混音。</p>
<p><code>已实现</code>（BGM 自动 Ducking 尚未实现）</p>

</td>
<td width="50%">

<img src="assets/readme/screenshots/11-assets-characters.webp" alt="角色资产与音色">

</td>
</tr>
<tr>
<td width="50%">

<img src="assets/readme/screenshots/07-compose.webp" alt="合成与导出">

</td>
<td width="50%">

<h3>08 合成与导出</h3>
<p>FFmpeg 完成镜头拼接、音轨混合、字幕烧录、时长对齐和成片导出。</p>
<p>示例项目导出 2:17、57.7 MB 的竖屏成片，可直接在页面预览与下载。</p>
<p><code>已实现</code></p>

</td>
</tr>
</table>

## 系列与任务中心

<table>
<tr>
<td width="50%">

<img src="assets/readme/screenshots/09-series.webp" alt="系列管理">

<sub>系列管理：设定、剧集、剧情事实、连续性状态与共享资产。当前为部分实现，单集生产仍走项目工作台。</sub>

</td>
<td width="50%">

<img src="assets/readme/screenshots/08-jobs.webp" alt="任务中心">

<sub>任务中心：图像 / 视频 / 语音 / BGM / 解析 / 合成 / 导出统一排队，实时状态推送、重试与失败对账。</sub>

</td>
</tr>
</table>

## 完整生产流程

```mermaid
flowchart TD
    A[剧本创建 / 导入] --> B[剧本评估]
    B --> C[剧本解析]
    C --> C1[分集 / 场景 / 角色 / 道具 / 对白]
    C1 --> D[音频规划]
    C1 --> E[资产计划]
    E --> F[角色定妆图 / 场景基准图 / 道具锚定图]
    F --> G{人工审核}
    G -->|重新生成| F
    G -->|通过| H[公共资产库]
    H --> I[分镜规划]
    I --> J[分镜参考图生成]
    J --> K[视频串行链式生成]
    K --> L[首帧 / 尾帧衔接]
    L --> K
    C1 --> M[Qwen3-TTS 配音]
    D --> M
    D --> N[Stable Audio BGM]
    K --> O[FFmpeg 合成]
    M --> O
    N --> O
    O --> P[字幕 / 音轨 / 时长对齐]
    P --> Q[成片导出]
```

关键设计：

- **资产先行**：先生成并审核角色、场景、道具，再进入分镜和视频，避免每个镜头从零描述。
- **版本化**：资产、分镜图、视频、音频都以版本号递增，重生成不覆盖历史。
- **链式视频**：按镜头序号串行执行，前镜尾帧自动成为后镜首帧，保证动作和场景连续。
- **音画解耦**：TTS 与 H3 视频生成分开，最终在合成阶段混合，便于单独替换配音。
- **人工门控**：资产审核、镜头审核、Agent 高风险操作都需要人工确认。

## Demo Gallery

以下图片与视频均为示例项目《游乐场》的真实生成结果，素材来自 `backend/data/media/`，为控制仓库体积做了压缩或转码。

### 角色定妆图

<table>
<tr>
<td align="center" width="50%"><img src="assets/readme/gallery/characters/luyu.webp" alt="陆屿 角色定妆图"><br><sub>陆屿 · 男主角 · 角色定妆图</sub></td>
<td align="center" width="50%"><img src="assets/readme/gallery/characters/suwan.webp" alt="苏晚 角色定妆图"><br><sub>苏晚 · 女主角 · 角色定妆图</sub></td>
</tr>
</table>

### 场景基准图

<table>
<tr>
<td align="center" width="50%"><img src="assets/readme/gallery/scenes/fairground-gate.webp" alt="游乐园入口"><br><sub>游乐园入口 · 场景基准图</sub></td>
<td align="center" width="50%"><img src="assets/readme/gallery/scenes/ferris-cabin.webp" alt="摩天轮轿厢"><br><sub>摩天轮轿厢 · 场景基准图</sub></td>
</tr>
</table>

### 道具锚定图

<table>
<tr>
<td align="center" width="50%"><img src="assets/readme/gallery/props/canvas-bag.webp" alt="帆布包"><br><sub>帆布包 · 贯穿多镜头的角色道具</sub></td>
<td align="center" width="50%"><img src="assets/readme/gallery/props/rabbit-toy.webp" alt="兔子玩偶"><br><sub>兔子玩偶 · 剧情关键道具</sub></td>
</tr>
</table>

### 分镜参考图

<table>
<tr>
<td align="center" width="25%"><img src="assets/readme/gallery/storyboards/shot-7.webp" alt="第 7 镜"><br><sub>第 7 镜</sub></td>
<td align="center" width="25%"><img src="assets/readme/gallery/storyboards/shot-8.webp" alt="第 8 镜"><br><sub>第 8 镜</sub></td>
<td align="center" width="25%"><img src="assets/readme/gallery/storyboards/shot-12.webp" alt="第 12 镜"><br><sub>第 12 镜</sub></td>
<td align="center" width="25%"><img src="assets/readme/gallery/storyboards/shot-16.webp" alt="第 16 镜"><br><sub>第 16 镜</sub></td>
</tr>
</table>

同一角色在不同镜头中保持发型、服装、道具和面部特征一致，场景与道具由公共资产绑定，而不是每个镜头重新抽卡。

### 从分镜到成片

<table>
<tr>
<td align="center" width="33%"><img src="assets/readme/gallery/storyboards/shot-12.webp" alt="分镜参考图"><br><sub>① 分镜参考图</sub></td>
<td align="center" width="33%"><img src="assets/readme/gallery/video/demo-final-poster.jpg" alt="视频帧"><br><sub>② H3 生成的视频帧</sub></td>
<td align="center" width="33%"><a href="https://gitee.com/gh_ehome/director-lab/blob/main/assets/readme/gallery/video/demo-final.mp4"><img src="assets/readme/gallery/video/demo-final-preview.gif" alt="最终成片动图"><br><sub>③ 最终成片（点击播放）</sub></a></td>
</tr>
</table>

最终成片包含角色对白、配音、BGM 和烧录字幕。

### 完整成片 · 在线播放

README 不支持内嵌 `<video>` 播放器。点击下方封面或按钮会在新标签页打开 Gitee 上的成片文件页，可下载，也可点「原始数据」用浏览器播放：

<div align="center">
<a href="https://gitee.com/gh_ehome/director-lab/blob/main/assets/readme/gallery/video/demo-final.mp4">
  <img src="assets/readme/gallery/video/demo-final-preview.gif" width="300" alt="《游乐场》完整成片动态预览">
</a>

<br>

<a href="https://gitee.com/gh_ehome/director-lab/blob/main/assets/readme/gallery/video/demo-final.mp4"><b>▶ 观看 2:12 完整成片</b></a>

<sub>540×960 · H.264 + AAC · 原始导出为 720×1280、57.7 MB · 也可以直接下载 <a href="https://gitee.com/gh_ehome/director-lab/raw/main/assets/readme/gallery/video/demo-final.mp4">demo-final.mp4</a></sub>
</div>

## 技术架构

```mermaid
flowchart TD
    U[浏览器] --> FE[Vue 3 + TypeScript 前端]
    FE -->|REST / SSE| API[FastAPI API 层]
    API --> SVC[业务服务层<br/>剧本 / 资产 / 分镜 / 音频 / 合成 / 系列]
    API --> AG[单 Agent 运行时<br/>意图路由 / 51 个工具 / 审批 / 记忆]
    SVC --> Q[(SQLite WAL)]
    AG --> Q
    SVC --> SCH[任务调度器<br/>重试 / 熔断 / 对账续跑]
    SCH --> POOL[ComfyUI 实例池<br/>健康检查 / least-connections / 故障转移]
    POOL --> IMG[Qwen-Image 2.1<br/>T2I / 多参考图编辑]
    POOL --> VID[MiniMax H3<br/>Ref2VA / FLF2V / T2V]
    POOL --> TTS[Qwen3-TTS<br/>CustomVoice / Voice Clone]
    POOL --> BGM[Stable Audio<br/>BGM 生成]
    AG --> LLM[OpenAI 兼容 LLM<br/>剧本评估 / 解析 / 分镜规划]
    SCH --> FF[FFmpeg 合成器<br/>拼接 / 混音 / 字幕]
    FF --> OUT[成片 MP4]
    IMG --> MEDIA[(本地媒体目录)]
    VID --> MEDIA
    TTS --> MEDIA
    BGM --> MEDIA
    FF --> MEDIA
```

### 技术栈

| 层 | 技术 |
| --- | --- |
| 前端 | Vue 3、TypeScript、Vite、Naive UI、Pinia、TanStack Query |
| 后端 | FastAPI、SQLAlchemy 2.0、Alembic、Pydantic v2、Uvicorn |
| 数据 | SQLite（WAL 模式）+ 本地媒体目录 |
| Agent | 单 Agent 工具调用、51 个注册工具、意图路由、审批门控、会话记忆、SSE 事件 |
| LLM | OpenAI 兼容接口，支持 DeepSeek / OpenAI / Qwen / Ollama / 自定义 |
| 图像 | Qwen-Image-2.1 Turbo（文生图）、Qwen-Image 多参考图编辑 |
| 视频 | MiniMax H3 Ref2VA（fast / std / quality）、FLF2V、T2V |
| 音频 | Qwen3-TTS CustomVoice / Voice Clone、Stable Audio BGM、FFmpeg |
| 渲染 | 自建 ComfyUI，多实例池 + 内网穿透扩展 |
| 规模 | 405 个 HTTP 操作、51 个 Agent 工具、2999 个后端测试用例（2026-12-22 由 `backend/scripts/dev/repo_stats.py` 统计） |

### 工程化设计

- **ComfyUI 实例池**：心跳探测 + 自动摘除恢复、least-connections 负载派发、任务级故障转移。
- **任务队列**：统一调度生成 / 合成 / 导出 / 解析执行器，支持重试、熔断与对账续跑。
- **一致性控制**：跨集连续性记录、首帧使用追踪、图像质量门控、验收检查。
- **可观测性**：任务进度事件、SSE 推送、任务中心按类型筛选、错误信息回传。
- **安全边界**：媒体上传、工作流解析、外部 URL、FFmpeg 执行均有大小、时长、路径与资源限制；凭据只走环境变量，不写入日志。

## 快速开始

### Windows 免安装版（推荐个人电脑使用）

在 [Releases](https://github.com/guo2157/director-lab/releases) 页面选择需要的版本（版本号采用 `v主.次.补丁` 格式，`latest` 始终指向最新稳定版），下载附件 `DirectorLab.exe`（约 195 MB）后双击运行，无需安装 Python、Node.js、ffmpeg 或数据库。

> 历史版本会保留在 Releases 列表中，可按版本号回退；数据存放在 `%APPDATA%\DirectorLab`，回退 exe 不影响已有项目。
>
> 在线更新：Windows 免安装版内置「设置 → 关于与更新」，可检查新版本（HTTPS + Ed25519 签名清单 + SHA-256 校验）、下载完整 `DirectorLab.exe`，由独立更新器 `DirectorLabUpdater.exe` 替换并在失败时恢复旧程序与 SQLite 备份。方案、更新源配置与发布/验收流程见 [docs/ONLINE_UPDATE.md](docs/ONLINE_UPDATE.md)。

| 项目 | 说明 |
| --- | --- |
| 启动方式 | 双击 exe，自动在 `127.0.0.1:8765` 启动服务并打开默认浏览器 |
| 端口占用 | 8765 被占用时自动顺延到下一个空闲端口 |
| 数据目录 | `%APPDATA%\DirectorLab`（数据库、上传素材、成片），升级或替换 exe 不丢数据 |
| 启动日志 | `%APPDATA%\DirectorLab\logs\desktop.log` |
| 系统要求 | Windows 10 / 11 x64 |

首次启动会直接打开「设置」页，需要完成两项配置后才能生成内容：

1. **ComfyUI**：填写可访问的 `http://<IP>:<端口>`（例如同一台机器上的 `http://127.0.0.1:8188`），点击「测试连通性」确认；
2. **语言模型**：填写 OpenAI 兼容服务的 Base URL、API Key 与模型名。

> exe 本身不依赖本机环境，但图片、视频、配音生成依赖可访问的 ComfyUI 与 LLM 服务；两者都不可用时仍可浏览、编辑剧本并做本地导出。

需要自行打包时（Windows，已装 Python 3.11+ 与 Node.js 20+）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1
```

产物为 `dist_desktop\DirectorLab.exe`；排查启动问题时可用 `$env:DLAB_DESKTOP_CONSOLE="1"` 生成带控制台的 `DirectorLabConsole.exe`。

### 使用 AutoDL 镜像（推荐）

镜像 `director-lab` 已内置本仓库、ComfyUI 渲染底座与 AutoDL 一键部署脚本，无需手动安装依赖：

| 路径 | 内容 |
| --- | --- |
| `/root/director-lab` | 本项目源码（前后端、`backend/.venv`、已构建的 `frontend/dist`） |
| `/root/ComfyUI` | ComfyUI 0.45.0（`models` 指向 `/root/sysmodels`） |
| `/root/setup/autodl_comfyui_qwen21_h3_setup.py` | H3 / Qwen-Image / Qwen3-TTS 模型一键下载与校验脚本 |
| `/root/setup/start_comfy.sh` | 启动 ComfyUI（`127.0.0.1:8188`） |
| `/root/setup/start_director.sh` | 启动后端 API、调度 worker 并写入运行时配置 |

启动全部服务：

```bash
bash /root/setup/start_comfy.sh
bash /root/setup/start_director.sh
```

| 服务 | 地址 | 说明 |
| --- | --- | --- |
| 前端工作台 | `http://127.0.0.1:6006` | nginx 托管 `frontend/dist`，也对应 AutoDL 控制台「自定义服务 6006」 |
| 后端 API | `http://127.0.0.1:8000` | nginx 将 `/api` 反代到该地址 |
| ComfyUI | `http://127.0.0.1:8188` | 仅本机可访问，由 Director-Lab 调用 |

首次使用如需下载模型，可执行 `/root/setup/step_download_h3.sh` 与 `/root/setup/step_download_qwen.sh`（或 `python /root/setup/autodl_comfyui_qwen21_h3_setup.py all --groups h3 qwen tts`）。

#### 必须配置 ComfyUI 地址

镜像启动后，Director-Lab 不会自动猜测渲染服务地址，**需要手动配置 ComfyUI 地址后才能生成图片、视频和配音**：

1. 打开工作台，进入「设置 → ComfyUI」；
2. 新增实例，地址填写 `http://127.0.0.1:8188`（ComfyUI 与 Director-Lab 在同一台机器时）；
3. 点击「测试连通性」，返回延迟即表示配置正确；保存后立即生效，无需重启。

> 如果 ComfyUI 部署在另一台机器，请填写该机器的 `http://<IP>:<端口>`，并确保 Director-Lab 后端能够访问该地址。

镜像内未预置任何 LLM 凭据，请同时在「设置 → 语言模型」填写自己的 OpenAI 兼容服务（Base URL、API Key、模型名），剧本评估、解析和分镜规划才能正常运行。

### 环境要求

- Python ≥ 3.11
- Node.js ≥ 20
- ffmpeg ≥ 6.0
- 可用的 NVIDIA GPU 与 ComfyUI 运行环境
- 磁盘：H3 / Qwen 两组模型约 66 GiB，TTS 模型另计，建议预留 80 GB 以上

> 平台界面和任务管理可以先启动，但没有可用的 ComfyUI 实例时无法执行真实的图片、视频和 TTS 生成。

### 1. 部署 ComfyUI 渲染底座

`docs/model/` 提供一键部署脚本，会自动完成环境检查、安装 ComfyUI、下载模型、校验文件并启动服务：

```bash
cd docs/model

# AutoDL / GPU 容器
python autodl_comfyui_qwen21_h3_setup.py all --groups h3 qwen tts --port 8188

# CloudStudio / 通用 Linux
python cloudstudio_comfyui_qwen21_h3_setup.py all --groups h3 qwen tts --port 8188

# 查看计划、状态、日志
python autodl_comfyui_qwen21_h3_setup.py plan
python autodl_comfyui_qwen21_h3_setup.py status
python autodl_comfyui_qwen21_h3_setup.py log --lines 80
```

核心模型（实际清单以脚本内 `MODELS` 定义为准）：

| 组 | 模型 | 用途 | 大小 |
| --- | --- | --- | --- |
| `h3` | `minimax_h3_ref2va_pruned_int8_convrot.safetensors` | H3 Ref2VA 视频生成 | ≈ 20.97 GB |
| `h3` | `qwen3vl_32b_minimax_h3_int8_convrot.safetensors` | H3 文本编码器 | ≈ 27.14 GB |
| `h3` | `minimax_h3_video_vae_int8_convrot.safetensors` / `minimax_h3_audio_vae_fp32.safetensors` | 视频 / 音频 VAE | ≈ 3.42 GB |
| `h3` | `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors` | H3 Ref2V 4 步 Turbo LoRA（fast/std 档） | ≈ 1.96 GB |
| `h3` | `minimax_h3_ref2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors` | H3 Ref2V 8 步 Turbo LoRA（quality 档，来自 `lightx2v/Minimax-h3-Turbo`） | ≈ 1.96 GB |
| `qwen` | `qwen_image_2.1_turbo_int8_convrot.safetensors` | Qwen-Image 2.1 图像生成 | ≈ 7.26 GB |
| `qwen` | `qwen3vl_8b_int8_convrot.safetensors` | Qwen-Image 文本编码器 | ≈ 9.35 GB |
| `tts` | `Qwen3-TTS-12Hz-1.7B-CustomVoice/` | 角色配音 | ≈ 3.5 GB+ |

显存吃紧时可追加 `h3vram`（NVFP4 文本编码器）；如需运行 `_retired` 下的旧工作流，可追加 `h3legacy`（FP16 视频 VAE）：

```bash
python autodl_comfyui_qwen21_h3_setup.py download --groups h3vram
python autodl_comfyui_qwen21_h3_setup.py download --groups h3legacy
```

音乐小工具（MiniMax Music 3）默认不下载，两个脚本都支持按需装：

```bash
python autodl_comfyui_qwen21_h3_setup.py download --groups music3          # INT8 三件套 ≈ 11.1 GiB
python cloudstudio_comfyui_qwen21_h3_setup.py download --groups music3
```

### 2. 启动后端

```bash
cd backend
python -m venv .venv

# Windows
.venv\Scripts\activate
# Linux / macOS
# source .venv/bin/activate

pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> 启动自检会自动执行数据库迁移，并把 `data/workflows/` 下的内置工作流幂等落库（含 3 个 TTS：自定义语音、声音克隆、提示词生成音色），全新空库无需手动执行 `scripts/seed_workflows.py`（该脚本保留用于手动重跑/排查）。

### 3. 配置模型服务

在 `backend/.env` 中配置 ComfyUI 与 LLM：

```bash
# ComfyUI
DLAB_COMFYUI_BASE_URL=http://127.0.0.1:8188

# 音乐 / MV 的「对话化」总开关（默认关闭，见下方「已知限制」）
DLAB_AGENT_MEDIA_CHAT_ENABLED=false

# LLM（OpenAI 兼容接口，示例为 DeepSeek）
DLAB_LLM_PROVIDER=deepseek
DLAB_LLM_BASE_URL=https://api.deepseek.com
DLAB_LLM_MODEL=deepseek-chat
DLAB_LLM_API_KEY=your-api-key
```

ComfyUI 实例和语言模型也可以在应用内配置（设置页），配置写入 `backend/data/runtime_settings.json`，保存后立即生效，无需重启服务。

**音乐 / MV 对话开关**：`DLAB_AGENT_MEDIA_CHAT_ENABLED` 控制「在导演台对话里写歌、把歌做成 MV」这条链路，与「音乐创作」「MV 视频」两个独立页面用的 `music_tool_enabled` / `mv_tool_enabled` 互不影响——后者管页面能不能用，前者只管对话里能不能用。开关关闭时，对话里提到音乐 / MV 会直接回一句「功能还没开启」，不会进入生成流程，也不会写任何任务；该开关也可经 `PUT /api/settings` 即时生效，无需重启。

**ComfyUI 多实例**

<img src="assets/readme/screenshots/12-settings-comfyui.webp" alt="ComfyUI 配置" width="100%">

- 实例列表支持新增、删除、行内修改权重和启用状态，改动自动保存；
- 每个实例可单独测试连通性，返回延迟或失败原因；
- 权重越大分配到的生成任务越多，实例不可用时自动切换到其他实例。

**语言模型**

<img src="assets/readme/screenshots/13-settings-llm.webp" alt="语言模型配置" width="100%">

- 支持 DeepSeek / OpenAI / Ollama / 自定义（OpenAI 兼容接口），切换提供商会自动填充默认 API URL；
- 每张模型卡片独立配置 API URL、API Key 和模型名，可一键拉取模型列表后选择；
- 同一时刻只有一个模型处于启用状态，开启新模型会自动关闭其他模型，可逐卡片测试连接。

> 截图中实例地址、API URL 与 API Key 已打码。

### 4. 启动前端

```bash
cd frontend
npm install
npm run dev
```

打开 `http://localhost:5173`。开发服务器会把 `/api` 代理到 `http://127.0.0.1:8000`。

### 5. 跑通第一个作品

1. 新建作品，粘贴或导入剧本；
2. 在剧本页完成评估与解析；
3. 进入资产库，生成并审核角色、场景、道具；
4. 生成分镜图，确认后进入分镜看板；
5. 按镜头顺序生成视频；
6. 在合成页生成 / 审核配音与 BGM；
7. 导出成片。

### 测试

```bash
cd backend && .venv/bin/python -m pytest tests/ -v   # 2999 个后端测试用例（2026-12-22 由 scripts/dev/repo_stats.py 统计）
cd frontend && npm run build
```

> Windows 下将 `.venv/bin/` 替换为 `.venv\Scripts\`。

## 项目结构

```text
director-lab/
├── backend/
│   ├── app/
│   │   ├── api/v1/          # REST 接口：剧本 / 资产 / 分镜 / 生成 / 音频 / 合成 / Agent
│   │   ├── services/        # 业务服务：解析、资产计划、分镜链、语音匹配、一致性、Agent
│   │   ├── integrations/    # ComfyUI 客户端与实例池
│   │   ├── worker/          # 调度器与生成 / 合成 / 导出 / 解析执行器
│   │   └── core/            # 配置、数据库、日志
│   ├── data/workflows/      # ComfyUI 工作流定义（H3 / Qwen / TTS / BGM）
│   ├── tests/               # 2999 个后端测试用例（2026-12-22 统计）
│   └── alembic/             # 数据库迁移
├── frontend/
│   └── src/                 # Vue 3 页面、组件、状态与 API 客户端
├── docs/
│   ├── model/               # ComfyUI 与模型一键部署脚本
│   ├── agent-runtime/       # Agent Runtime 权威文档（架构、数据模型、指标、runbook、实施记录）
│   ├── _archive/            # 历史资料归档（仅背景，不作为开发依据）
│   ├── series/              # 系列 / 多集连续性设计与实现报告
│   └── img/                 # 历史页面截图
├── assets/readme/           # 本 README 使用的截图、作品与视频
├── scripts/                 # 一键部署 / 打包脚本（含 Windows exe 构建）
├── dist_desktop/            # Windows exe 打包产物（构建生成，不入库）
└── README.md
```

## 当前状态与路线图

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| 剧本创建 / 评估 / 解析 | 已实现 | 支持分集、场景、角色、道具、对白解析 |
| 角色 / 场景 / 道具资产库 | 已实现 | 审核、版本化、重新生成、跨镜头复用 |
| 分镜规划与分镜图生成 | 已实现 | 多参考图绑定、一致性校验、批量生成 |
| 视频串行链式生成 | 已实现 | H3 Ref2VA / FLF2V / T2V，尾帧接首帧 |
| TTS 配音 / BGM / 合成导出 | 已实现 | 音画解耦、FFmpeg 混音与字幕 |
| AI 导演台 | 部分实现 | 单 Agent 工具调用、审批、记忆；Agent Runtime 按项目真实进度生成计划并覆盖解析 → 资产 → 分镜图 → 视频 → 合成 → 导出的多步链路，支持审批/审核后自动继续、重启恢复、暂停/取消、目标级预算（`DLAB_AGENT_RUNTIME_CHAT_ENABLED` 默认关闭），前端目标卡片与审核手动验收仍在完善 |
| 系列 / 多集连续性 | 部分实现 | 数据模型、页面和连续性规则已落地；支持逐集用户剧本、公共素材库快照与单集制作链路 |
| 小说前置层（series-novel） | 部分实现 | 小说导入/切章 → 逐章提取实体表 → 批量生成剧本（代码检查 + 最多 2 轮回灌）→ 批量分析 → 按实体出图与审核入库；分镜/视频仍复用单集生产流程，真实出图待 ComfyUI 恢复 |
| BGM Ducking / SFX 素材库 | 规划中 | 当前 BGM 为固定音量 + 结尾淡出 |
| 多用户 / 权限体系 | 未开始 | 当前定位为单用户自托管工作台 |

## 已知限制

- **必须自备渲染算力**：仓库不包含模型权重，真实生成依赖可用的 ComfyUI 与 GPU。
- **不是全自动黑盒**：资产审核、镜头审核和 Agent 高风险操作保留人工确认，这是刻意设计。
- **Agent 仍是单 Agent**：已具备意图识别、工具调用、审批、会话记忆，以及状态驱动的多步 Agent Runtime
  （按项目真实进度生成计划、审批/审核后自动继续、重启恢复、暂停/取消与目标级预算）；多 Agent 协作与完整前端目标卡片仍在后续阶段。
- **Agent Runtime 默认关闭**：`DLAB_AGENT_RUNTIME_CHAT_ENABLED` 默认 `false`，关闭时 `/chat` 行为与接入前一致；
  打开后也只接管批量生产类请求，单镜头 / 单实体生成仍走原有随手生成与审批流程。
- **音乐 / MV 对话默认关闭**：`DLAB_AGENT_MEDIA_CHAT_ENABLED` 默认 `false`。音乐与 MV 的对话链路目前只过了 mock 端到端验收（33 个场景），
  真实 GPU 上的一次完整生成（尤其 MV 分段与拼接）尚未跑通，建议真机验收通过后再打开。
  关闭期间「音乐创作」「MV 视频」页面仍可正常单独使用，不受该开关影响。
- **系列能力尚在完善**：系列页面、数据模型和连续性规则已落地；小说前置层已提供导入到实体出图的完整前置链路（见 docs/series/16-novel-prelayer-implementation.md），真实 GPU 出图/出片仍需可用 ComfyUI 验证。
- **示例数据不在仓库中**：`backend/data/` 已被 `.gitignore` 忽略，README 只保留压缩后的展示素材。

## 文档

| 文档 | 内容 |
| --- | --- |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | 状态机、任务队列、部署与备份 |
| [API.md](docs/API.md) | HTTP 接口定义 |
| [DATABASE.md](docs/DATABASE.md) | 表结构与数据字段 |
| [WORKFLOW.md](docs/WORKFLOW.md) | 工作流上传、校验、注入与 H3 生成 |
| [PROMPTS.md](docs/PROMPTS.md) | 剧本解析与分镜设计的 LLM 层规则 |
| [FRONTEND.md](docs/FRONTEND.md) | 前端页面、样式与交互 |
| [DEVELOPMENT.md](docs/DEVELOPMENT.md) | 环境搭建、启动、测试与部署 |
| [docs/agent-runtime/](docs/agent-runtime/README.md) | Agent Runtime 权威文档（架构、数据模型、指标、runbook、实施记录） |
| [docs/_archive/](docs/_archive/README.md) | 历史审计与交付归档（仅背景，不作为开发依据） |
| [docs/series/](docs/series/) | 系列 / 多集连续性设计与实现报告 |

## 素材说明

README 中的界面截图来自本地真实运行的产品；作品素材来自示例项目《游乐场》的实际生成结果，全部经过压缩：

- 截图：`docs/img/` 与 `assets/readme/screenshots/`，统一转为 WebP 以减小体积；
- 角色 / 场景 / 道具 / 分镜：`assets/readme/gallery/`，由原始 PNG 转为 WebP；
- 视频：`assets/readme/gallery/video/`，包含 3 秒 GIF 预览、2:12 压缩成片 MP4 与成片海报帧；
- 截图中的实例地址、API URL、API Key 均已打码；
- 原始媒体位于 `backend/data/media/`，因体积与数据安全原因不入库。

## License

当前仓库尚未声明开源许可证。如需商用、二次分发或用于闭源产品，请先联系作者确认授权。

## 致谢

- [ComfyUI](https://github.com/comfyanonymous/ComfyUI) 提供本地渲染底座；
- Qwen-Image、MiniMax H3、Qwen3-TTS 提供图像、视频与语音模型；
- [FastAPI](https://fastapi.tiangolo.com/)、[Vue](https://vuejs.org/)、[Naive UI](https://www.naiveui.com/)、[FFmpeg](https://ffmpeg.org/) 提供工程基础。

---

<div align="center">

如果 Director-Lab 对你有帮助，欢迎点一个 Star，或提交 Issue / PR 一起完善这条短剧生产流水线。

</div>
