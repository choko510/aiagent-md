$ErrorActionPreference = "Stop"

$RepoClientRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoClientRoot

$TargetDir = if ($env:CARGO_TARGET_DIR) {
  $env:CARGO_TARGET_DIR
} else {
  Join-Path $RepoClientRoot "target"
}
$Profile = if ($env:AIAGENT_DEV_PACKAGE_PROFILE -eq "release") { "release" } else { "debug" }
$OutDir = if ($env:AIAGENT_DEV_PACKAGE_OUT) {
  $env:AIAGENT_DEV_PACKAGE_OUT
} else {
  Join-Path $RepoClientRoot "dist\aiagent-device-dev-unsigned"
}

if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
  throw "cargo is not installed"
}

$BuildArgs = @("build", "-p", "aiagent-device-desktop", "--locked")
if ($Profile -eq "release") {
  $BuildArgs += "--release"
}
& cargo @BuildArgs
if ($LASTEXITCODE -ne 0) {
  exit $LASTEXITCODE
}

$ExePath = Join-Path $TargetDir "$Profile\aiagent-device-desktop.exe"
if (-not (Test-Path $ExePath)) {
  throw "Built executable not found: $ExePath"
}

if (Test-Path $OutDir) {
  Remove-Item -Recurse -Force $OutDir
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

Copy-Item -Force $ExePath (Join-Path $OutDir "aiagent-device-desktop.exe")
Copy-Item -Recurse -Force (Join-Path $RepoClientRoot "app\ui") (Join-Path $OutDir "ui")

$ReadmeText = @"
aiagent Device Client — DEVELOPMENT_UNSIGNED Package
=====================================================
ビルドチャネル: DEVELOPMENT_UNSIGNED (未署名・開発評価専用)
プロファイル: $Profile

注意事項:
1. 本パッケージは開発環境検証用です。Authenticode 署名は付与されていません。
2. 公開配布・自動更新・本番環境での無監視実機操作には使用できません。
3. 実ドライバ I/O は既定 OFF であり、ローカル同意・Cloud Grant・StartPermit が揃うまで実操作は行われません。
"@
Set-Content -Encoding UTF8 -Path (Join-Path $OutDir "README-DEVELOPMENT-UNSIGNED.txt") -Value $ReadmeText

$ZipPath = "$OutDir.zip"
if (Test-Path $ZipPath) {
  Remove-Item -Force $ZipPath
}
Compress-Archive -Path (Join-Path $OutDir "*") -DestinationPath $ZipPath -Force

Write-Output "PACKAGED_DEV_UNSIGNED_DIR=$OutDir"
Write-Output "PACKAGED_DEV_UNSIGNED_ZIP=$ZipPath"
