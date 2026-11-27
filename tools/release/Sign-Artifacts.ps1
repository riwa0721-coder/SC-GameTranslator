<#
.SYNOPSIS
    用开发者证书给发布产物签名，或校验已有签名。

.DESCRIPTION
    两类产物、两种签名方式：
      * PE 文件（.exe/.dll/.msi/.ps1 等）→ Authenticode 签名，Windows 资源管理器
        「属性 → 数字签名」里能看到发布者。
      * 其他文件（.zip/.txt 等）→ 分离式 CMS 签名，产出同名 .p7s。分离式签名只有 1~2KB，
        校验时用原文件内容回喂即可；.pyw 这类脚本不是 PE，Authenticode 签不了它。

    有 signtool（Windows SDK）时优先用它，因为能打时间戳；没有就用 PowerShell 内置的
    Set-AuthenticodeSignature。自签名 + 无时间戳的含义：证书一过期签名就不再被接受，重签一次即可。

.PARAMETER Path
    要签的（或要校验的）文件，支持通配符。目录请先打包。

.PARAMETER Pfx
    .pfx 私钥文件路径（New-SigningCert.ps1 的产物）。校验签名者身份时也可只传它。

.PARAMETER PfxPassword
    .pfx 密码。本地临时用可明文传；CI 里从 Secret 读进变量再传。

.PARAMETER Thumbprint
    改用证书库里的证书（本机已装私钥时）。与 -Pfx 二选一。

.PARAMETER Cer
    公钥证书（.cer），校验时用来确认「签名者确实是这个发布者」。别人拿到你发布的 .cer
    后不需要私钥，用 -Cer 就能验签。

.PARAMETER Verify
    只校验，不签名。有文件校验失败时退出码为 1。

.PARAMETER TimestampUrl
    时间戳服务，默认 http://timestamp.digicert.com，仅在检测到 signtool 时生效。

.PARAMETER OutDir
    .p7s 的输出/查找目录，默认与原文件同目录。

.EXAMPLE
    .\Sign-Artifacts.ps1 -Path .\dist\*.zip,.\dist\SHA256SUMS.txt -Pfx .\out\certs\dev-signing.pfx -PfxPassword $env:PFX_PWD

.EXAMPLE
    .\Sign-Artifacts.ps1 -Path .\dist\* -Verify
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string[]]$Path,

    [string]$Pfx,
    [string]$PfxPassword,
    [string]$Thumbprint,
    [string]$Cer,

    [switch]$Verify,
    [switch]$Strict,
    [string]$TimestampUrl = 'http://timestamp.digicert.com',
    [string]$OutDir
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Security

# Authenticode 能签的类型；其余走分离式 CMS
$authenticodeExt = @('.exe', '.dll', '.sys', '.msi', '.msp', '.ocx', '.cpl', '.scr', '.msix', '.appx', '.ps1', '.psm1', '.psd1')
$sha256Oid = '2.16.840.1.101.3.4.2.1'
$signtool = Get-Command signtool.exe -ErrorAction SilentlyContinue

function Resolve-TargetFiles {
    param([string[]]$Patterns)
    $files = New-Object System.Collections.Generic.List[string]
    foreach ($p in $Patterns) {
        $hit = Get-Item -Path $p -ErrorAction SilentlyContinue
        if (-not $hit) { throw "找不到文件：$p" }
        foreach ($f in @($hit)) {
            if ($f.PSIsContainer) { throw "只接受文件，不接受目录：$($f.FullName)。请先打包再签。" }
            if (-not $files.Contains($f.FullName)) { $files.Add($f.FullName) }
        }
    }
    return $files
}

function Get-PublicCertificate {
    param([string]$Cer)
    if (-not (Test-Path -LiteralPath $Cer)) { throw "找不到 .cer：$Cer" }
    return [System.Security.Cryptography.X509Certificates.X509Certificate2]::new(
        (Resolve-Path -LiteralPath $Cer).ProviderPath)
}

function Get-SigningCertificate {
    param([string]$Pfx, [string]$PfxPassword, [string]$Thumbprint)

    if ($Pfx) {
        if (-not (Test-Path -LiteralPath $Pfx)) { throw "找不到 .pfx：$Pfx" }
        $Pfx = (Resolve-Path -LiteralPath $Pfx).ProviderPath
        # EphemeralKeySet：私钥只留在内存、不写用户配置文件；受限环境里也只有它可用
        try {
            $cert = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new(
                $Pfx, $PfxPassword, [System.Security.Cryptography.X509Certificates.X509KeyStorageFlags]::EphemeralKeySet)
        } catch {
            $cert = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new(
                $Pfx, $PfxPassword, [System.Security.Cryptography.X509Certificates.X509KeyStorageFlags]::Exportable)
        }
        if (-not $cert.HasPrivateKey) { throw "$Pfx 里没有私钥，无法签名（只有公钥的 .cer 不能签）。" }
        return $cert
    }

    if ($Thumbprint) {
        $cert = Get-ChildItem Cert:\CurrentUser\My, Cert:\LocalMachine\My -ErrorAction SilentlyContinue |
            Where-Object { $_.Thumbprint -eq $Thumbprint } | Select-Object -First 1
        if (-not $cert) { throw "证书库里找不到指纹 $Thumbprint。" }
        if (-not $cert.HasPrivateKey) { throw "指纹 $Thumbprint 的证书没有私钥。" }
        return $cert
    }

    throw '请用 -Pfx（或 -Thumbprint）指定证书。校验时也需要它，否则无法确认签名者身份。'
}

function Test-CodeSigningEku {
    param($Certificate)
    # 注意：部分 .NET 实现里 EnhancedKeyUsageList 的 Oid.Value 会是空串，只剩 FriendlyName，
    # 所以不能只按 Value 判断，这里直接扫 EKU 扩展的 DER 字节：
    #   1.3.6.1.5.5.7.3.3 编码为 06 08 2B 06 01 05 05 07 03 03
    $ext = $Certificate.Extensions | Where-Object { $_.Oid.Value -eq '2.5.29.37' } | Select-Object -First 1
    if (-not $ext) { return $false }

    $raw = $ext.RawData
    $needle = [byte[]](0x06, 0x08, 0x2B, 0x06, 0x01, 0x05, 0x05, 0x07, 0x03, 0x03)
    for ($i = 0; $i -le ($raw.Length - $needle.Length); $i++) {
        $matched = $true
        for ($j = 0; $j -lt $needle.Length; $j++) {
            if ($raw[$i + $j] -ne $needle[$j]) { $matched = $false; break }
        }
        if ($matched) { return $true }
    }
    return $false
}

function Get-PeSignatureState {
    param([string]$File)
    $sig = Get-AuthenticodeSignature -LiteralPath $File
    # 自签名证书没装进信任存储时 Status 是 UnknownError/UntrustedRoot，但签名本身是存在的，
    # 所以不能只看 Status，还要看有没有 SignerCertificate。
    return [pscustomobject]@{
        Status    = [string]$sig.Status
        Signed    = ($null -ne $sig.SignerCertificate)
        Signer    = if ($sig.SignerCertificate) { $sig.SignerCertificate.Subject } else { '' }
        Timestamp = if ($sig.TimeStamperCertificate) { $sig.TimeStamperCertificate.Subject } else { '' }
        SignerRaw = $sig.SignerCertificate
        Message   = [string]$sig.StatusMessage
    }
}

function Invoke-PeSign {
    param([string]$File, $Certificate, [string]$TimestampUrl, [string]$PfxPath, [string]$PfxPassword)

    if ($signtool -and $PfxPath) {
        $argList = @('sign', '/fd', 'sha256', '/f', $PfxPath)
        if ($PfxPassword) { $argList += @('/p', $PfxPassword) }
        if ($TimestampUrl) { $argList += @('/tr', $TimestampUrl, '/td', 'sha256') }
        $argList += $File
        & $signtool.Source @argList | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "signtool 签名失败（退出码 $LASTEXITCODE）：$File" }
        return
    }

    $result = Set-AuthenticodeSignature -LiteralPath $File -Certificate $Certificate -HashAlgorithm SHA256
    if ($null -eq $result.SignerCertificate) { throw "签名失败：$File（$($result.StatusMessage)）" }
    if ($result.Status -ne 'Valid') {
        Write-Host "        提示：$($result.Status) —— 自签名证书未进本机信任存储时属正常，签名已写入" -ForegroundColor DarkYellow
    }
}

function New-DetachedSignature {
    param([string]$File, $Certificate, [string]$OutFile)

    $content = [System.IO.File]::ReadAllBytes($File)
    $contentInfo = New-Object System.Security.Cryptography.Pkcs.ContentInfo -ArgumentList (,$content)
    $cms = New-Object System.Security.Cryptography.Pkcs.SignedCms -ArgumentList $contentInfo, $true
    $signer = New-Object System.Security.Cryptography.Pkcs.CmsSigner -ArgumentList $Certificate
    $signer.DigestAlgorithm = New-Object System.Security.Cryptography.Oid -ArgumentList $sha256Oid
    $cms.ComputeSignature($signer)
    [System.IO.File]::WriteAllBytes($OutFile, $cms.Encode())
}

function Test-DetachedSignature {
    param([string]$File, [string]$SignatureFile, $Certificate)

    if (-not (Test-Path -LiteralPath $SignatureFile)) {
        return [pscustomobject]@{ Valid = $false; Message = "缺少签名文件 $(Split-Path $SignatureFile -Leaf)" }
    }

    $content = [System.IO.File]::ReadAllBytes($File)
    $contentInfo = New-Object System.Security.Cryptography.Pkcs.ContentInfo -ArgumentList (,$content)
    $signed = New-Object System.Security.Cryptography.Pkcs.SignedCms -ArgumentList $contentInfo, $true
    $signed.Decode([System.IO.File]::ReadAllBytes($SignatureFile))

    # CheckSignature 失败会抛异常，所以包在 try 里
    try { $signed.CheckSignature($true) }
    catch { return [pscustomobject]@{ Valid = $false; Message = '签名校验失败：文件内容被改过，或签名损坏' } }

    if ($Certificate -and $signed.SignerInfos.Count -gt 0) {
        if ($signed.SignerInfos[0].Certificate.Thumbprint -ne $Certificate.Thumbprint) {
            return [pscustomobject]@{ Valid = $false; Message = '签名有效，但签名者不是指定的证书' }
        }
    }

    $signer = if ($signed.SignerInfos.Count -gt 0) { $signed.SignerInfos[0].Certificate.Subject } else { '未知' }
    return [pscustomobject]@{ Valid = $true; Message = "签名有效，签名者：$signer" }
}

# ---- 主流程 -----------------------------------------------------------------
$files = Resolve-TargetFiles -Patterns $Path

if ($Verify) {
    # 校验时只需要公钥证书（发布出来的 .cer），所以 -Cer 优先
    $cert = $null
    if ($Cer) { $cert = Get-PublicCertificate -Cer $Cer }
    elseif ($Pfx -or $Thumbprint) { $cert = Get-SigningCertificate -Pfx $Pfx -PfxPassword $PfxPassword -Thumbprint $Thumbprint }

    $failed = 0
    Write-Host "校验 $($files.Count) 个文件" -ForegroundColor Cyan
    foreach ($file in $files) {
        $ext = [System.IO.Path]::GetExtension($file).ToLowerInvariant()
        $name = Split-Path $file -Leaf

        if ($ext -eq '.p7s') {
            # 签名文件本身由「原文件 + 对应 .p7s」这一组来校验，单列出来只会自签自验
            Write-Host ("  [跳过] {0} —— 签名文件，随原文件一起校验" -f $name) -ForegroundColor DarkGray
            continue
        }

        if ($authenticodeExt -contains $ext) {
            $s = Get-PeSignatureState -File $file
            if ($s.Signed -and $cert -and $s.SignerRaw.Thumbprint -ne $cert.Thumbprint) {
                Write-Host ("  [失败] {0} —— 签名者与指定证书不一致（实际：{1}）" -f $name, $s.Signer) -ForegroundColor Red
                $failed++
            } elseif ($s.Signed -and $s.Status -eq 'Valid') {
                Write-Host ("  [通过] {0} —— 签名有效，签名者：{1}" -f $name, $s.Signer) -ForegroundColor Green
            } elseif ($s.Signed -and -not $Strict) {
                Write-Host ("  [注意] {0} —— 签名存在但信任链未建立（{1}）；装上发布者的 .cer 后即为 Valid" -f $name, $s.Status) -ForegroundColor DarkYellow
            } elseif ($s.Signed) {
                Write-Host ("  [失败] {0} —— -Strict 模式下要求完全 Valid，当前为 {1}" -f $name, $s.Status) -ForegroundColor Red
                $failed++
            } else {
                Write-Host ("  [失败] {0} —— 没有 Authenticode 签名（{1}）" -f $name, $s.Message) -ForegroundColor Red
                $failed++
            }
            continue
        }

        $sigFile = if ($OutDir) { Join-Path $OutDir ($name + '.p7s') } else { $file + '.p7s' }
        $r = Test-DetachedSignature -File $file -SignatureFile $sigFile -Certificate $cert
        if ($r.Valid) { Write-Host ("  [通过] {0} —— {1}" -f $name, $r.Message) -ForegroundColor Green }
        else { Write-Host ("  [失败] {0} —— {1}" -f $name, $r.Message) -ForegroundColor Red; $failed++ }
    }

    if ($failed -gt 0) {
        Write-Host ""
        Write-Host "$failed 个文件校验未通过。" -ForegroundColor Red
        exit 1
    }
    Write-Host ""
    Write-Host '全部通过。' -ForegroundColor Green
    exit 0
}

# ---- 签名 -------------------------------------------------------------------
$cert = Get-SigningCertificate -Pfx $Pfx -PfxPassword $PfxPassword -Thumbprint $Thumbprint
if (-not (Test-CodeSigningEku -Certificate $cert)) {
    Write-Warning '这张证书没有 Code Signing 用途（EKU），部分校验方会拒绝。建议用 New-SigningCert.ps1 重新生成。'
}

$pfxResolved = if ($Pfx) { (Resolve-Path -LiteralPath $Pfx).ProviderPath } else { $null }
$tsUrl = if ($signtool) { $TimestampUrl } else { '' }
if (-not $signtool) {
    Write-Host '未检测到 signtool：PE 签名不带时间戳（证书过期后需重签）。' -ForegroundColor DarkYellow
}

Write-Host ("用证书 {0} 给 {1} 个文件签名" -f $cert.Subject, $files.Count) -ForegroundColor Cyan
$failures = 0

foreach ($file in $files) {
    $ext = [System.IO.Path]::GetExtension($file).ToLowerInvariant()
    $name = Split-Path $file -Leaf

    if ($ext -eq '.p7s') {
        Write-Host ("  [跳过] {0} —— 签名文件不需要再签" -f $name) -ForegroundColor DarkGray
        continue
    }

    try {
        if ($authenticodeExt -contains $ext) {
            Write-Host "  [PE] $name"
            Invoke-PeSign -File $file -Certificate $cert -TimestampUrl $tsUrl -PfxPath $pfxResolved -PfxPassword $PfxPassword
            $s = Get-PeSignatureState -File $file
            Write-Host ("        → {0}，签名者：{1}" -f $s.Status, $s.Signer) -ForegroundColor Green
            continue
        }

        $outFile = if ($OutDir) {
            if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Force -Path $OutDir | Out-Null }
            Join-Path $OutDir ($name + '.p7s')
        } else { $file + '.p7s' }
        Write-Host "  [文件] $name → $(Split-Path $outFile -Leaf)"
        New-DetachedSignature -File $file -Certificate $cert -OutFile $outFile
        Write-Host '        → 已生成分离式签名（CMS/PKCS#7 + SHA-256）' -ForegroundColor Green
    } catch {
        Write-Host "        × 失败：$($_.Exception.Message)" -ForegroundColor Red
        $failures++
    }
}

Write-Host ''
if ($failures -gt 0) {
    Write-Host "$failures 个文件签名失败。" -ForegroundColor Red
    exit 1
}
Write-Host '签名完成。发布时同时提供 .p7s 与 .cer，并把校验命令写进发布说明（见 docs/发布与签名.md）。' -ForegroundColor Green
