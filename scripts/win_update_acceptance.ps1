# Director-Lab Windows 在线更新本机验收脚本
#
# 1) 校验发布清单签名/字段/资产摘要；2) 用真实 DirectorLabUpdater.exe 在临时沙箱执行
#    “替换 -> 启动失败 -> 回滚（旧 EXE + SQLite 备份恢复）”；3) 打印真实升级手工清单。
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\win_update_acceptance.ps1 `
#     -ReleaseDir dist_release -PublicKey <base64公钥> -BaseUrl https://downloads.example.com/director-lab
param(
    [string]$ReleaseDir = "dist_release",
    [string]$PublicKey = $env:DLAB_UPDATE_PUBLIC_KEY,
    [string]$BaseUrl = "https://downloads.example.com/director-lab",
    [string]$UpdaterExe = "dist_desktop\DirectorLabUpdater.exe",
    [string]$PythonExe = "backend\.venv\Scripts\python.exe",
    [switch]$SkipSelftest
)

$ErrorActionPreference = "Stop"
# 自动化验收期间关闭更新器的 MessageBox 弹窗，否则失败路径会阻塞等待点击
$env:DLAB_UPDATER_NO_DIALOG = "1"
$Repo = Split-Path -Parent $PSScriptRoot
if (-not [System.IO.Path]::IsPathRooted($ReleaseDir)) { $ReleaseDir = Join-Path $Repo $ReleaseDir }
if (-not [System.IO.Path]::IsPathRooted($UpdaterExe)) { $UpdaterExe = Join-Path $Repo $UpdaterExe }
if (-not [System.IO.Path]::IsPathRooted($PythonExe)) { $PythonExe = Join-Path $Repo $PythonExe }
$Version = (Get-Content (Join-Path $Repo "VERSION") -Raw).Trim()
$failures = New-Object System.Collections.Generic.List[string]

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if ($Condition) {
        Write-Host "  [PASS] $Message" -ForegroundColor Green
    } else {
        Write-Host "  [FAIL] $Message" -ForegroundColor Red
        $script:failures.Add($Message) | Out-Null
    }
}

Write-Host "== 1. 发布清单 / 资产校验 =="
$ManifestFile = Join-Path $ReleaseDir "latest.json"
$SigFile = Join-Path $ReleaseDir "latest.json.sig"
$VersionDir = Join-Path $ReleaseDir "v$Version"
if (-not (Test-Path $ManifestFile) -or -not (Test-Path $SigFile)) {
    Assert-True $false "缺少 $ManifestFile 或 $SigFile（先运行 scripts/build_release.py）"
} elseif (-not $PublicKey) {
    Assert-True $false "缺少 -PublicKey（或环境变量 DLAB_UPDATE_PUBLIC_KEY）"
} else {
    & $PythonExe (Join-Path $Repo "scripts\verify_update_release.py") `
        --manifest-file $ManifestFile --signature-file $SigFile `
        --public-key $PublicKey --manifest-url "$($BaseUrl.TrimEnd('/'))/latest.json" `
        --assets-dir $VersionDir
    Assert-True ($LASTEXITCODE -eq 0) "清单签名、字段与资产 SHA-256/大小校验"
}

if (Test-Path $UpdaterExe) {
    $VerFile = Join-Path $env:TEMP ("dlab-updater-version-" + [guid]::NewGuid().ToString("N") + ".txt")
    & $UpdaterExe --version-file $VerFile
    $verOut = if (Test-Path $VerFile) { (Get-Content $VerFile -Raw).Trim() } else { "" }
    Remove-Item $VerFile -ErrorAction SilentlyContinue
    Assert-True ($verOut -match "DirectorLabUpdater") "更新器 --version-file 可执行：$verOut"
} else {
    Assert-True $false "找不到更新器 $UpdaterExe（先执行 scripts/build_windows.ps1）"
}

if (-not $SkipSelftest) {
    Write-Host ""
    Write-Host "== 2. 真实更新器回滚自测（临时沙箱，不触碰真实安装与用户数据） =="
    $Sandbox = Join-Path $env:TEMP ("dlab-updater-selftest-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path (Join-Path $Sandbox "app") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $Sandbox "backups") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $Sandbox "update") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $Sandbox "data") | Out-Null

    $Target = Join-Path $Sandbox "app\DirectorLab.exe"
    $Staged = Join-Path $Sandbox "app\.DirectorLab.exe.selftest.staged"
    $Backup = Join-Path $Sandbox "backups\DirectorLab.exe.bak"
    $DbPath = Join-Path $Sandbox "data\director_lab.db"
    $DbBackup = Join-Path $Sandbox "backups\director_lab_selftest.sqlite"
    $StateFile = Join-Path $Sandbox "update\update-state.json"
    $StartupFile = Join-Path $Sandbox "update\startup-status.json"
    $LogFile = Join-Path $Sandbox "backups\updater.log"

    # 旧程序用标记字节即可（回滚只比较字节）；新版暂存用真实更新器 PE（启动后立刻退出 -> 触发回滚）
    [System.IO.File]::WriteAllText($Target, "OLD-DIRECTORLAB-EXE-MARKER")
    Copy-Item $UpdaterExe $Staged -Force
    $ExpectedSize = (Get-Item $Staged).Length
    $ExpectedSha = (Get-FileHash $Staged -Algorithm SHA256).Hash.ToLower()

    # 用 Python 创建带关键表的 SQLite 数据库，并用 Backup API 生成更新前备份，再模拟新版迁移改库
    $Py = @'
import sqlite3, sys
db_path, backup_path = sys.argv[1], sys.argv[2]
c = sqlite3.connect(db_path)
c.execute("PRAGMA journal_mode=WAL")
c.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
c.execute("CREATE TABLE task (id VARCHAR(32) PRIMARY KEY, title TEXT)")
c.execute("INSERT INTO alembic_version VALUES ('selftest')")
c.execute("INSERT INTO task VALUES ('tsk_1', 'old-data')")
c.commit()
dst = sqlite3.connect(backup_path)
c.backup(dst)
dst.close()
c.execute("UPDATE task SET title='new-migrated-data'")
c.commit()
c.close()
open(db_path + "-wal", "wb").write(b"stale-wal")
open(db_path + "-shm", "wb").write(b"stale-shm")
'@
    $PyFile = Join-Path $Sandbox "seed_db.py"
    [System.IO.File]::WriteAllText($PyFile, $Py)
    & $PythonExe $PyFile $DbPath $DbBackup
    Assert-True ($LASTEXITCODE -eq 0 -and (Test-Path $DbBackup)) "沙箱数据库与备份已创建"

    # 取一个确实已退出的 PID，避免更新器判断目标进程路径
    $P = Start-Process -FilePath $env:ComSpec -ArgumentList "/c", "exit 0" -PassThru -WindowStyle Hidden
    $P.WaitForExit()
    $DeadPid = $P.Id

    "{`"state`":`"installing`",`"phase`":`"LAUNCH_UPDATER`",`"manifest`":{`"version`":`"$Version`"}}" | Set-Content -Path $StateFile -Encoding UTF8

    & $UpdaterExe `
        --parent-pid $DeadPid `
        --target-exe $Target `
        --staged-exe $Staged `
        --backup-exe $Backup `
        --expected-version $Version `
        --expected-sha256 $ExpectedSha `
        --expected-size $ExpectedSize `
        --run-id selftest `
        --database-backup $DbBackup `
        --database-path $DbPath `
        --state-file $StateFile `
        --log-file $LogFile `
        --startup-status-file $StartupFile `
        --parent-timeout 5 --startup-timeout 3
    $ExitCode = $LASTEXITCODE
    Assert-True ($ExitCode -eq 2) "更新器启动失败后走回滚（退出码 2，实际 $ExitCode）"
    Assert-True ((Get-Content $Target -Raw) -eq "OLD-DIRECTORLAB-EXE-MARKER") "旧 DirectorLab.exe 已恢复"
    Assert-True (Test-Path $Backup) "旧程序备份仍保留"
    $State = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-True ($State.state -eq "rolled_back" -and $State.phase -eq "ROLLBACK_SUCCESS") "状态文件记录 rolled_back/ROLLBACK_SUCCESS"
    $QueryPy = @'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
print(c.execute("select title from task where id='tsk_1'").fetchone()[0])
c.close()
'@
    $QueryFile = Join-Path $Sandbox "query_db.py"
    [System.IO.File]::WriteAllText($QueryFile, $QueryPy)
    $TaskTitle = & $PythonExe $QueryFile $DbPath
    Assert-True ($TaskTitle.Trim() -eq "old-data") "SQLite 备份已恢复（数据回到更新前）"
    Assert-True (-not (Test-Path ($DbPath + "-wal")) -and -not (Test-Path ($DbPath + "-shm"))) "WAL/SHM 旁文件已清理"
    Write-Host "沙箱与日志保留在：$Sandbox" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "== 3. 真实升级手工验收清单（需 Windows 10/11 x64） =="
@"
[ ] 备份 %APPDATA%\DirectorLab（或确认测试机无真实数据）
[ ] 用旧版本 DirectorLab.exe 启动，在 %APPDATA%\DirectorLab\data\runtime_settings.json 配置
    update_manifest_url = "$($BaseUrl.TrimEnd('/'))/latest.json"
    update_public_key   = "<发布公钥>"
[ ] 设置 → 关于与更新：显示当前版本、更新通道、更新源已配置
[ ] 点击「检查更新」：显示新版本 v$Version、更新日志、发布时间；签名/摘要校验通过
[ ] 在生成任务运行时点击「立即安装」：显示活动任务数量并默认阻止（不重启）
[ ] 等待任务完成 → 立即安装：确认框明确说明会关闭并重开；确认后应用退出
[ ] 独立更新器替换 EXE、启动新版、写入启动握手并通过 /api/health，验证成功后显示更新成功
[ ] 新版版本号为 v$Version；项目、剧本、资产、图片/视频/音频、模型配置、媒体目录完整
[ ] 失败回滚：构造新版启动失败（例如临时签名一份指向无法启动 EXE 的清单），确认：
    自动停止新版 → 恢复旧 EXE → 恢复 SQLite 备份 → 重启旧版；界面显示已恢复到旧版本
[ ] 异常场景抽查：断网检查更新（显示失败而非“已是最新”）、下载取消（清理 .part）、
    大小/SHA-256/签名错误拒绝安装、只读目录提示手动更新、主进程未退出 60s 后停止更新
[ ] 确认发布清单 latest.json.sig 使用与客户端内置一致的 Ed25519 公钥
"@

if ($failures.Count -gt 0) {
    Write-Host ""
    Write-Host "验收失败项（$($failures.Count)）：" -ForegroundColor Red
    $failures | ForEach-Object { Write-Host "  - $_" -ForegroundColor Red }
    exit 1
}
Write-Host ""
Write-Host "自动检查全部通过；请继续完成上面的真实升级手工清单。" -ForegroundColor Green
exit 0
