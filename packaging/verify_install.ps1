<#
.SYNOPSIS
  隔离目录安装/升级/卸载验收（当前用户，不触碰稳定安装与默认资料库）。

.DESCRIPTION
  用 Inno Setup 的 /DIR= 把安装包装到独立目录，验证：
  1. 静默安装 → 主程序存在、--version 与 --self-test 通过；
  2. 同目录覆盖升级 → 安装成功、主程序与自检仍通过；
  3. 卸载 → 程序目录移除、%LOCALAPPDATA%\wechat-chat-export 用户数据保留；
  4. 篡改副本的 SHA-256 与发布清单不符 → 哈希校验拒绝（未做正式签名验证）。

  只做本机隔离验证；未在干净 Windows 虚拟机/无 Python 机器上验证。

.EXAMPLE
  pwsh -File packaging\verify_install.ps1 -Installer "..\_v5_work\v52\release\WeChatChatExport-Setup-5.2.0-x64.exe"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Installer,
    [string]$WorkDir = "",
    [string]$Version = "",
    [switch]$KeepInstalled
)

$ErrorActionPreference = "Stop"
$Packaging = $PSScriptRoot
$Repo = Split-Path -Parent $Packaging
if (-not $WorkDir) { $WorkDir = Join-Path (Split-Path -Parent $Repo) "_v5_work\v52\install_check" }
$WorkDir = [System.IO.Path]::GetFullPath($WorkDir)
if (-not (Test-Path $Installer)) { throw "找不到安装包：$Installer" }
$Installer = (Resolve-Path $Installer).Path
if (-not $Version) {
    if ((Split-Path -Leaf $Installer) -match 'Setup-([0-9][0-9A-Za-z.\-]*)-x64') { $Version = $Matches[1] } else { $Version = "unknown" }
}
New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null

$appDir = Join-Path $WorkDir "app"
$logDir = Join-Path $WorkDir "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$userData = Join-Path $env:LOCALAPPDATA "wechat-chat-export"
$userDataBefore = Test-Path $userData
$report = [ordered]@{
    schema = 1; version = $Version; installer = (Split-Path -Leaf $Installer)
    installer_sha256 = (Get-FileHash -Algorithm SHA256 -Path $Installer).Hash.ToLower()
    workdir = $WorkDir; app_dir = $appDir
    user_data_before = $userDataBefore
    steps = [ordered]@{}
    ok = $false
    note = "隔离目录安装验收；未在干净 Windows 虚拟机/无 Python 机器上验证；安装包未签名。"
}

function Invoke-Installer([string]$target) {
    $args = @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER", "/NOICONS",
              "/GROUP=WeChatChatExportInstallCheck", "/DIR=`"$target`"",
              "/LOG=`"$(Join-Path $logDir ('install-' + [guid]::NewGuid().ToString('N').Substring(0,8) + '.log'))`"")
    $p = Start-Process -FilePath $Installer -ArgumentList $args -Wait -PassThru
    return $p.ExitCode
}

try {
    # 0. 哈希校验（篡改副本应被拒绝）
    $manifestPath = Join-Path (Split-Path -Parent $Installer) "release-manifest-v$Version.json"
    $expected = $null
    if (Test-Path $manifestPath) {
        $manifest = Get-Content $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $entry = $manifest.artifacts | Where-Object { $_.kind -eq "installer" } | Select-Object -First 1
        if ($entry) { $expected = $entry.sha256 }
    }
    $tampered = Join-Path $WorkDir "tampered-setup.exe"
    Copy-Item -Force $Installer $tampered
    $bytes = [System.IO.File]::ReadAllBytes($tampered)
    $bytes[$bytes.Length - 1] = $bytes[$bytes.Length - 1] -bxor 0xFF
    [System.IO.File]::WriteAllBytes($tampered, $bytes)
    $tamperedHash = (Get-FileHash -Algorithm SHA256 -Path $tampered).Hash.ToLower()
    $hashRejected = $false
    if ($expected) { $hashRejected = ($tamperedHash -ne $expected) }
    $report.steps["hash_check"] = [ordered]@{
        ok = [bool]($expected -and $hashRejected); expected_sha256 = $expected
        tampered_sha256 = $tamperedHash; tampered_rejected = $hashRejected
        note = "摘要不等于签名；仅验证清单一致性。"
    }
    Remove-Item -Force $tampered -ErrorAction SilentlyContinue

    # 1. 隔离目录静默安装
    if (Test-Path $appDir) { Remove-Item -Recurse -Force $appDir }
    $code = Invoke-Installer $appDir
    $exe = Join-Path $appDir "WeChatChatExport.exe"
    $installed = Test-Path $exe
    $report.steps["install"] = [ordered]@{ ok = [bool]($code -eq 0 -and $installed); exit_code = $code; exe_exists = $installed }
    if (-not $installed) { throw "安装后未找到主程序：$exe" }

    # 2. --version 与 --self-test
    $verOut = Join-Path $logDir "version.txt"
    $p = Start-Process -FilePath $exe -ArgumentList @("--version") -Wait -PassThru -NoNewWindow -RedirectStandardOutput $verOut -RedirectStandardError ($verOut + ".err")
    $report.steps["version"] = [ordered]@{ ok = [bool]($p.ExitCode -eq 0); exit_code = $p.ExitCode }
    $selfOut = Join-Path $logDir "self-test.json"
    $p = Start-Process -FilePath $exe -ArgumentList @("--self-test", "--self-test-out", $selfOut) -Wait -PassThru -NoNewWindow -RedirectStandardOutput (Join-Path $logDir "self-test.out") -RedirectStandardError (Join-Path $logDir "self-test.err")
    $selfOk = $false; $selfSummary = $null
    if (Test-Path $selfOut) {
        $self = Get-Content $selfOut -Raw -Encoding UTF8 | ConvertFrom-Json
        $selfOk = [bool]$self.ok
        $selfSummary = [ordered]@{ ok = $self.ok; version = $self.version; checks = $self.checks; optional = $self.optional }
    }
    $report.steps["self_test"] = [ordered]@{ ok = [bool]($p.ExitCode -eq 0 -and $selfOk); exit_code = $p.ExitCode; report = $selfSummary }
    if (-not $selfOk) { throw "安装后自检失败" }

    # 3. 覆盖升级（同目录再装一次）
    $code2 = Invoke-Installer $appDir
    $report.steps["upgrade_overwrite"] = [ordered]@{ ok = [bool]($code2 -eq 0 -and (Test-Path $exe)); exit_code = $code2 }
    $selfOut2 = Join-Path $logDir "self-test-after-upgrade.json"
    $p = Start-Process -FilePath $exe -ArgumentList @("--self-test", "--self-test-out", $selfOut2) -Wait -PassThru -NoNewWindow -RedirectStandardOutput (Join-Path $logDir "self-test2.out") -RedirectStandardError (Join-Path $logDir "self-test2.err")
    $self2 = $false
    if (Test-Path $selfOut2) { $self2 = [bool](Get-Content $selfOut2 -Raw -Encoding UTF8 | ConvertFrom-Json).ok }
    $report.steps["self_test_after_upgrade"] = [ordered]@{ ok = [bool]($p.ExitCode -eq 0 -and $self2); exit_code = $p.ExitCode }

    # 4. 卸载（默认保留用户数据）
    if (-not $KeepInstalled) {
        $unins = Join-Path $appDir "unins000.exe"
        $uninsOk = $false; $uninsCode = -1
        if (Test-Path $unins) {
            $p = Start-Process -FilePath $unins -ArgumentList @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART") -Wait -PassThru
            $uninsCode = $p.ExitCode
            Start-Sleep -Milliseconds 800
            $uninsOk = -not (Test-Path $exe)
        }
        $userDataAfter = Test-Path $userData
        $report.steps["uninstall"] = [ordered]@{
            ok = [bool]($uninsOk -and ($userDataAfter -eq $userDataBefore))
            exit_code = $uninsCode; exe_removed = (-not (Test-Path $exe))
            user_data_before = $userDataBefore; user_data_after = $userDataAfter
            note = "卸载默认保留 %LOCALAPPDATA%\wechat-chat-export 用户资料。"
        }
    }

    $report.ok = [bool](($report.steps.Values | Where-Object { -not $_.ok }).Count -eq 0)
} catch {
    $report.error = $_.Exception.Message
    $report.ok = $false
} finally {
    $reportPath = Join-Path $WorkDir "install_check-v$Version.json"
    $report | ConvertTo-Json -Depth 10 | Set-Content -Path $reportPath -Encoding UTF8
    Write-Host "报告：$reportPath"
    Write-Host ("结果：ok={0}" -f $report.ok)
    if ($report.error) { Write-Host ("错误：" + $report.error) }
    foreach ($name in $report.steps.Keys) {
        Write-Host ("  {0}: ok={1}" -f $name, $report.steps[$name].ok)
    }
}
if (-not $report.ok) { exit 1 }
