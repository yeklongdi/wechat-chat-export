<#
.SYNOPSIS
  离线更新包校验：版本、平台、SHA-256 与（可选）分离签名。

.DESCRIPTION
  首版更新方式：用户手动选取离线更新包（安装包或便携 ZIP）与发布清单。
  本脚本只做校验，不下载、不安装、不修改资料库。
  校验项：
    1. 清单 schema / 产品 / 平台；
    2. 目标版本高于当前版本（x.y.z）；
    3. 包文件名、字节数、SHA-256 与清单一致；
    4. 若提供 -PublicKeyXml 与签名文件，则验证清单的 RSA-SHA256 分离签名。
  没有签名时只能得到 accept_unsigned_test（仅核对摘要，不能证明发布者身份）；
  正式自动更新未启用。测试密钥仅用于隔离演练，不能作为正式信任根。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File packaging\verify_update.ps1 `
    -Manifest "..\_v5_work\v52\release\release-manifest-v5.2.0.json" `
    -Package "..\_v5_work\v52\release\WeChatChatExport-Setup-5.2.0-x64.exe" `
    -CurrentVersion 5.1.0
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Manifest,
    [Parameter(Mandatory = $true)][string]$Package,
    [Parameter(Mandatory = $true)][string]$CurrentVersion,
    [string]$PublicKeyXml = "",
    [string]$Signature = "",
    [switch]$RequireSignature,
    [string]$OutFile = ""
)

$ErrorActionPreference = "Stop"
$reasons = New-Object System.Collections.ArrayList
$checks = [ordered]@{}
$signatureState = "not_checked"
$decision = "reject"
$ok = $false
$targetVersion = ""
$packageSha = ""
$packageName = ""
$signaturePath = ""

try {
    if (-not (Test-Path -LiteralPath $Manifest)) { throw "找不到发布清单：$Manifest" }
    if (-not (Test-Path -LiteralPath $Package)) { throw "找不到更新包：$Package" }
    $Manifest = (Resolve-Path -LiteralPath $Manifest).Path
    $Package = (Resolve-Path -LiteralPath $Package).Path
    $packageName = Split-Path -Leaf $Package
    $manifestObj = Get-Content -LiteralPath $Manifest -Raw -Encoding UTF8 | ConvertFrom-Json

    # 1. 清单身份
    $schemaOk = [bool]($manifestObj.schema -eq 1)
    $productOk = [bool]($manifestObj.product -eq "微信聊天导出工具")
    $platformOk = [bool]($manifestObj.platform -eq "Windows x64")
    $checks["manifest_schema"] = [ordered]@{ ok = $schemaOk; value = $manifestObj.schema }
    $checks["product"] = [ordered]@{ ok = $productOk; value = $manifestObj.product }
    $checks["platform"] = [ordered]@{ ok = $platformOk; value = $manifestObj.platform }
    if (-not $schemaOk) { [void]$reasons.Add("清单 schema 不是 1") }
    if (-not $productOk) { [void]$reasons.Add("清单产品名不匹配") }
    if (-not $platformOk) { [void]$reasons.Add("清单平台不是 Windows x64") }

    # 2. 版本必须更高
    $targetVersion = [string]$manifestObj.version
    $targetParsed = $null
    $currentParsed = $null
    $versionFormatOk = [bool]($targetVersion -match '^\d+\.\d+\.\d+$')
    $currentFormatOk = [bool]($CurrentVersion -match '^\d+\.\d+\.\d+$')
    if ($versionFormatOk) { $targetParsed = [version]$targetVersion }
    if ($currentFormatOk) { $currentParsed = [version]$CurrentVersion }
    $versionOk = [bool]($versionFormatOk -and $currentFormatOk -and $targetParsed -gt $currentParsed)
    $checks["version_newer"] = [ordered]@{
        ok = $versionOk; current = $CurrentVersion; target = $targetVersion
        note = "只接受高于当前版本的目标版本；同版本重装请直接运行安装包。"
    }
    if (-not $versionOk) { [void]$reasons.Add("目标版本 $targetVersion 不高于当前版本 $CurrentVersion，或版本号格式无效") }

    # 3. 包与清单条目一致
    $entry = $manifestObj.artifacts | Where-Object { $_.file -eq $packageName } | Select-Object -First 1
    $artifactOk = [bool]($null -ne $entry)
    $checks["artifact_listed"] = [ordered]@{ ok = $artifactOk; file = $packageName }
    if (-not $artifactOk) { [void]$reasons.Add("清单中没有名为 $packageName 的产物") }

    $sizeOk = $false
    $hashOk = $false
    $packageSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $Package).Hash.ToLower()
    $packageBytes = (Get-Item -LiteralPath $Package).Length
    if ($artifactOk) {
        $sizeOk = [bool]($packageBytes -eq [long]$entry.bytes)
        $hashOk = [bool]($packageSha -eq ([string]$entry.sha256).ToLower())
        $checks["package_size"] = [ordered]@{ ok = $sizeOk; actual = $packageBytes; expected = [long]$entry.bytes }
        $checks["package_sha256"] = [ordered]@{ ok = $hashOk; actual = $packageSha; expected = [string]$entry.sha256 }
        if (-not $sizeOk) { [void]$reasons.Add("更新包字节数与清单不一致") }
        if (-not $hashOk) { [void]$reasons.Add("更新包 SHA-256 与清单不一致（包被篡改或下载不完整）") }
    }

    # 4. 分离签名（可选）
    if ($PublicKeyXml) {
        if (-not (Test-Path -LiteralPath $PublicKeyXml)) { throw "找不到公钥文件：$PublicKeyXml" }
        if (-not $Signature) { $Signature = $Manifest + ".sig" }
        $signaturePath = $Signature
        if (-not (Test-Path -LiteralPath $Signature)) {
            $signatureState = "absent"
        } else {
            try {
                $rsa = New-Object System.Security.Cryptography.RSACryptoServiceProvider
                try {
                    $rsa.FromXmlString((Get-Content -LiteralPath $PublicKeyXml -Raw -Encoding UTF8))
                    $manifestBytes = [System.IO.File]::ReadAllBytes($Manifest)
                    $sigBytes = [Convert]::FromBase64String((Get-Content -LiteralPath $Signature -Raw -Encoding UTF8).Trim())
                    $oid = [System.Security.Cryptography.CryptoConfig]::MapNameToOID("SHA256")
                    if ($rsa.VerifyData($manifestBytes, $oid, $sigBytes)) { $signatureState = "valid" } else { $signatureState = "invalid" }
                } finally {
                    $rsa.Dispose()
                }
            } catch {
                $signatureState = "invalid"
                $checks["signature_error"] = $_.Exception.Message
            }
        }
        $checks["signature"] = [ordered]@{
            ok = [bool]($signatureState -eq "valid"); state = $signatureState
            algorithm = "RSA/SHA-256 (PKCS#1 v1.5)"; signature_file = (Split-Path -Leaf $signaturePath)
            public_key = (Split-Path -Leaf $PublicKeyXml)
        }
        if ($signatureState -eq "invalid") { [void]$reasons.Add("清单签名验证失败（清单或签名被篡改，或公钥不匹配）") }
        if ($signatureState -eq "absent" -and $RequireSignature) { [void]$reasons.Add("要求签名，但未找到签名文件") }
    } elseif ($RequireSignature) {
        $signatureState = "not_checked"
        [void]$reasons.Add("要求签名，但未提供 -PublicKeyXml")
    }

    if ($reasons.Count -gt 0) {
        $ok = $false
        $decision = "reject"
    } elseif ($signatureState -eq "valid") {
        $ok = $true
        $decision = "accept_signed"
    } else {
        $ok = $true
        $decision = "accept_unsigned_test"
    }
} catch {
    [void]$reasons.Add($_.Exception.Message)
    $ok = $false
    $decision = "reject"
}

$report = [ordered]@{
    schema = 1
    ok = $ok
    decision = $decision
    current_version = $CurrentVersion
    target_version = $targetVersion
    package = $packageName
    package_bytes = if ($packageSha) { (Get-Item -LiteralPath $Package).Length } else { 0 }
    package_sha256 = $packageSha
    signature_state = $signatureState
    signature_file = if ($signaturePath) { Split-Path -Leaf $signaturePath } else { "" }
    checks = $checks
    reasons = @($reasons)
    note = "本工具只校验，不安装、不下载、不迁移资料库。未签名包仅核对摘要（accept_unsigned_test），不能证明发布者身份；正式自动更新未启用。"
    checked_at = (Get-Date).ToString("yyyy-MM-ddTHH:mm:sszzz")
}
$json = $report | ConvertTo-Json -Depth 10
if ($OutFile) { $json | Set-Content -LiteralPath $OutFile -Encoding UTF8 }
Write-Host $json
if (-not $ok) { exit 1 }
