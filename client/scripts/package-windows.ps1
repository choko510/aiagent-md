[CmdletBinding()]
param(
    [switch]$SkipBuild,
    [string]$Target = "x86_64-pc-windows-msvc",
    [string]$TargetDir = $env:CARGO_TARGET_DIR,
    [string]$SigningCertPath = $env:WINDOWS_SIGNING_CERT_PATH,
    [string]$SigningCertThumbprint = $env:WINDOWS_SIGNING_CERT_THUMBPRINT
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$WorkspaceRoot = Join-Path $RepoRoot "client-ui-rs"
$ManifestPath = Join-Path $WorkspaceRoot "Cargo.toml"
$CargoLockPath = Join-Path $WorkspaceRoot "Cargo.lock"

if ([string]::IsNullOrWhiteSpace($TargetDir)) {
    $TargetDir = Join-Path $WorkspaceRoot "target"
}

$TargetExe = Join-Path $TargetDir "release\client-app-desktop.exe"
$TargetTripleExe = Join-Path $TargetDir "$Target\release\client-app-desktop.exe"

if (-not $SkipBuild) {
    Write-Host "[package-windows] Building release binary (glow renderer, target=$Target)..."
    & cargo build --release --locked -p client-app-desktop --manifest-path $ManifestPath
    if ($LASTEXITCODE -ne 0) {
        throw "cargo build --release failed with exit code $LASTEXITCODE"
    }
}

if (-not (Test-Path $TargetExe) -and (Test-Path $TargetTripleExe)) {
    $TargetExe = $TargetTripleExe
}

if (-not (Test-Path $TargetExe)) {
    throw "Release binary not found at $TargetExe (or $TargetTripleExe)"
}
if (-not (Test-Path $CargoLockPath)) {
    throw "Cargo.lock not found at $CargoLockPath"
}

# Resolve workspace version and Git SHA
Write-Host "[package-windows] Resolving version, Git SHA, and cargo metadata..."
$MetaJson = & cargo metadata --format-version 1 --locked --manifest-path $ManifestPath
if ($LASTEXITCODE -ne 0) {
    throw "cargo metadata failed with exit code $LASTEXITCODE"
}
$Meta = $MetaJson | ConvertFrom-Json
$RootPkg = $Meta.packages | Where-Object { $_.name -eq "client-app-desktop" } | Select-Object -First 1
$AppVersion = if ($RootPkg -and $RootPkg.version) { $RootPkg.version } else { "0.1.0" }

$GitShaShort = "unknown"
$GitShaFull = "unknown"
try {
    $shaShort = (& git -C $RepoRoot rev-parse --short=12 HEAD 2>$null)
    $shaFull = (& git -C $RepoRoot rev-parse HEAD 2>$null)
    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($shaShort)) {
        $GitShaShort = $shaShort.Trim()
        $GitShaFull = $shaFull.Trim()
    }
} catch {
    $GitShaShort = "unknown"
    $GitShaFull = "unknown"
}

$BuildTimestampUtc = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
$BundleName = "aiagent-spaces-v8-desktop-v$AppVersion-$GitShaShort-windows-x86_64"
$DistRoot = Join-Path $WorkspaceRoot "dist"
$StageDir = Join-Path $DistRoot $BundleName
$PortableZip = Join-Path $DistRoot "$BundleName-portable.zip"

if (Test-Path $StageDir) {
    Remove-Item -Recurse -Force $StageDir
}
New-Item -ItemType Directory -Force -Path $StageDir | Out-Null

# 1. Stage portable executable
$PortableExeName = "aiagent-desktop-v$AppVersion-$GitShaShort-portable.exe"
$StagedExe = Join-Path $StageDir $PortableExeName
Copy-Item -Path $TargetExe -Destination $StagedExe -Force

# 2. Code signing check (never spoof unsigned as signed)
$SigningStatus = "PARKED_EXTERNAL"
$SigningDetail = "No code-signing certificate configured; binary is unsigned."
$SignTool = Get-Command "signtool.exe" -ErrorAction SilentlyContinue
if ($SignTool -and (-not [string]::IsNullOrWhiteSpace($SigningCertPath) -or -not [string]::IsNullOrWhiteSpace($SigningCertThumbprint))) {
    Write-Host "[package-windows] Signing portable executable with signtool.exe..."
    if (-not [string]::IsNullOrWhiteSpace($SigningCertThumbprint)) {
        & $SignTool.Source sign /fd SHA256 /sha1 $SigningCertThumbprint /tr http://timestamp.digicert.com /td SHA256 $StagedExe
    } else {
        & $SignTool.Source sign /fd SHA256 /f $SigningCertPath /tr http://timestamp.digicert.com /td SHA256 $StagedExe
    }
    if ($LASTEXITCODE -ne 0) {
        throw "signtool.exe failed with exit code $LASTEXITCODE"
    }
    $SigningStatus = "SIGNED"
    $SigningDetail = "Authenticode SHA256 signature applied."
} else {
    Write-Host "[package-windows] SIGNING_STATUS=PARKED_EXTERNAL (no signing key configured; leaving binary unsigned)"
}

# 3. Parse Cargo.lock + cargo metadata -> CycloneDX 1.5 JSON SBOM (sbom.cdx.json)
Write-Host "[package-windows] Generating CycloneDX JSON SBOM from Cargo.lock..."
$MetaByKey = @{}
foreach ($pkg in $Meta.packages) {
    $key = "$($pkg.name)@$($pkg.version)"
    $MetaByKey[$key] = $pkg
}

$LockLines = Get-Content -Path $CargoLockPath -Encoding UTF8
$LockPackages = @()
$CurrentPkg = $null
foreach ($line in $LockLines) {
    $trimmed = $line.Trim()
    if ($trimmed -eq "[[package]]") {
        if ($null -ne $CurrentPkg) {
            $LockPackages += $CurrentPkg
        }
        $CurrentPkg = @{
            name     = ""
            version  = ""
            source   = ""
            checksum = ""
        }
        continue
    }
    if ($null -eq $CurrentPkg) { continue }
    if ($trimmed -match '^name\s*=\s*"([^"]+)"') {
        $CurrentPkg.name = $Matches[1]
    } elseif ($trimmed -match '^version\s*=\s*"([^"]+)"') {
        $CurrentPkg.version = $Matches[1]
    } elseif ($trimmed -match '^source\s*=\s*"([^"]+)"') {
        $CurrentPkg.source = $Matches[1]
    } elseif ($trimmed -match '^checksum\s*=\s*"([^"]+)"') {
        $CurrentPkg.checksum = $Matches[1]
    }
}
if ($null -ne $CurrentPkg) {
    $LockPackages += $CurrentPkg
}

$CdxComponents = @()
foreach ($lp in $LockPackages) {
    if ([string]::IsNullOrWhiteSpace($lp.name)) { continue }
    $key = "$($lp.name)@$($lp.version)"
    $metaPkg = $MetaByKey[$key]

    $comp = [ordered]@{
        type      = "library"
        "bom-ref" = "pkg:cargo/$($lp.name)@$($lp.version)"
        name      = $lp.name
        version   = $lp.version
        purl      = "pkg:cargo/$($lp.name)@$($lp.version)"
    }

    if (-not [string]::IsNullOrWhiteSpace($lp.checksum)) {
        $comp["hashes"] = @(
            [ordered]@{
                alg     = "SHA-256"
                content = $lp.checksum
            }
        )
    }
    if ($metaPkg -and -not [string]::IsNullOrWhiteSpace($metaPkg.license)) {
        $comp["licenses"] = @(
            [ordered]@{
                expression = $metaPkg.license
            }
        )
    }
    if ($metaPkg -and -not [string]::IsNullOrWhiteSpace($metaPkg.repository)) {
        $comp["externalReferences"] = @(
            [ordered]@{
                type = "vcs"
                url  = $metaPkg.repository
            }
        )
    }
    $CdxComponents += $comp
}

$SbomCdx = [ordered]@{
    bomFormat    = "CycloneDX"
    specVersion  = "1.5"
    serialNumber = "urn:uuid:$([guid]::NewGuid().ToString())"
    version      = 1
    metadata     = [ordered]@{
        timestamp = $BuildTimestampUtc
        tools     = @(
            [ordered]@{
                vendor  = "aiagent-md"
                name    = "package-windows.ps1"
                version = $AppVersion
            }
        )
        component = [ordered]@{
            type        = "application"
            "bom-ref"   = "pkg:cargo/client-app-desktop@$AppVersion"
            name        = "client-app-desktop"
            version     = $AppVersion
            description = "aiagent-md Spaces V8 Windows Native Client (Portable)"
            properties  = @(
                [ordered]@{ name = "git_sha"; value = $GitShaFull },
                [ordered]@{ name = "target"; value = $Target },
                [ordered]@{ name = "renderer"; value = "glow" },
                [ordered]@{ name = "SIGNING_STATUS"; value = $SigningStatus }
            )
        }
    }
    components   = $CdxComponents
}

$SbomPath = Join-Path $StageDir "sbom.cdx.json"
$SbomCdx | ConvertTo-Json -Depth 8 | Set-Content -Path $SbomPath -Encoding UTF8

# 4. Generate THIRD_PARTY_LICENSES.txt
Write-Host "[package-windows] Generating THIRD_PARTY_LICENSES.txt..."
$LicenseLines = @(
    "aiagent-md Spaces V8 Desktop - Third-Party Licenses",
    "===================================================",
    "Version: $AppVersion",
    "Git SHA: $GitShaFull",
    "Generated (UTC): $BuildTimestampUtc",
    "Total Resolved Packages: $($Meta.packages.Count)",
    ""
)
$SortedPkgs = $Meta.packages | Sort-Object -Property name, version
foreach ($pkg in $SortedPkgs) {
    $lic = if ([string]::IsNullOrWhiteSpace($pkg.license)) { "UNKNOWN" } else { $pkg.license }
    $repo = if ([string]::IsNullOrWhiteSpace($pkg.repository)) { "-" } else { $pkg.repository }
    $LicenseLines += "$($pkg.name) $($pkg.version) | License: $lic | Repo: $repo"
}
$LicensesPath = Join-Path $StageDir "THIRD_PARTY_LICENSES.txt"
Set-Content -Path $LicensesPath -Value ($LicenseLines -join "`r`n") -Encoding UTF8

# 5. Generate BUILD-METADATA.txt & README-WINDOWS.txt
$BuildMetaPath = Join-Path $StageDir "BUILD-METADATA.txt"
$BuildMetaContent = @"
APP_NAME=client-app-desktop
VERSION=$AppVersion
GIT_SHA=$GitShaFull
GIT_SHA_SHORT=$GitShaShort
TARGET=$Target
RENDERER=glow
BUILD_TIMESTAMP_UTC=$BuildTimestampUtc
PORTABLE_EXE=$PortableExeName
SIGNING_STATUS=$SigningStatus
SIGNING_DETAIL=$SigningDetail
SBOM_FORMAT=CycloneDX-1.5-JSON
SBOM_FILE=sbom.cdx.json
LICENSES_FILE=THIRD_PARTY_LICENSES.txt
"@
Set-Content -Path $BuildMetaPath -Value $BuildMetaContent -Encoding UTF8

$ReadmePath = Join-Path $StageDir "README-WINDOWS.txt"
$ReadmeContent = @"
aiagent-md / Spaces V8 — Windows Native Desktop (Portable)
==========================================================

Version: $AppVersion ($GitShaShort)
Target: $Target
Renderer: eframe 0.38.0 / egui (glow backend ONLY)
SIGNING_STATUS=$SigningStatus ($SigningDetail)

Security & Posture:
- Read-only projection client + explicit approval-gated Studio RPC (/v1/ui/studio/*).
- AI-proposed Space/Channel previews are read-only and NEVER persisted before explicit approval.
- Studio rollback requires explicit confirm_reauth confirmation.
- Template fallback is explicitly labeled as template-generated (no LLM spoofing).
- Safe-Start LKG + quarantine automatically recovers on theme error/crash.

Usage:
  $PortableExeName                                # Offline deterministic sample mode
  $PortableExeName --url http://127.0.0.1:8080    # Connect to Gateway (set AIAGENT_CLIENT_TOKEN)
  $PortableExeName --smoke-bench                  # Launch, render first frame, and exit cleanly
"@
Set-Content -Path $ReadmePath -Value $ReadmeContent -Encoding UTF8

# 6. Create portable .zip archive and generate SHA256SUMS.txt
if (Test-Path $PortableZip) {
    Remove-Item -Force $PortableZip
}
Compress-Archive -Path (Join-Path $StageDir "*") -DestinationPath $PortableZip -Force

$ShaPath = Join-Path $StageDir "SHA256SUMS.txt"
$FilesToHash = @(
    $PortableExeName,
    "sbom.cdx.json",
    "THIRD_PARTY_LICENSES.txt",
    "BUILD-METADATA.txt",
    "README-WINDOWS.txt"
)
$HashLines = @("# SIGNING_STATUS=$SigningStatus | VERSION=$AppVersion | GIT_SHA=$GitShaFull")
foreach ($fname in $FilesToHash) {
    $fpath = Join-Path $StageDir $fname
    $h = Get-FileHash -Path $fpath -Algorithm SHA256
    $HashLines += "$($h.Hash.ToLowerInvariant())  $fname"
}
$ZipHash = Get-FileHash -Path $PortableZip -Algorithm SHA256
$HashLines += "$($ZipHash.Hash.ToLowerInvariant())  $(Split-Path -Leaf $PortableZip)"
Set-Content -Path $ShaPath -Value ($HashLines -join "`r`n") -Encoding UTF8

$ExeSizeBytes = (Get-Item $StagedExe).Length
Write-Host "[package-windows] Staged bundle: $StageDir"
Write-Host "[package-windows] Portable zip: $PortableZip"
Write-Host "[package-windows] Binary size: $ExeSizeBytes bytes ($([math]::Round($ExeSizeBytes / 1MB, 3)) MiB)"
Write-Host "[package-windows] SIGNING_STATUS=$SigningStatus"
Get-Content $ShaPath | ForEach-Object { Write-Host "  $_" }
