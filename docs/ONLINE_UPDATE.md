# Director-Lab Windows 免安装版在线更新

> 方案版本：2026-12-21  
> 适用对象：PyInstaller `--onefile` 交付的 `DirectorLab.exe`（Windows x64）

## 1. 实施前审计（P0 结论）

| 关注点 | 当前实现事实 | 结论 / 处理 |
|---|---|---|
| 打包结构 | `scripts/build_windows.ps1` + `backend/directorlab.spec` 生成 `dist_desktop/DirectorLab.exe`；`frontend/dist`、`backend/alembic.ini`、`backend/alembic`、`backend/data/workflows`、可选 `backend/packaging/bin` 均打进 EXE | 第一期完整替换 EXE 即可同步更新前端/后端/迁移/内置工作流；`VERSION` 已加入 `datas` 随包携带 |
| 外部交付文件 | 构建脚本会把 `sales/xianyu/delivery` 下的文档复制到 `dist_desktop`（本目录被 `.gitignore` 忽略） | 经核对属于使用手册/提示词模板，不是程序运行必需资源，**不纳入自动更新** |
| 用户数据目录 | `backend/app/desktop.py` 固定 `%APPDATA%\DirectorLab`，设置 `DLAB_DATA_DIR` / `DLAB_DATABASE_URL` / `DLAB_MEDIA_DIR`，日志在 `%APPDATA%\DirectorLab\logs` | 更新器只读写 `%APPDATA%\DirectorLab\data\update`；绝不清理/覆盖 projects、media、runtime_settings、用户工作流 |
| 数据库迁移 | `backend/app/main.py` 的 `_startup_selfcheck()` 启动时执行 `alembic upgrade head` | 新版启动前用 SQLite Backup API 备份；新版启动握手前检查迁移结果，迁移失败写 `failed` 握手触发回滚并恢复数据库 |
| 活动任务 | `Task`（queued/pending/running）、`Job`（queued/running/submission_unknown/chained_wait）、`MusicTask`（queued/running）、`MvTask`（queued/generating_*/awaiting_*/concatenating） | readiness 汇总四类活动任务；默认阻止安装，强制更新需二次确认 |
| 版本来源 | 原 `frontend/package.json`、`backend/pyproject.toml` 各有一个 `1.0.0`，仓库无统一版本文件 | 新增根目录 `VERSION` 作为唯一事实来源（后端 `app.core.version` 读取，打包带 `_MEIPASS/VERSION`）；测试保证与 `pyproject.toml`/`package.json` 一致；Release tag / 清单 / 产物版本都从 `VERSION` 派生 |
| 更新源 | 仓库 README 标注 Private Repository，尚无公开下载源 | 新增 `update_manifest_url` 配置，**默认留空**；未配置时 `POST /api/update/check` 返回 `update_source_not_configured`，不把私有 GitHub Release URL 当公开源 |
| 签名公钥 | 原项目无签名机制 | 后端支持 Ed25519 清单验签，公钥配置 `update_public_key`（默认留空，缺失时返回 `update_public_key_not_configured`）；提供 `scripts/generate_update_keys.py` 生成密钥对 |
| 桌面退出 | `desktop.py` 原使用 `uvicorn.run(...)` | 改为显式 `uvicorn.Server` + `app/desktop_runtime.py`，更新接口通过 `server.should_exit = True` 触发优雅退出，lifespan 正常停止内嵌 worker |
| 无写权限目录 | 未处理 | readiness 用目标目录临时文件探测写入权限；无权限时拒绝启动更新器并给出手动更新指引，不静默提权 |

### 仍需外部确认的依赖（不在代码内擅自假定）

1. **公开下载源**：推荐单独公开仓库 `director-lab-releases` 或静态 HTTPS 站点，只放 `latest.json`、`latest.json.sig` 与 `v<version>/` 资产；源码仓库可继续私有。GitHub Release 跳转到 `objects.githubusercontent.com` 已按“初始域为 github.com”白名单兼容。
2. **生产签名密钥**：运行 `python scripts/generate_update_keys.py --private-key-out <仓库外路径>`，私钥放入 CI Secret `DLAB_UPDATE_SIGNING_KEY`，公钥写入客户端配置 `update_public_key`（`%APPDATA%\DirectorLab\data\runtime_settings.json` 或 `DLAB_UPDATE_PUBLIC_KEY`）。
3. **真实 Windows 10/11 升级验收**：CI 只覆盖单元/模拟测试与 Windows 构建；真实旧版升级、失败回滚需在 Windows 机器按第 7 节验收。
4. **Authenticode 代码签名**（建议后续）：Ed25519 更新清单签名保护更新链路，不等同于 Windows 代码签名。

## 2. 架构与文件位置

```
DirectorLab.exe (用户放置位置)
  ├─ 设置 → 关于与更新 (Vue)
  ├─ /api/update/* (FastAPI，仅本机访问)
  └─ 下载/验签/校验后启动独立更新器
           │
           ▼
%LOCALAPPDATA%\DirectorLab\Updater\<version>\DirectorLabUpdater.exe
           ├─ 等旧进程退出（默认 60s，不强杀）
           ├─ 备份旧 EXE → ReplaceFileW/MoveFileExW 替换 → 启动新版 --update-run-id <id>
           ├─ 轮询 %APPDATA%\DirectorLab\data\update\startup-status.json + /api/health
           └─ 失败：停止新版 → 恢复旧 EXE → 恢复 SQLite 备份 → 重启旧版
```

| 路径 | 说明 |
|---|---|
| `%APPDATA%\DirectorLab\data\update\downloads\<version>\` | 下载缓存（先 `.part`，校验通过才改名） |
| `%APPDATA%\DirectorLab\data\update\update-state.json` | 下载/安装/更新器状态（原子写） |
| `%APPDATA%\DirectorLab\data\update\history.json` | 已检查过的版本更新日志（最多 20 条） |
| `%APPDATA%\DirectorLab\data\update\startup-status.json` | 新版启动握手（含 run-id / pid / version / port） |
| `%APPDATA%\DirectorLab\data\update\backups\<run-id>\` | 旧 EXE 备份、数据库备份及 sidecar、`updater.log`（成功/失败后保留最近 3 份） |
| `%LOCALAPPDATA%\DirectorLab\Updater\<version>\DirectorLabUpdater.exe` | 按版本摆放的独立更新器 |

## 3. 配置

后端配置项（`backend/app/core/config.py`，支持环境变量 `DLAB_*` 或 `%APPDATA%\DirectorLab\data\runtime_settings.json`）：

| 配置 | 默认 | 说明 |
|---|---|---|
| `update_manifest_url` | `""` | `latest.json` 的 HTTPS URL（如 `https://downloads.example.com/director-lab/latest.json`） |
| `update_public_key` | `""` | Ed25519 公钥：base64/hex 原始 32 字节、PEM 或 DER |
| `update_trusted_hosts` | `""` | 额外可信下载域名，逗号分隔；清单所在域名自动信任 |
| `update_check_timeout_seconds` | `15` | 检查更新超时 |
| `update_download_timeout_seconds` | `30` | 流式下载单次读取超时 |
| `update_max_download_bytes` | `1000000000` | 单个资产大小上限（还受清单 size 校验） |
| `update_max_manifest_bytes` | `2097152` | 清单/签名大小上限 |

也支持**随 EXE 打包的默认更新源** `backend/app/services/update/release_config.json`（只含公开 `manifest_url` / `public_key` / `trusted_hosts` / `ca_certificate` / `channel`）：发布前执行 `python scripts/configure_update_source.py --manifest-url https://.../latest.json --public-key <公钥> --trusted-hosts cdn.example.com` 写入，再构建 EXE；运行时 `runtime_settings.json`/环境变量优先于随包默认值。**仓库内 `release_config.json` 现已预置 212.64.16.68 的公开部署配置**（清单 URL + Ed25519 公钥 + 自签 CA 证书），Windows 构建产物开箱即可在「设置 → 关于与更新」检查更新；`build_windows.ps1` 会打印当前随包更新源，`DLAB_UPDATE_MANIFEST_URL` / `DLAB_UPDATE_PUBLIC_KEY` / `DLAB_UPDATE_CA_CERTIFICATE_FILE` 环境变量可覆盖。该文件只允许公开信息，绝不放私钥或长期访问令牌（有测试守护）。

### 3.1 无域名 / 无备案：IP 直连 HTTPS（自签证书 + 客户端内置 CA）

没有可备案域名时，更新源可以直接用 `https://<服务器IP>/director-lab/latest.json`。客户端只允许 HTTPS，而公共 CA 一般不为 IP 签发证书，因此采用：

1. 自建本地 CA，用其签发一张 SAN 为 `IP:<服务器IP>` 的服务器证书（`scripts/generate_update_tls.py`，`cryptography` 实现，无需 openssl 命令）；
2. 把 **CA 证书（公开信息）** 用 `configure_update_source.py --ca-certificate-file` 写入随 EXE 打包的 `release_config.json` 的 `ca_certificate` 字段（也可用 `DLAB_UPDATE_CA_CERTIFICATE` / `runtime_settings.json` 的 `update_ca_certificate` 覆盖）；
3. 客户端配置了 `ca_certificate` 时**只信任这张 CA**（证书钉扎，不信任系统 CA）；留空时沿用系统 CA。校验仍打开 `check_hostname`，按 IP SAN 匹配。`downloader.make_http_client` 固定 `trust_env=False`，不走进程的 `HTTP(S)_PROXY/ALL_PROXY`。

```bash
# 1) 生成 CA 与服务器证书（默认输出到 certs/update-tls/，已在 .gitignore 中忽略）
backend/.venv/bin/python scripts/generate_update_tls.py --host 212.64.16.68
#    产物：ca.key/ca.crt（CA 私钥只留发布机）、server.key/server.crt、fullchain.crt
#    续期只换叶子：同命令重复执行即可沿用已有 CA；重建 CA 加 --new-ca --force（需重新打包客户端）

# 2) 写入随包更新源配置（公钥 + CA 证书，都是公开信息）
backend/.venv/bin/python scripts/configure_update_source.py \
  --manifest-url https://212.64.16.68/director-lab/latest.json \
  --public-key <Ed25519 公钥 base64> \
  --ca-certificate-file certs/update-tls/ca.crt
```

nginx（只暴露更新产物目录，443 需在云安全组放行）：

```nginx
server {
    listen 443 ssl;
    server_name 212.64.16.68;
    ssl_certificate     /home/ubuntu/director-lab/certs/update-tls/fullchain.crt;
    ssl_certificate_key /home/ubuntu/director-lab/certs/update-tls/server.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    location /director-lab/ {
        alias /home/ubuntu/director-lab-releases/;   # 发布产物（latest.json、.sig、v<版本>/）
        autoindex off;
        add_header Cache-Control "no-store";
        default_type application/octet-stream;
    }
    location / { return 404; }
}
```

`backend/tests/test_update_tls_ip.py` 用真实本地 TLS 服务验证了「带随包 CA 可拉清单并下载、无 CA / 另一张 CA 必被拒绝、私钥不能写入配置、manager 会把 CA 传给 check 与 download」。注意：CA 证书内置在 EXE 里，重建 CA 必须重新发布客户端；只换服务器叶子证书（同一 CA 签发）不需要发新版。

## 4. 后端 API

仅允许本机回环访问（非本地 `client host` 或外部 `X-Forwarded-For` 返回 403 `update_local_only`；`DLAB_UPDATE_ALLOW_REMOTE=1` 仅供测试/特殊部署）。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/update/info` | 当前版本、更新器版本、平台、更新源/公钥是否配置、当前状态 |
| POST | `/api/update/check` | 拉取 `latest.json` + `.sig`，**先验签原始字节再解析**，校验字段/域名/SemVer 比较，返回更新日志与历史 |
| POST | `/api/update/download` | 后台线程下载 `app` + `updater`，先写 `.part`，校验大小 + SHA-256 后改名 |
| GET | `/api/update/status` | 状态、进度、速度、已下载字节、错误码、日志/备份路径、更新器写回的最终状态 |
| POST | `/api/update/cancel` | 取消下载并清理 `.part` |
| GET | `/api/update/readiness` | 活动任务统计（Task/Job/MusicTask/MvTask）、目录写权限、磁盘空间、数据库存在/可读、更新包就绪 |
| POST | `/api/update/install` | 要求 `{"confirmed": true}`；有活动任务时需 `{"confirmed": true, "force": true, "confirm_interrupt": true}`；准备数据库备份、同卷暂存、落盘更新器、启动更新器并请求 Uvicorn 优雅退出 |

校验顺序：HTTPS → Ed25519 验签原始清单字节 → 解析/校验清单（product/channel/schema/平台/URL 可信域/文件名/size/sha256/min_updater_version）→ SemVer 比较 → 下载 `.part` → size → SHA-256 → 改名 → readiness → 安装准备。

## 5. 测试与构建

```bash
# 后端更新模块测试
cd backend && .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_update_*.py

# 前端类型/构建/单测/设计门禁
cd frontend && npx vue-tsc -b && npm run build && npm test
npm run check:colors && npm run check:breakpoints && npm run check:contrast:strict

# Windows 构建（输出 dist_desktop/DirectorLab.exe 与 DirectorLabUpdater.exe）
powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1
```

后端依赖新增 `cryptography>=42.0.0`（Ed25519 验签）。

## 6. 发布步骤（P4）

1. 修改根目录 `VERSION`（SemVer，例如 `1.2.0`），同步 `backend/pyproject.toml` 与 `frontend/package.json`（测试会校验一致）。
2. 推送 tag `v1.2.0` 触发 `.github/workflows/release-windows.yml`，或在本机 Windows 执行 `scripts/build_windows.ps1`。
3. 生成清单并签名（自动计算大小/SHA-256，禁止手填）：

```bash
python scripts/build_release.py \
  --artifacts-dir dist_desktop \
  --output-dir dist_release \
  --download-base-url https://downloads.example.com/director-lab \
  --private-key-env DLAB_UPDATE_SIGNING_KEY \
  --note "优化连续集工作流"
```

输出：`dist_release/latest.json`、`latest.json.sig`、`v1.2.0/DirectorLab.exe`、`v1.2.0/DirectorLabUpdater.exe`。清单可选字段 `release_url`（HTTPS）用于「查看完整发布说明」链接，可用 `--release-url` 指定。

4. 验证清单签名与资产摘要：

```bash
python scripts/verify_update_release.py \
  --manifest-file dist_release/latest.json \
  --signature-file dist_release/latest.json.sig \
  --manifest-url https://downloads.example.com/director-lab/latest.json \
  --assets-dir dist_release/v1.2.0
```

5. 把产物发布到更新源目录（本机 nginx 443 指向 `/home/ubuntu/director-lab-releases/`）并做一次真实 HTTPS 自检——脚本会先落资产再原子替换 `latest.json.sig` / `latest.json`，失败不会污染线上清单：

```bash
python scripts/publish_update_release.py \
  --release-dir dist_release \
  --target-dir /home/ubuntu/director-lab-releases \
  --manifest-url https://212.64.16.68/director-lab/latest.json \
  --public-key <Ed25519 公钥> \
  --ca-certificate-file certs/update-tls/ca.crt
```

> 其它下载源（如公开 GitHub Release / 普通域名）也可用该脚本的 `--target-dir`/`--manifest-url` 组合，只是 CA 参数换成本机系统 CA（不传 `--ca-certificate-file`）。客户端如需临时覆盖更新源，可在 `runtime_settings.json` 配 `update_manifest_url` / `update_public_key` / `update_ca_certificate`（与发布公钥/CA 一致）。
6. 在一台 Windows 10/11 x64 上从真实旧版执行升级与回滚验收（见下）。

### 6.1 GitHub Actions 构建（release-windows.yml，当前发布方式）

仓库为公开仓库，Windows 免安装版由 `.github/workflows/release-windows.yml` 在 `windows-latest` 上构建：

1. 推 `v<version>` tag（必须与根目录 `VERSION` 一致）触发工作流：前端 `npm ci / npm test / npm run build` → 后端依赖 → `pytest tests/test_update_*.py` → `FedericoCarboni/setup-ffmpeg@v3` 安装 ffmpeg/ffprobe → `scripts/build_windows.ps1 -SkipFrontend`（PyInstaller 打包 `DirectorLab.exe` 与 `DirectorLabUpdater.exe`，ffmpeg 打进 `packaging/bin`）→ 创建 GitHub Release 并上传两个 EXE。
2. `secrets.DLAB_UPDATE_SIGNING_KEY` / `vars.UPDATE_DOWNLOAD_BASE_URL` 都配置时，CI 还会用 `build_release.py` 生成并签名清单、随 Release 一起上传；当前未配置该 Secret，**清单在发布机本地用私钥签名**（私钥不入 GitHub）。
3. 发布机签名 + 发布（以 1.0.3 为例）：
   ```bash
   curl -fL -o DirectorLab.exe https://github.com/guo2157/director-lab/releases/download/v1.0.3/DirectorLab.exe
   curl -fL -o DirectorLabUpdater.exe https://github.com/guo2157/director-lab/releases/download/v1.0.3/DirectorLabUpdater.exe
   python scripts/build_release.py --artifacts-dir <两个EXE所在目录> --output-dir dist_release \
     --download-base-url https://212.64.16.68/director-lab --version 1.0.3 \
     --private-key-file ~/.director-lab-update-keys/update-signing-key.pem --note "更新说明"
   python scripts/publish_update_release.py --release-dir dist_release \
     --target-dir /home/ubuntu/director-lab-releases \
     --manifest-url https://212.64.16.68/director-lab/latest.json \
     --public-key <Ed25519 公钥> --ca-certificate-file certs/update-tls/ca.crt
   ```
   发布结果：`/home/ubuntu/director-lab-releases/{latest.json,latest.json.sig,v1.0.2/,v1.0.3/}`（旧版本目录保留用于回滚）。

工作流两个 Windows 坑（已修，改动时别回退）：

- **pwsh 不会给原生命令展开通配符**：`uv run pytest tests/test_update_*.py` 在 Windows runner 上收到字面量直接报 `file or directory not found`；要 `Get-ChildItem tests\test_update_*.py | % FullName` 展开后再传。
- **更新器失败路径 `MessageBoxW` 是模态阻塞**：Windows 上 `tests/test_update_updater.py` 会卡死在弹窗上（Linux 分支 no-op 所以本地不暴露）；`DLAB_UPDATER_NO_DIALOG=1` 关闭弹窗，测试 autouse fixture 与 `scripts/win_update_acceptance.ps1` 都会设置它。
- CI runner 的 PATH 里默认没有 ffmpeg：不装的话产物只有 ~39MB（历史本地产物 ~208MB 含 ffmpeg/ffprobe），合成/导出功能退化。


## 7. Windows 手工验收

运行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\win_update_acceptance.ps1 `
  -ReleaseDir dist_release -PublicKey <发布的base64公钥> -BaseUrl https://downloads.example.com/director-lab
```

脚本会：

1. 校验 `latest.json` 签名、字段与 `v<version>` 资产 SHA-256/大小；检查更新器 `--version`；
2. 在临时沙箱中调用**真实 `DirectorLabUpdater.exe`** 执行一次替换 → 启动失败 → 回滚（验证 Win32 替换 API、旧 EXE 恢复、SQLite 备份恢复、状态文件 `rolled_back`）；
3. 打印真实升级手工清单：

- 备份 `%APPDATA%\DirectorLab` 后，用旧版本 `DirectorLab.exe` 启动并配置更新源/公钥；
- 进入「设置 → 关于与更新」点击检查更新，确认显示新版本号、更新日志、签名与摘要校验；
- 运行一个生成任务时点击安装应显示活动任务数量并默认阻止；确认任务完成后立即安装应创建数据库备份、启动更新器、应用退出并重启；
- 升级后核对项目、剧本、资产、图片/视频/音频、模型配置与媒体目录完整；
- 回滚场景：用一份签名清单故意指向无法启动的新版 EXE（或修改新版本握手失败），确认自动恢复旧 EXE 与数据库备份并重启旧版；
- 覆盖网络断开、下载取消、大小错误、SHA-256 错误、签名错误、无写权限目录、用户取消 UAC、主进程不退出、更新器被中断等异常（对应 `backend/tests/test_update_*.py` 中的自动化用例）。

## 8. 已知边界

- 只做 `stable` 渠道、完整 EXE 替换，不做差分补丁。
- 仅支持 `DirectorLab.exe`（`DLAB_DESKTOP_CONSOLE=1` 的 `DirectorLabConsole.exe` 调试版拒绝在线安装）。
- 非打包开发态/Linux 部署只展示版本信息，不执行替换。
- 更新器不做静默提权：程序目录不可写时提示手动替换或由用户主动以管理员身份运行/移动目录。
- 数据库恢复仅在新版进程已启动且启动验证失败时执行；成功更新保留原数据库（Alembic 正常迁移）。
