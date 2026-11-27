<#
.SYNOPSIS
    生成开发者自签名代码签名证书（Authenticode / Code Signing 用途）。

.DESCRIPTION
    在内存里生成一张符合代码签名要求的证书（RSA 3072、SHA-256、KeyUsage=DigitalSignature、
    EKU=Code Signing），导出为 .pfx（含私钥，用来签名）和 .cer（含公钥，发给用户建立信任）。

    整个流程不写系统证书库，因此在 CI、受限环境里也能用；只有加 -TrustLocal 时才需要
    把 .cer 装进当前用户的证书存储。

    自签名证书的性质（务必先读 docs/发布与签名.md）：
      * 在你自己的机器上、或装了 .cer 的机器上，签名会显示「受信任的发布者」；
      * 没装 .cer 的普通用户仍然会看到「未知发布者」，Windows SmartScreen 也不会因此变成「有名气」。
        要彻底消除这类警告，必须购买 CA 签发的代码签名证书（OV/EV）。

.PARAMETER OutDir
    .pfx / .cer 的输出目录，默认 tools/release/out/certs。

.PARAMETER Name
    输出文件的基础名，默认 dev-signing。

.PARAMETER Subject
    证书主题，默认 CN=Game Voice Translator Dev, O=Game Voice Translator, C=CN。
    建议用纯 ASCII，避免个别工具对非 ASCII DN 处理异常。

.PARAMETER Years
    有效期（年），默认 3。自签名证书最长建议不超过 5 年。

.PARAMETER Password
    .pfx 的保护密码。不传则自动生成一个强随机密码并打印一次（请立即保存好）。

.PARAMETER TrustLocal
    顺手把 .cer 装进「当前用户 → 受信任的根证书颁发机构」和「受信任的发布者」。
    需要你在弹出的安全警告里点「是」；不加这个开关则只生成文件。

.PARAMETER Force
    允许覆盖已存在的同名证书文件（会作废旧签名）。

.EXAMPLE
    .\New-SigningCert.ps1

.EXAMPLE
    .\New-SigningCert.ps1 -Name gvt-2026 -Years 2 -TrustLocal
#>
[CmdletBinding()]
param(
    [string]$OutDir,
    [string]$Name = 'dev-signing',
    [string]$Subject = 'CN=Game Voice Translator Dev, O=Game Voice Translator, C=CN',
    [ValidateRange(1, 10)]
    [int]$Years = 3,
    [string]$Password,
    [switch]$TrustLocal,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'

# $PSScriptRoot 在 param() 默认值里可能还没赋值，这里再兜底一次
if (-not $PSBoundParameters.ContainsKey('OutDir') -or -not $OutDir) {
    $OutDir = Join-Path $PSScriptRoot 'out\certs'
}

function New-RandomPassword {
    param([int]$Length = 24)
    # 去掉 0/O/1/l/I 这类易混淆字符，方便手抄/贴进 CI 变量
    $alphabet = 'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%^&*-_=+'
    $bytes = New-Object byte[] $Length
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    -join ($bytes | ForEach-Object { $alphabet[$_ % $alphabet.Length] })
}

# ---- 参数与输出路径 ---------------------------------------------------------
if (-not $Password) {
    $Password = New-RandomPassword
    $passwordWasGenerated = $true
} else {
    $passwordWasGenerated = $false
}

if (-not (Test-Path -LiteralPath $OutDir)) {
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
}
$OutDir = (Resolve-Path -LiteralPath $OutDir).ProviderPath

$pfxPath = Join-Path $OutDir ("{0}.pfx" -f $Name)
$cerPath = Join-Path $OutDir ("{0}.cer" -f $Name)
$pwdPath = Join-Path $OutDir ("{0}.password.txt" -f $Name)

foreach ($p in @($pfxPath, $cerPath)) {
    if ((Test-Path -LiteralPath $p) -and -not $Force) {
        throw "已存在 $p。确认要换新证书请加 -Force（旧签名会全部作废，因为证书指纹变了）。"
    }
}

# ---- 生成证书 ---------------------------------------------------------------
Write-Host "正在生成代码签名证书：$Subject" -ForegroundColor Cyan

$rsa = [System.Security.Cryptography.RSA]::Create(3072)
try {
    $request = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new(
        $Subject,
        $rsa,
        [System.Security.Cryptography.HashAlgorithmName]::SHA256,
        [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)

    # CA=false：自签名证书不是 CA，不能拿来签别的证书
    $request.CertificateExtensions.Add(
        [System.Security.Cryptography.X509Certificates.X509BasicConstraintsExtension]::new($false, $false, 0, $true))
    # 密钥用途仅 DigitalSignature（代码签名必需，且不加 KeyEncipherment）
    $request.CertificateExtensions.Add(
        [System.Security.Cryptography.X509Certificates.X509KeyUsageExtension]::new(
            [System.Security.Cryptography.X509Certificates.X509KeyUsageFlags]::DigitalSignature, $true))
    # 扩展密钥用途 = Code Signing (1.3.6.1.5.5.7.3.3)
    $eku = [System.Security.Cryptography.OidCollection]::new()
    [void]$eku.Add([System.Security.Cryptography.Oid]::new('1.3.6.1.5.5.7.3.3'))
    $request.CertificateExtensions.Add(
        [System.Security.Cryptography.X509Certificates.X509EnhancedKeyUsageExtension]::new($eku, $false))
    # 主体密钥标识，方便工具链识别
    $request.CertificateExtensions.Add(
        [System.Security.Cryptography.X509Certificates.X509SubjectKeyIdentifierExtension]::new($request.PublicKey, $false))

    $notBefore = [DateTimeOffset]::UtcNow.AddDays(-1)
    $notAfter = [DateTimeOffset]::UtcNow.AddYears($Years)
    $cert = $request.CreateSelfSigned($notBefore, $notAfter)
} finally {
    $rsa.Dispose()
}

if (-not $cert.HasPrivateKey) {
    throw '生成的证书没有私钥，无法用于签名（这通常意味着平台的加密实现受限）。'
}

# ---- 导出 -------------------------------------------------------------------
[System.IO.File]::WriteAllBytes(
    $pfxPath,
    $cert.Export([System.Security.Cryptography.X509Certificates.X509ContentType]::Pfx, $Password))
[System.IO.File]::WriteAllBytes(
    $cerPath,
    $cert.Export([System.Security.Cryptography.X509Certificates.X509ContentType]::Cert))

if ($passwordWasGenerated) {
    # 只写在本机 out 目录（.gitignore 已排除），避免密码只存在于滚动的终端里
    [System.IO.File]::WriteAllText($pwdPath, $Password, [System.Text.UTF8Encoding]::new($false))
}

# ---- 可选：装进本机信任 -----------------------------------------------------
$trustNote = '未装进本机证书库（默认）。'
if ($TrustLocal) {
    Write-Host '正在把证书装进当前用户的信任存储（可能弹出安全警告，请点「是」）…' -ForegroundColor Cyan
    try {
        Import-Certificate -FilePath $cerPath -CertStoreLocation 'Cert:\CurrentUser\Root' | Out-Null
        Import-Certificate -FilePath $cerPath -CertStoreLocation 'Cert:\CurrentUser\TrustedPublisher' | Out-Null
        $trustNote = '已装进 当前用户\受信任的根证书颁发机构 + 受信任的发布者。'
    } catch {
        $trustNote = "自动安装失败：$($_.Exception.Message)。请手动双击 $cerPath 安装到「受信任的根证书颁发机构」。"
    }
}

# ---- 汇总 -------------------------------------------------------------------
Write-Host ''
Write-Host '证书已生成' -ForegroundColor Green
$cert | Format-List Subject, Thumbprint, NotBefore, NotAfter, HasPrivateKey

Write-Host "私钥（.pfx）：$pfxPath"
Write-Host "公钥（.cer）：$cerPath"
if ($passwordWasGenerated) {
    Write-Host "密码（只显示这一次）：$Password" -ForegroundColor Yellow
    Write-Host "密码已另存：$pwdPath（不要提交到仓库！）" -ForegroundColor Yellow
} else {
    Write-Host '密码：使用你传入的 -Password。'
}
Write-Host $trustNote
Write-Host ''
Write-Host '下一步：' -ForegroundColor Cyan
Write-Host "  .\Sign-Artifacts.ps1 -Path .\dist\*.zip -Pfx `"$pfxPath`" -PfxPassword <密码>"
Write-Host '  把 .cer 一起发给测试者（或写进 README），他们装上后才会看到「受信任的发布者」。'
Write-Host '  正式对外消除警告需要 CA 签发的证书，见 docs/发布与签名.md。'
