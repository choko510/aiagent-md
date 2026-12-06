[CmdletBinding()]
param(
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$WorkspaceRoot = Join-Path $RepoRoot "client-ui-rs"
$ManifestPath = Join-Path $WorkspaceRoot "Cargo.toml"
$TargetExe = Join-Path $WorkspaceRoot "target\release\client-app-desktop.exe"
$StageDir = Join-Path $WorkspaceRoot "dist\aiagent-spaces-v8-desktop-windows-x86_64"

if (-not $SkipBuild) {
    Write-Host "[package-windows] Building release binary (glow renderer)..."
    & cargo build --release -p client-app-desktop --manifest-path $ManifestPath
    if ($LASTEXITCODE -ne 0) {
        throw "cargo build --release failed with exit code $LASTEXITCODE"
    }
}

if (-not (Test-Path $TargetExe)) {
    throw "Release binary not found at $TargetExe"
}

if (Test-Path $StageDir) {
    Remove-Item -Recurse -Force $StageDir
}
New-Item -ItemType Directory -Force -Path $StageDir | Out-Null

# 1. Stage executable
$StagedExe = Join-Path $StageDir "client-app-desktop.exe"
Copy-Item -Path $TargetExe -Destination $StagedExe -Force

# 2. Stage README-EXPERIMENTAL.txt
$ReadmePath = Join-Path $StageDir "README-EXPERIMENTAL.txt"
$ReadmeContent = @"
aiagent-md / Spaces V8 — EXPERIMENTAL (Windows Native Preview)
=============================================================

Status: EXPERIMENTAL (Windows Native Preview)
Renderer: eframe 0.38.0 / egui (glow backend ONLY; wgpu excluded per Wave 0 benchmark)
Target: x86_64-pc-windows-msvc
AuthenticodeSigning: PARKED_EXTERNAL (no code-signing certificate configured)

Security & Posture:
- Strictly READ-ONLY projection client for /v1/auth/session and /v1/ui/* (HTTP/1.1 GET + bounded SSE).
- NO direct database access, NO shell/filesystem execution, NO approval/payment bypass.
- All tool approvals, mutations, and re-authentication MUST be completed in Trusted Web UI.
- Protected Trusted Shell Bar (Auth / Emergency Stop / EXPERIMENTAL badge) cannot be overridden by themes.
- Safe-Start LKG + quarantine automatically recovers to validated LKG or builtin.dark on theme error/crash.

Usage:
  client-app-desktop.exe                          # Offline deterministic sample mode
  client-app-desktop.exe --url http://127.0.0.1:8080  # Connect read-only (set AIAGENT_CLIENT_TOKEN env var)
  client-app-desktop.exe --smoke-bench            # Launch, render first frame, and exit cleanly
"@
Set-Content -Path $ReadmePath -Value $ReadmeContent -Encoding UTF8

# 3. Generate SBOM.json from cargo metadata --format-version 1
Write-Host "[package-windows] Generating SBOM.json via cargo metadata..."
$MetaJson = & cargo metadata --format-version 1 --manifest-path $ManifestPath
if ($LASTEXITCODE -ne 0) {
    throw "cargo metadata failed with exit code $LASTEXITCODE"
}
$Meta = $MetaJson | ConvertFrom-Json

$ResolveNode = $Meta.resolve.nodes | Where-Object { $_.id -like "*client-app-desktop*" } | Select-Object -First 1
$PkgList = @()
foreach ($pkg in $Meta.packages) {
    $PkgList += [ordered]@{
        name       = $pkg.name
        version    = $pkg.version
        license    = $pkg.license
        source     = $pkg.source
        id         = $pkg.id
        repository = $pkg.repository
    }
}

$Sbom = [ordered]@{
    schemaVersion       = "1.0"
    format              = "cargo-metadata-sbom"
    generatedAtUtc      = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    application         = "aiagent-spaces-v8-desktop-windows-x86_64"
    status              = "EXPERIMENTAL (Windows Native Preview)"
    target              = "x86_64-pc-windows-msvc"
    renderer            = "glow"
    authenticodeSigning = "PARKED_EXTERNAL (no code-signing certificate configured)"
    rootPackage         = "client-app-desktop"
    resolvedDepCount    = if ($ResolveNode) { $ResolveNode.dependencies.Count } else { 0 }
    packageCount        = $PkgList.Count
    packages            = $PkgList
}

$SbomPath = Join-Path $StageDir "SBOM.json"
$Sbom | ConvertTo-Json -Depth 6 | Set-Content -Path $SbomPath -Encoding UTF8

# 4. Generate SHA256SUMS.txt covering all staged artifacts
$ShaPath = Join-Path $StageDir "SHA256SUMS.txt"
$FilesToHash = @(
    "client-app-desktop.exe",
    "README-EXPERIMENTAL.txt",
    "SBOM.json"
)
$HashLines = @()
foreach ($fname in $FilesToHash) {
    $fpath = Join-Path $StageDir $fname
    $h = Get-FileHash -Path $fpath -Algorithm SHA256
    $HashLines += "$($h.Hash.ToLowerInvariant())  $fname"
}
Set-Content -Path $ShaPath -Value ($HashLines -join "`r`n") -Encoding UTF8

$ExeSizeBytes = (Get-Item $StagedExe).Length
Write-Host "[package-windows] Staged bundle: $StageDir"
Write-Host "[package-windows] Binary size: $ExeSizeBytes bytes ($([math]::Round($ExeSizeBytes / 1MB, 3)) MiB)"
Write-Host "AuthenticodeSigning: `"PARKED_EXTERNAL (no code-signing certificate configured)`""
Get-Content $ShaPath | ForEach-Object { Write-Host "  $_" }
