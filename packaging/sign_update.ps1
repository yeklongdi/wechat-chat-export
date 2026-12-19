<#
.SYNOPSIS
  为离线更新清单生成 RSA-SHA256 分离签名（仅隔离演练用测试密钥）。

.DESCRIPTION
  仅用于本地隔离演练：在 -KeyDir 生成/读取测试 RSA 密钥（不进入 Git、不用于正式发布）。
  正式发布必须使用受控的签名密钥与流程；本仓库不含任何正式私钥。
  签名对象是发布清单文件的原始字节，生成 <清单>.sig（Base64）。
  配套校验脚本：packaging\verify_update.ps1。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File packaging\sign_update.ps1 `
    -Manifest "..\_v5_work\v52\release\release-manifest-v5.2.0.json" `
    -KeyDir "..\_v5_work\v52\update_drill\keys" -CreateKey
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Manifest,
    [Parameter(Mandatory = $true)][string]$KeyDir,
    [switch]$CreateKey,
    [string]$Signature = ""
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path -LiteralPath $Manifest)) { throw "找不到发布清单：$Manifest" }
$Manifest = (Resolve-Path -LiteralPath $Manifest).Path
if (-not $Signature) { $Signature = $Manifest + ".sig" }
$KeyDir = [System.IO.Path]::GetFullPath($KeyDir)
New-Item -ItemType Directory -Force -Path $KeyDir | Out-Null
$privatePath = Join-Path $KeyDir "test-update-private.xml"
$publicPath = Join-Path $KeyDir "test-update-public.xml"

if ($CreateKey -or -not (Test-Path -LiteralPath $privatePath)) {
    $rsa = New-Object System.Security.Cryptography.RSACryptoServiceProvider 2048
    try {
        [System.IO.File]::WriteAllText($privatePath, $rsa.ToXmlString($true), (New-Object System.Text.UTF8Encoding $false))
        [System.IO.File]::WriteAllText($publicPath, $rsa.ToXmlString($false), (New-Object System.Text.UTF8Encoding $false))
    } finally {
        $rsa.Dispose()
    }
    $warning = "已生成测试 RSA-2048 密钥。仅用于本地隔离演练，不得作为正式发布信任根，不得提交 Git。"
} else {
    $warning = "使用已有测试密钥。仅用于本地隔离演练，不得作为正式发布信任根。"
}

$rsa = New-Object System.Security.Cryptography.RSACryptoServiceProvider
try {
    $rsa.FromXmlString((Get-Content -LiteralPath $privatePath -Raw -Encoding UTF8))
    $bytes = [System.IO.File]::ReadAllBytes($Manifest)
    $oid = [System.Security.Cryptography.CryptoConfig]::MapNameToOID("SHA256")
    $sig = $rsa.SignData($bytes, $oid)
} finally {
    $rsa.Dispose()
}
[System.IO.File]::WriteAllText($Signature, [Convert]::ToBase64String($sig), (New-Object System.Text.UTF8Encoding $false))

$report = [ordered]@{
    ok = $true
    manifest = (Split-Path -Leaf $Manifest)
    manifest_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $Manifest).Hash.ToLower()
    signature = (Split-Path -Leaf $Signature)
    signature_bytes = $sig.Length
    algorithm = "RSA-2048 / SHA-256 / PKCS#1 v1.5"
    public_key = $publicPath
    key_dir = $KeyDir
    warning = $warning
    note = "签名只证明持有对应私钥；信任根由校验方通过 -PublicKeyXml 显式提供。"
}
$report | ConvertTo-Json -Depth 6 | Write-Host
