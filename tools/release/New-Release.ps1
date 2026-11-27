<#
.SYNOPSIS
    打一个干净的源码发布包：只挑该发布的文件 → zip → SHA256SUMS.txt →（可选）签名。

.DESCRIPTION
    为什么不用「把整个目录压缩」：本仓库里 libs/（600MB 依赖）、models/（模型缓存）、
    appdata/（运行时数据）、config.json（含 API Key）都不该进发布包。这里用白名单显式挑选，
    以后新增文件忘了加进来，最坏也只是漏发，而不会把密钥一起发出去。

    产物（默认在 dist/ 下）：
      * game-voice-translator-<版本>.zip   源码包，用户解压后先跑「安装依赖.bat」
      * SHA256SUMS.txt                     各产物的 SHA-256
      * 若给了 -Pfx：额外生成 .zip.p7s、SHA256SUMS.txt.p7s

.PARAMETER Version
    版本号，形如 0.1.0。会与 game_speech_translate.pyw 里的 APP_VERSION 比对，不一致则报错。
    加 -AllowVersionMismatch 可跳过比对。

.PARAMETER OutDir
    产物目录，默认 dist。

.PARAMETER Pfx
    .pfx 私钥；给了就顺手签名（内部调用 Sign-Artifacts.ps1）。

.PARAMETER PfxPassword
    .pfx 密码。

.EXAMPLE
    .\New-Release.ps1 -Version 0.1.0

.EXAMPLE
    .\New-Release.ps1 -Version 0.1.0 -Pfx .\out\certs\dev-signing.pfx -PfxPassword $env:PFX_PWD
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$Version,

    [string]$OutDir,
    [string]$Pfx,
    [string]$PfxPassword,
    [switch]$AllowVersionMismatch
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).ProviderPath
if (-not $OutDir) { $OutDir = Join-Path $repoRoot 'dist' }
if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Force -Path $OutDir | Out-Null }
$OutDir = (Resolve-Path -LiteralPath $OutDir).ProviderPath

# ---- 版本一致性 -------------------------------------------------------------
if ($Version -notmatch '^\d+\.\d+\.\d+([-+][0-9A-Za-z.\-]+)?$') {
    throw "版本号格式应为 0.1.0 / 1.2.3-beta.1 这类，收到：$Version"
}

$appFile = Join-Path $repoRoot 'game_speech_translate.pyw'
$appVersion = $null
if (Test-Path -LiteralPath $appFile) {
    $hit = Select-String -LiteralPath $appFile -Pattern '^APP_VERSION\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($hit) { $appVersion = $hit.Matches[0].Groups[1].Value }
}
if ($appVersion -and ($appVersion -ne $Version) -and -not $AllowVersionMismatch) {
    throw "版本不一致：发布脚本收到 $Version，但程序里 APP_VERSION=$appVersion。改程序里的常量，或加 -AllowVersionMismatch。"
}
if (-not $appVersion) {
    Write-Warning '程序里没找到 APP_VERSION 常量，发布包里的版本信息可能不一致。'
}

# ---- 白名单 -----------------------------------------------------------------
# 只发源码与小体积文档；大件（libs/models/appdata）由用户按 README 自行安装
$includeFiles = @(
    'game_speech_translate.pyw'
    '启动.bat'
    '安装依赖.bat'
    'README.md'
    'LICENSE'
    'CONTRIBUTING.md'
    'SECURITY.md'
    '使用说明.md'
    'requirements.txt'
    'config.example.json'
)
$includeDirs = @(
    'docs'
    'tools\release'
)

# 目录里的这些不带走
$excludePatterns = @(
    '*.p7s'
    '*.pfx'
    '*.cer'
    '*.password.txt'
    '*\out\*'
    '*\.tmp-test\*'
    '*__pycache__*'
    '*.pyc'
)

$stageName = "game-voice-translator-$Version"
$stageRoot = Join-Path $OutDir '.stage'
$stageDir = Join-Path $stageRoot $stageName
if (Test-Path -LiteralPath $stageRoot) { Remove-Item -LiteralPath $stageRoot -Recurse -Force }
New-Item -ItemType Directory -Force -Path $stageDir | Out-Null

function Test-Excluded {
    param([string]$RelativePath)
    foreach ($pattern in $excludePatterns) {
        if ($RelativePath -like $pattern) { return $true }
    }
    return $false
}

$copied = 0
$missing = New-Object System.Collections.Generic.List[string]

foreach ($rel in $includeFiles) {
    $src = Join-Path $repoRoot $rel
    if (-not (Test-Path -LiteralPath $src)) { $missing.Add($rel); continue }
    $dst = Join-Path $stageDir $rel
    $dstParent = Split-Path $dst -Parent
    if (-not (Test-Path -LiteralPath $dstParent)) { New-Item -ItemType Directory -Force -Path $dstParent | Out-Null }
    Copy-Item -LiteralPath $src -Destination $dst -Force
    $copied++
}

foreach ($relDir in $includeDirs) {
    $srcDir = Join-Path $repoRoot $relDir
    if (-not (Test-Path -LiteralPath $srcDir)) { $missing.Add($relDir + '\'); continue }
    $files = Get-ChildItem -LiteralPath $srcDir -Recurse -File
    foreach ($f in $files) {
        $rel = $f.FullName.Substring($repoRoot.Length).TrimStart('\')
        if (Test-Excluded $rel) { continue }
        $dst = Join-Path $stageDir $rel
        $dstParent = Split-Path $dst -Parent
        if (-not (Test-Path -LiteralPath $dstParent)) { New-Item -ItemType Directory -Force -Path $dstParent | Out-Null }
        Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
        $copied++
    }
}

if ($missing.Count -gt 0) {
    Write-Warning ("以下路径不存在，已跳过：{0}" -f ($missing -join ', '))
}
if ($copied -eq 0) { throw '白名单一个文件都没匹配到，检查 includeFiles 是否与仓库实际文件名一致。' }

# ---- 打包 -------------------------------------------------------------------
$zipName = "game-voice-translator-$Version.zip"
$zipPath = Join-Path $OutDir $zipName
if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }

# 用 ZipFile 而不是 Compress-Archive：中文文件名会更规范地带上 UTF-8 标志位
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $stageDir, $zipPath, [System.IO.Compression.CompressionLevel]::Optimal, $true)
Remove-Item -LiteralPath $stageRoot -Recurse -Force

# ---- 校验和 -----------------------------------------------------------------
$artifacts = @()
$artifacts += Get-Item -LiteralPath $zipPath
$sumsPath = Join-Path $OutDir 'SHA256SUMS.txt'
if (Test-Path -LiteralPath $sumsPath) { Remove-Item -LiteralPath $sumsPath -Force }

$lines = foreach ($a in $artifacts) {
    $hash = (Get-FileHash -LiteralPath $a.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    # 两空格是 sha256sum 的标准分隔，Coreutils/Git Bash 都能直接 -c 校验
    "{0}  {1}" -f $hash, $a.Name
}
[System.IO.File]::WriteAllLines($sumsPath, $lines, [System.Text.UTF8Encoding]::new($false))

# ---- 汇总 -------------------------------------------------------------------
Write-Host ''
Write-Host "发布包已生成（$copied 个文件）" -ForegroundColor Green
Get-Item -LiteralPath $zipPath | ForEach-Object {
    Write-Host ("  {0}  {1:N2} MB" -f $_.Name, ($_.Length / 1MB))
}
Write-Host ("  {0}  {1} 行" -f 'SHA256SUMS.txt', @($lines).Count)
Get-Content -LiteralPath $sumsPath | ForEach-Object { Write-Host "    $_" -ForegroundColor DarkGray }

# ---- 可选签名 ---------------------------------------------------------------
if ($Pfx) {
    Write-Host ''
    Write-Host '开始签名…' -ForegroundColor Cyan
    $signScript = Join-Path $PSScriptRoot 'Sign-Artifacts.ps1'
    & $signScript -Path $zipPath, $sumsPath -Pfx $Pfx -PfxPassword $PfxPassword
    if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "签名失败（退出码 $LASTEXITCODE）。" }
}

Write-Host ''
Write-Host '下一步：' -ForegroundColor Cyan
Write-Host '  1. 把 zip、SHA256SUMS.txt、.cer 一起上传到 Release；有签名时再带上 .p7s'
Write-Host '  2. 发布说明里贴校验命令（docs/发布与签名.md 有现成模板）'
Write-Host '  3. 别把 tools/release/out/ 和 .pfx 提交进仓库'
