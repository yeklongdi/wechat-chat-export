<#
.SYNOPSIS
  构建 Windows x64 目录包、便携 ZIP 与当前用户安装包（v5.2 / v5.3）。

.DESCRIPTION
  1. 用 PyInstaller 按 packaging\wechat_chat_export.spec 生成目录包；
  2. 运行打包后的 --version 与 --self-test 自检；
  3. 生成便携 ZIP；
  4. 用 Inno Setup 6 生成安装包（未签名测试构建）；
  5. 生成 SHA-256 清单与版本清单。

  模型权重、FFmpeg/FFprobe、llama-cli.exe 不进入安装包；资料库与配置不进入安装包。
  构建产物默认写到仓库外的 ..\_v5_work\v52（可用 -OutDir 覆盖），不提交 Git。

.EXAMPLE
  pwsh -File packaging\build_windows.ps1 -Python "C:\...\python.exe" -ExtraPaths "C:\...\venv\Lib\site-packages"
#>
[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$Python = "",
    [string]$ExtraPaths = "",
    [string]$OutDir = "",
    [string]$Iscc = "",
    [switch]$SkipInstaller,
    [switch]$SkipZip,
    [switch]$SkipPyInstaller
)

# 注意：Windows PowerShell 5.1 在 Stop 模式下会把原生命令的 stderr 当成终止错误，
# 因此这里用 Continue，并在每次原生命令后显式检查 $LASTEXITCODE。
$ErrorActionPreference = "Continue"
$Packaging = $PSScriptRoot
$Repo = Split-Path -Parent $Packaging
$Scripts = Join-Path $Repo "scripts"

if (-not $Version) {
    $line = Select-String -Path (Join-Path $Scripts "check_env.py") -Pattern '^VERSION\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($line) { $Version = $line.Matches[0].Groups[1].Value } else { $Version = "5.3.0" }
}
if (-not $Python) {
    $Python = $env:WECHAT_BUILD_PYTHON
    if (-not $Python) { $Python = (Get-Command python -ErrorAction SilentlyContinue).Source }
}
if (-not $Python -or -not (Test-Path $Python)) { throw "找不到构建用 Python；请传 -Python 或设置 WECHAT_BUILD_PYTHON。" }
if (-not $ExtraPaths) { $ExtraPaths = $env:WECHAT_BUILD_EXTRA_PATHS }
if (-not $OutDir) { $OutDir = Join-Path (Split-Path -Parent $Repo) "_v5_work\web-$Version" }
$OutDir = [System.IO.Path]::GetFullPath($OutDir)
$DistRoot = Join-Path $OutDir "dist"
$BuildRoot = Join-Path $OutDir "build"
$ReleaseRoot = Join-Path $OutDir "release"
$DistDir = Join-Path $DistRoot "WeChatChatExport"
$Exe = Join-Path $DistDir "WeChatChatExport.exe"
$Tuple = ($Version -split '\.' | ForEach-Object { if ($_ -match '^\d+$') { $_ } else { '0' } })
while ($Tuple.Count -lt 4) { $Tuple += '0' }
$VersionTuple = ($Tuple[0..3] -join ',')
$VersionTupleDotted = ($Tuple[0..3] -join '.')

New-Item -ItemType Directory -Force -Path $DistRoot, $BuildRoot, $ReleaseRoot | Out-Null

Write-Host "== 构建 v$Version =="
Write-Host "仓库：$Repo"
Write-Host "Python：$Python"
Write-Host "输出：$OutDir"
if ($ExtraPaths) { Write-Host "附加 site-packages：$ExtraPaths" }

# 1. 版本资源文件
$template = Get-Content (Join-Path $Packaging "version_info.template.txt") -Raw -Encoding UTF8
$versionFile = Join-Path $BuildRoot "version_info.txt"
$template.Replace("@VERSION_TUPLE@", "($VersionTuple)").Replace("@VERSION@", $Version) |
    Set-Content -Path $versionFile -Encoding UTF8
Write-Host "版本资源：$versionFile"

# 2. PyInstaller
if (-not $SkipPyInstaller) {
    $env:WECHAT_BUILD_VERSION = $Version
    $env:WECHAT_BUILD_EXTRA_PATHS = $ExtraPaths
    $env:WECHAT_BUILD_VERSION_FILE = $versionFile
    if (Test-Path $DistDir) { Remove-Item -Recurse -Force $DistDir }
    & $Python -m PyInstaller --noconfirm --clean --distpath $DistRoot --workpath $BuildRoot `
        (Join-Path $Packaging "wechat_chat_export.spec") 2>&1 | ForEach-Object { Write-Host $_ }
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 构建失败（exit $LASTEXITCODE）" }
}
if (-not (Test-Path $Exe)) { throw "未找到 $Exe" }

$exeInfo = Get-Item $Exe
$distBytes = (Get-ChildItem $DistDir -Recurse -File | Measure-Object Length -Sum).Sum
$distFiles = (Get-ChildItem $DistDir -Recurse -File).Count
Write-Host ("目录包：{0:N1} MB / {1} 个文件" -f ($distBytes / 1MB), $distFiles)

# 3. 打包后自检（--version 与 --self-test）
Write-Host "== 打包自检 =="
$selfTestOut = Join-Path $ReleaseRoot "self-test-$Version.json"
$selfTestLog = Join-Path $ReleaseRoot "self-test-$Version.log"
$p = Start-Process -FilePath $Exe -ArgumentList @("--version") -Wait -PassThru -NoNewWindow
if ($p.ExitCode -ne 0) { throw "--version 退出码 $($p.ExitCode)" }
Write-Host "--version exit=0"
$p = Start-Process -FilePath $Exe -ArgumentList @("--self-test", "--self-test-out", "`"$selfTestOut`"") -Wait -PassThru -NoNewWindow `
    -RedirectStandardOutput $selfTestLog -RedirectStandardError ($selfTestLog + ".err")
if ($p.ExitCode -ne 0) {
    Write-Host (Get-Content $selfTestLog -Raw -ErrorAction SilentlyContinue)
    Write-Host (Get-Content ($selfTestLog + ".err") -Raw -ErrorAction SilentlyContinue)
    throw "--self-test 退出码 $($p.ExitCode)"
}
if (-not (Test-Path $selfTestOut)) { throw "自检未写出 $selfTestOut" }
$selfTest = Get-Content $selfTestOut -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $selfTest.ok) { throw "自检报告 ok=false：$selfTestOut" }
Write-Host ("自检通过：核心 {0} 项" -f $selfTest.checks.PSObject.Properties.Count)
Copy-Item -Path "$Repo\LICENSE","$Repo\THIRD_PARTY.md","$Packaging\THIRD_PARTY_LICENSES.txt","$Packaging\README_使用说明.txt" -Destination $DistDir -Force
Copy-Item -Path "$Repo\licenses" -Destination $DistDir -Recurse -Force
$distBytes = (Get-ChildItem $DistDir -Recurse -File | Measure-Object Length -Sum).Sum
$distFiles = (Get-ChildItem $DistDir -Recurse -File).Count

# 4. 便携 ZIP
$zipPath = Join-Path $ReleaseRoot "WeChatChatExport-Portable-$Version-x64.zip"
if (-not $SkipZip) {
    Write-Host "== 便携 ZIP =="
    if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
    $zipScript = @"
import os, sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(dst, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for root, dirs, files in os.walk(src):
        dirs.sort(); files.sort()
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, os.path.dirname(src))
            z.write(full, rel)
print('zip written', dst, os.path.getsize(dst))
"@
    & $Python -c $zipScript $DistDir $zipPath 2>&1 | ForEach-Object { Write-Host $_ }
    if ($LASTEXITCODE -ne 0) { throw "便携 ZIP 生成失败" }
}

# 5. Inno Setup 安装包
$installerPath = Join-Path $ReleaseRoot "WeChatChatExport-Setup-$Version-x64.exe"
if (-not $SkipInstaller) {
    Write-Host "== Inno Setup 安装包 =="
    if (-not $Iscc) {
        $Iscc = $env:WECHAT_BUILD_ISCC
        if (-not $Iscc) {
            $candidates = @(
                (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
                (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
                (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
            )
            $Iscc = $candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
        }
    }
    if (-not $Iscc -or -not (Test-Path $Iscc)) { throw "找不到 ISCC.exe；请安装 Inno Setup 6 或传 -Iscc。" }
    & $Iscc "/DMyAppVersion=$Version" "/DMyAppVersionTuple=$VersionTupleDotted" "/DDistDir=$DistDir" "/DOutputDir=$ReleaseRoot" `
        (Join-Path $Packaging "installer.iss") 2>&1 | ForEach-Object { Write-Host $_ }
    if ($LASTEXITCODE -ne 0) { throw "ISCC 构建失败（exit $LASTEXITCODE）" }
    if (-not (Test-Path $installerPath)) { throw "未找到安装包 $installerPath" }
}

# 6. SHA-256 与版本清单
Write-Host "== 校验清单 =="
$artifacts = @()
foreach ($path in @($installerPath, $zipPath)) {
    if (Test-Path $path) {
        $h = Get-FileHash -Algorithm SHA256 -Path $path
        $artifacts += [ordered]@{
            file = (Split-Path -Leaf $path); bytes = (Get-Item $path).Length
            sha256 = $h.Hash.ToLower(); kind = if ($path -eq $installerPath) { "installer" } else { "portable-zip" }
        }
    }
}
$exeHash = (Get-FileHash -Algorithm SHA256 -Path $Exe).Hash.ToLower()
$manifest = [ordered]@{
    schema = 1
    product = "微信聊天导出工具"
    version = $Version
    platform = "Windows x64"
    built_at = (Get-Date).ToString("yyyy-MM-ddTHH:mm:sszzz")
    builder_python = (& $Python -c "import sys; print(sys.version.split()[0])")
    pyinstaller = (& $Python -c "import PyInstaller; print(PyInstaller.__version__)" 2>$null)
    signed = $false
    signature_note = "测试构建，未做正式代码签名；未启用自动更新。"
    entry = "WeChatChatExport.exe"
    dist = [ordered]@{ dir = "WeChatChatExport"; files = $distFiles; bytes = $distBytes; exe_sha256 = $exeHash }
    artifacts = $artifacts
    bundled = @("Python 运行时", "SQLite/FTS5", "Chrome 本地管理页、阅读器和离线模板", "媒体归档")
    not_bundled = @("模型权重（faster-whisper / GGUF）", "llama-cli.exe", "FFmpeg/FFprobe", "用户资料库/配置/备份", "任何真实聊天或媒体")
    data_dirs = @("%LOCALAPPDATA%\wechat-chat-export")
    self_test = [ordered]@{ ok = $selfTest.ok; checks = $selfTest.checks; optional = $selfTest.optional }
}
$manifestPath = Join-Path $ReleaseRoot "release-manifest-v$Version.json"
$manifest | ConvertTo-Json -Depth 8 | Set-Content -Path $manifestPath -Encoding UTF8
$sums = @()
foreach ($path in @($installerPath, $zipPath, $Exe)) {
    if (Test-Path $path) {
        $sums += ("{0}  {1}" -f (Get-FileHash -Algorithm SHA256 -Path $path).Hash.ToLower(), (Split-Path -Leaf $path))
    }
}
$sums | Set-Content -Path (Join-Path $ReleaseRoot "SHA256SUMS-v$Version.txt") -Encoding UTF8

Write-Host "== 完成 =="
Write-Host "清单：$manifestPath"
foreach ($a in $artifacts) { Write-Host ("{0}  {1:N1} MB  {2}" -f $a.file, ($a.bytes / 1MB), $a.sha256) }
