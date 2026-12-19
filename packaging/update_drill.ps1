<#
.SYNOPSIS
  离线更新包校验演练（隔离目录，测试密钥，不安装、不联网、不触碰资料库）。

.DESCRIPTION
  对 release 目录中的发布清单与安装包/便携 ZIP 运行 packaging\verify_update.ps1，
  覆盖：未签名仅摘要接受、测试签名接受、要求签名但缺签名拒绝、篡改包/签名/清单拒绝、
  同版本或旧版本拒绝、错误公钥拒绝、清单未列出的包拒绝。
  测试 RSA 密钥只写到 -WorkDir 下，不进入 Git，不代表正式发布信任根。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File packaging\update_drill.ps1 `
    -ReleaseDir "..\_v5_work\v52\release" -Version 5.2.0 -WorkDir "..\_v5_work\v52\update_drill"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$ReleaseDir,
    [Parameter(Mandatory = $true)][string]$Version,
    [string]$CurrentVersion = "",
    [string]$WorkDir = ""
)

$ErrorActionPreference = "Stop"
$Packaging = $PSScriptRoot
$Repo = Split-Path -Parent $Packaging
if (-not $WorkDir) { $WorkDir = Join-Path (Split-Path -Parent $Repo) "_v5_work\v52\update_drill" }
$WorkDir = [System.IO.Path]::GetFullPath($WorkDir)
if (-not $CurrentVersion) {
    $parts = $Version -split '\.'
    if ($parts.Count -ge 2) { $CurrentVersion = "$($parts[0]).$([int]$parts[1] - 1).0" } else { $CurrentVersion = "0.0.0" }
}
$verifyScript = Join-Path $Packaging "verify_update.ps1"
$signScript = Join-Path $Packaging "sign_update.ps1"
$manifestPath = Join-Path $ReleaseDir "release-manifest-v$Version.json"
if (-not (Test-Path -LiteralPath $manifestPath)) { throw "找不到发布清单：$manifestPath" }
$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
$installer = $manifest.artifacts | Where-Object { $_.kind -eq "installer" } | Select-Object -First 1
$zip = $manifest.artifacts | Where-Object { $_.kind -eq "portable-zip" } | Select-Object -First 1
if (-not $installer) { throw "清单中没有 installer 产物" }
$installerPath = Join-Path $ReleaseDir $installer.file
$zipPath = if ($zip) { Join-Path $ReleaseDir $zip.file } else { "" }
if (-not (Test-Path -LiteralPath $installerPath)) { throw "找不到安装包：$installerPath" }

if ((Test-Path -LiteralPath $WorkDir) -and (Get-ChildItem -Force -LiteralPath $WorkDir)) {
    throw "演练目录非空，请指定新的 -WorkDir。"
}
New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
$manifestCopy = Join-Path $WorkDir "release-manifest-v$Version.json"
Copy-Item -LiteralPath $manifestPath -Destination $manifestCopy -Force
$casesDir = Join-Path $WorkDir "cases"
$keysDir = Join-Path $WorkDir "keys"
New-Item -ItemType Directory -Force -Path $casesDir | Out-Null

function Invoke-Verify {
    param([string]$Manifest, [string]$Package, [string]$Current, [string]$PublicKey = "",
          [string]$Signature = "", [switch]$RequireSignature, [string]$OutFile)
    $a = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $verifyScript,
           "-Manifest", $Manifest, "-Package", $Package, "-CurrentVersion", $Current, "-OutFile", $OutFile)
    if ($PublicKey) { $a += @("-PublicKeyXml", $PublicKey) }
    if ($Signature) { $a += @("-Signature", $Signature) }
    if ($RequireSignature) { $a += "-RequireSignature" }
    & powershell.exe @a | Out-Null
    return $LASTEXITCODE
}

function New-ManifestVariant {
    param([string]$Name, [scriptblock]$Mutate)
    $obj = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    & $Mutate $obj
    $path = Join-Path $casesDir ($Name + ".json")
    $obj | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $path -Encoding UTF8
    return $path
}

$cases = New-Object System.Collections.ArrayList
function Add-Case {
    param([string]$Name, [string]$ExpectedDecision, [bool]$ExpectedOk, [int]$ExitCode, [string]$OutFile)
    $report = $null
    if (Test-Path -LiteralPath $OutFile) {
        try { $report = Get-Content -LiteralPath $OutFile -Raw -Encoding UTF8 | ConvertFrom-Json } catch { }
    }
    $decision = if ($report) { [string]$report.decision } else { "" }
    $passed = [bool]($decision -eq $ExpectedDecision -and ([bool]$report.ok) -eq $ExpectedOk -and (($ExitCode -eq 0) -eq $ExpectedOk))
    [void]$cases.Add([ordered]@{
        name = $Name; expected_decision = $ExpectedDecision; expected_ok = $ExpectedOk
        actual_decision = $decision; actual_ok = if ($report) { [bool]$report.ok } else { $false }
        exit_code = $ExitCode; passed = $passed
        reasons = if ($report) { @($report.reasons) } else { @() }
        signature_state = if ($report) { [string]$report.signature_state } else { "" }
    })
    Write-Host ("  {0}: {1} (decision={2}, exit={3})" -f $Name, $(if ($passed) { "PASS" } else { "FAIL" }), $decision, $ExitCode)
}

try {
    # 1. 未签名：只核对摘要（测试构建）
    $o = Join-Path $casesDir "01_unsigned.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $installerPath -Current $CurrentVersion -OutFile $o
    Add-Case "unsigned_installer_accept" "accept_unsigned_test" $true $code $o

    if ($zipPath -and (Test-Path -LiteralPath $zipPath)) {
        $o = Join-Path $casesDir "02_unsigned_zip.json"
        $code = Invoke-Verify -Manifest $manifestCopy -Package $zipPath -Current $CurrentVersion -OutFile $o
        Add-Case "unsigned_zip_accept" "accept_unsigned_test" $true $code $o
    }

    # 2. 要求签名但未提供公钥 → 拒绝
    $o = Join-Path $casesDir "03_require_signature.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $installerPath -Current $CurrentVersion -RequireSignature -OutFile $o
    Add-Case "require_signature_without_key_reject" "reject" $false $code $o

    # 3. 测试密钥签名 → 接受
    $signOut = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $signScript -Manifest $manifestCopy -KeyDir $keysDir -CreateKey
    if ($LASTEXITCODE -ne 0) { throw "测试签名失败" }
    $sigPath = $manifestCopy + ".sig"
    $pubPath = Join-Path $keysDir "test-update-public.xml"
    $o = Join-Path $casesDir "04_signed.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $installerPath -Current $CurrentVersion -PublicKey $pubPath -OutFile $o
    Add-Case "signed_installer_accept" "accept_signed" $true $code $o

    if ($zipPath -and (Test-Path -LiteralPath $zipPath)) {
        $o = Join-Path $casesDir "05_signed_zip.json"
        $code = Invoke-Verify -Manifest $manifestCopy -Package $zipPath -Current $CurrentVersion -PublicKey $pubPath -OutFile $o
        Add-Case "signed_zip_accept" "accept_signed" $true $code $o
    }

    # 4. 篡改包 → 摘要拒绝
    $tamperDir = Join-Path $casesDir "tampered_package"
    New-Item -ItemType Directory -Force -Path $tamperDir | Out-Null
    $tamperedPkg = Join-Path $tamperDir $installer.file
    Copy-Item -LiteralPath $installerPath -Destination $tamperedPkg -Force
    $bytes = [System.IO.File]::ReadAllBytes($tamperedPkg)
    $bytes[$bytes.Length - 1] = $bytes[$bytes.Length - 1] -bxor 0xFF
    [System.IO.File]::WriteAllBytes($tamperedPkg, $bytes)
    $o = Join-Path $casesDir "06_tampered_package.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $tamperedPkg -Current $CurrentVersion -PublicKey $pubPath -OutFile $o
    Add-Case "tampered_package_reject" "reject" $false $code $o

    # 5. 篡改签名 → 签名拒绝
    $badSig = Join-Path $casesDir "bad.sig"
    $sigBytes = [Convert]::FromBase64String((Get-Content -LiteralPath $sigPath -Raw -Encoding UTF8).Trim())
    $sigBytes[$sigBytes.Length - 1] = $sigBytes[$sigBytes.Length - 1] -bxor 0xFF
    [System.IO.File]::WriteAllText($badSig, [Convert]::ToBase64String($sigBytes), (New-Object System.Text.UTF8Encoding $false))
    $o = Join-Path $casesDir "07_tampered_signature.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $installerPath -Current $CurrentVersion -PublicKey $pubPath -Signature $badSig -OutFile $o
    Add-Case "tampered_signature_reject" "reject" $false $code $o

    # 6. 错误公钥 → 签名拒绝
    $keys2 = Join-Path $WorkDir "keys2"
    $secondCopy = Join-Path $casesDir "wrong-key-manifest.json"
    Copy-Item -LiteralPath $manifestCopy -Destination $secondCopy
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $signScript -Manifest $secondCopy -KeyDir $keys2 -CreateKey | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "第二套测试签名生成失败" }
    $pub2 = Join-Path $keys2 "test-update-public.xml"
    $o = Join-Path $casesDir "08_wrong_key.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $installerPath -Current $CurrentVersion -PublicKey $pub2 -OutFile $o
    Add-Case "wrong_public_key_reject" "reject" $false $code $o

    # 7. 同版本 / 旧版本 → 拒绝
    $o = Join-Path $casesDir "09_same_version.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $installerPath -Current $Version -OutFile $o
    Add-Case "same_version_reject" "reject" $false $code $o

    $parts = $Version -split '\.'
    $newer = "$($parts[0]).$($parts[1]).$([int]$parts[2] + 1)"
    $o = Join-Path $casesDir "10_older_target.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $installerPath -Current $newer -OutFile $o
    Add-Case "older_target_reject" "reject" $false $code $o

    # 8. 篡改清单字段 → 拒绝
    $p = New-ManifestVariant -Name "bad_platform" -Mutate { param($m) $m.platform = "Linux x64" }
    $o = Join-Path $casesDir "11_bad_platform.json"
    $code = Invoke-Verify -Manifest $p -Package $installerPath -Current $CurrentVersion -OutFile $o
    Add-Case "bad_platform_reject" "reject" $false $code $o

    $p = New-ManifestVariant -Name "bad_product" -Mutate { param($m) $m.product = "其他产品" }
    $o = Join-Path $casesDir "12_bad_product.json"
    $code = Invoke-Verify -Manifest $p -Package $installerPath -Current $CurrentVersion -OutFile $o
    Add-Case "bad_product_reject" "reject" $false $code $o

    $p = New-ManifestVariant -Name "bad_version" -Mutate { param($m) $m.version = $CurrentVersion }
    $o = Join-Path $casesDir "13_bad_version.json"
    $code = Invoke-Verify -Manifest $p -Package $installerPath -Current $CurrentVersion -OutFile $o
    Add-Case "bad_version_reject" "reject" $false $code $o

    $p = New-ManifestVariant -Name "bad_sha" -Mutate { param($m) ($m.artifacts | Where-Object { $_.kind -eq "installer" } | Select-Object -First 1).sha256 = ("0" * 64) }
    $o = Join-Path $casesDir "14_bad_sha.json"
    $code = Invoke-Verify -Manifest $p -Package $installerPath -Current $CurrentVersion -OutFile $o
    Add-Case "bad_sha256_reject" "reject" $false $code $o

    # 9. 清单未列出的包 → 拒绝
    $other = Join-Path $casesDir "other.exe"
    Copy-Item -LiteralPath $installerPath -Destination $other -Force
    $o = Join-Path $casesDir "15_unlisted_package.json"
    $code = Invoke-Verify -Manifest $manifestCopy -Package $other -Current $CurrentVersion -OutFile $o
    Add-Case "unlisted_package_reject" "reject" $false $code $o
} catch {
    Write-Host ("演练异常：" + $_.Exception.Message)
    $script:drillError = $_.Exception.Message
}

$failed = @($cases | Where-Object { -not $_.passed })
$report = [ordered]@{
    schema = 1
    version = $Version
    current_version = $CurrentVersion
    release_dir = $ReleaseDir
    workdir = $WorkDir
    cases = @($cases)
    total = $cases.Count
    failed = $failed.Count
    ok = [bool]($cases.Count -gt 0 -and $failed.Count -eq 0 -and -not $script:drillError)
    error = [string]$script:drillError
    note = "测试 RSA 密钥仅用于隔离演练，不是正式发布信任根；未签名包只能核对摘要。本演练不安装更新、不联网、不修改资料库。"
}
$reportPath = Join-Path $WorkDir "update_drill.json"
$report | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $reportPath -Encoding UTF8
Write-Host ("报告：{0}" -f $reportPath)
Write-Host ("结果：ok={0}，{1}/{2} 通过" -f $report.ok, ($cases.Count - $failed.Count), $cases.Count)
if (-not $report.ok) { exit 1 }
