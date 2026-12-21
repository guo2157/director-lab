# 构建 Director Lab Windows 单文件 exe
# 用法：powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1
param(
    [switch]$SkipFrontend
)

# 允许原生命令输出到 stderr（PS5.1 下会被当作终止错误），改为手动检查退出码
$ErrorActionPreference = "Continue"

$Repo = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Repo "backend"
$Python = Join-Path $Backend ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    throw "未找到 $Python，请先创建 backend/.venv 并安装依赖"
}
$VersionFile = Join-Path $Repo "VERSION"
if (-not (Test-Path $VersionFile)) {
    throw "未找到根目录 VERSION（唯一版本来源），请先写入如 1.0.0"
}
$AppVersion = (Get-Content $VersionFile -Raw).Trim()
if ($AppVersion -notmatch '^\d+\.\d+\.\d+') {
    throw "VERSION 不是合法 SemVer：$AppVersion"
}
Write-Host "构建 Director-Lab v$AppVersion ..."

# 随包更新源配置（release_config.json 只含公开信息：HTTPS 清单地址、Ed25519 公钥、可选自签 CA 证书）。
# 默认沿用仓库内已写好的部署配置；如设置了环境变量则覆盖写入。
$UpdateCfgPath = Join-Path $Repo "backend\app\services\update\release_config.json"
if ($env:DLAB_UPDATE_MANIFEST_URL -and $env:DLAB_UPDATE_PUBLIC_KEY) {
    Write-Host "[0/4] 写入随包更新源配置（来自环境变量）..."
    $cfgArgs = @("--manifest-url", $env:DLAB_UPDATE_MANIFEST_URL, "--public-key", $env:DLAB_UPDATE_PUBLIC_KEY)
    if ($env:DLAB_UPDATE_TRUSTED_HOSTS) { $cfgArgs += @("--trusted-hosts", $env:DLAB_UPDATE_TRUSTED_HOSTS) }
    if ($env:DLAB_UPDATE_CA_CERTIFICATE_FILE) { $cfgArgs += @("--ca-certificate-file", $env:DLAB_UPDATE_CA_CERTIFICATE_FILE) }
    & $Python (Join-Path $Repo "scripts\configure_update_source.py") @cfgArgs
    if ($LASTEXITCODE -ne 0) { throw "写入更新源配置失败" }
} else {
    try {
        $cfg = Get-Content $UpdateCfgPath -Raw | ConvertFrom-Json
        if ($cfg.manifest_url) {
            $caState = if ($cfg.ca_certificate) { "已配置（自签 CA）" } else { "无（走系统 CA）" }
            $pkState = if ($cfg.public_key) { "已配置" } else { "缺失" }
            Write-Host "随包更新源：$($cfg.manifest_url)（公钥 $pkState，自定义 CA $caState）"
            if (-not $cfg.public_key) { Write-Warning "release_config.json 缺少 public_key：检查更新会失败" }
        } else {
            Write-Warning "release_config.json 的 manifest_url 为空：打包后的 EXE 点击「检查更新」会提示未配置更新源"
        }
    } catch { Write-Warning "读取 release_config.json 失败：$_" }
}

if (-not $SkipFrontend) {
    Write-Host "[1/4] 构建前端 ..."
    Push-Location (Join-Path $Repo "frontend")
    try {
        npm run build
    } finally {
        Pop-Location
    }
}
if (-not (Test-Path (Join-Path $Repo "frontend\dist\index.html"))) {
    throw "frontend/dist 不存在，前端构建失败"
}

Write-Host "[2/4] 收集 ffmpeg / ffprobe ..."
$BinDir = Join-Path $Backend "packaging\bin"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
foreach ($name in @("ffmpeg.exe", "ffprobe.exe")) {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) {
        Copy-Item $cmd.Source (Join-Path $BinDir $name) -Force
        Write-Host "  + $name <- $($cmd.Source)"
    } else {
        Write-Warning "PATH 中未找到 $name，导出/合成功能将依赖目标机器自行安装"
    }
}

Write-Host "[3/4] 准备 PyInstaller ..."
$HasPyInstaller = $false
try {
    & $Python -m PyInstaller --version *> $null
    $HasPyInstaller = ($LASTEXITCODE -eq 0)
} catch {}
if (-not $HasPyInstaller) {
    $Uv = Get-Command uv -ErrorAction SilentlyContinue
    if ($Uv) {
        & uv pip install --python $Python pyinstaller
    } else {
        & $Python -m pip install --upgrade pyinstaller
    }
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 安装失败" }
}

Write-Host "[4/4] 打包 exe（首次约需数分钟）..."
$DistPath = Join-Path $Repo "dist_desktop"
$WorkPath = Join-Path $Repo "build\desktop"
& $Python -m PyInstaller --noconfirm --clean `
    --distpath $DistPath --workpath $WorkPath `
    (Join-Path $Backend "directorlab.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }

$ExeName = if ($env:DLAB_DESKTOP_CONSOLE -eq "1") { "DirectorLabConsole.exe" } else { "DirectorLab.exe" }
$Exe = Join-Path $DistPath $ExeName

Write-Host "[4.5/5] 打包独立更新器 DirectorLabUpdater.exe ..."
$UpdaterWorkPath = Join-Path $Repo "build\updater"
& $Python -m PyInstaller --noconfirm --clean `
    --distpath $DistPath --workpath $UpdaterWorkPath `
    (Join-Path $Backend "directorlab_updater.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 更新器打包失败" }
$UpdaterExe = Join-Path $DistPath "DirectorLabUpdater.exe"
if (-not (Test-Path $UpdaterExe)) { throw "未生成 $UpdaterExe" }

Write-Host "[5/5] 拷贝使用手册与提示词模板 ..."
$DocsDir = Join-Path $Repo "sales\xianyu\delivery"
if (Test-Path $DocsDir) {
    Get-ChildItem $DocsDir -File | ForEach-Object {
        Copy-Item $_.FullName (Join-Path $DistPath $_.Name) -Force
        Write-Host "  + $($_.Name)"
    }
} else {
    Write-Warning "未找到 $DocsDir，跳过手册与模板"
}

Write-Host ""
Write-Host "构建完成：$Exe"
Write-Host "独立更新器：$UpdaterExe"
Write-Host "版本：$AppVersion"
Write-Host "首次运行会在 %APPDATA%\DirectorLab 下创建数据库与媒体目录，未配置 ComfyUI 时自动打开设置页。"
Write-Host "下一步发布：python scripts/build_release.py --artifacts-dir dist_desktop --download-base-url https://<公开下载源> --private-key-env DLAB_UPDATE_SIGNING_KEY"
