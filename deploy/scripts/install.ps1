<#
.SYNOPSIS
  Docker-first Cold Bootstrap & Lifecycle Helper for Windows 11 + WSL2 / Docker Desktop (D4-C, D5-A, R1-03, R1-08).
.DESCRIPTION
  Verifies WSL2, detects Docker Desktop vs WSL2 Docker Engine, displays the active Docker Context
  to prevent accidental multi-daemon deployments, verifies Linux Container Mode, persists
  deployment configuration in `deploy/compose/.aiagent-deploy.json`, and runs the non-circular
  Cold Bootstrap & operator lifecycle (`doctor`, `bootstrap`, `install`, `start`, `stop`,
  `restart`, `status`, `logs`, `update`, `backup`, `restore`) without weakening security.
.EXAMPLE
  .\deploy\scripts\install.ps1 -Action doctor
  .\deploy\scripts\install.ps1 -Action install -Profile standard-4g -Port 8080
  .\deploy\scripts\install.ps1 -Action start
#>
[CmdletBinding()]
param(
    [ValidateSet("doctor", "bootstrap", "install", "start", "stop", "restart", "status", "logs", "update", "backup", "restore")]
    [string]$Action = "doctor",

    [ValidateSet("core-2g", "standard-4g", "expanded-8g")]
    [string]$Profile = "",

    [ValidateSet("docker", "kvm")]
    [string]$Mode = "",

    [string]$Project = "",
    [string]$DockerContext = "",
    [string]$ImagePrefix = "",
    [string]$Tag = "",
    [int]$Port = 0,
    [switch]$BuildLocal,
    [switch]$DryRun,
    [switch]$NoStart,
    [string]$BackupFile = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ComposeDir = Join-Path $RepoRoot "deploy\compose"
$StateFile = Join-Path $ComposeDir ".aiagent-deploy.json"

# Load persisted deployment state so lifecycle commands never drift from production/profile
$SavedState = $null
if (Test-Path $StateFile) {
    try {
        $SavedState = Get-Content -Path $StateFile -Raw -Encoding utf8 | ConvertFrom-Json
    } catch {
        Write-Warning "[aiagent-win] Could not parse $StateFile; using explicit/default parameters."
    }
}

$EffProfile = if ($Profile) { $Profile } elseif ($SavedState -and $SavedState.resourceProfile) { $SavedState.resourceProfile } else { "standard-4g" }
$EffMode = if ($Mode) { $Mode } elseif ($SavedState -and $SavedState.deploymentMode) { $SavedState.deploymentMode } else { "docker" }
$EffProject = if ($Project) { $Project } elseif ($SavedState -and $SavedState.composeProject) { $SavedState.composeProject } else { "aiagent" }
$EffContext = if ($DockerContext) { $DockerContext } elseif ($SavedState -and $SavedState.dockerContext) { $SavedState.dockerContext } else { "" }
$EffImagePrefix = if ($ImagePrefix) { $ImagePrefix } elseif ($SavedState -and $SavedState.imagePrefix) { $SavedState.imagePrefix } else { "aiagent" }
$EffTag = if ($Tag) { $Tag } elseif ($SavedState -and $SavedState.imageTag) { $SavedState.imageTag } else { "dev" }
$EffPort = if ($Port -gt 0) { $Port } elseif ($SavedState -and $SavedState.port) { [int]$SavedState.port } else { 8080 }

$ComposeBase = Join-Path $ComposeDir "compose.yaml"
$OverlayName = if ($EffMode -eq "kvm") { "compose.kvm-legacy.yaml" } else { "compose.$EffProfile.yaml" }
$ComposeOverlay = Join-Path $ComposeDir $OverlayName

function Assert-DockerLinuxMode {
    $dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $dockerCmd) {
        throw "docker CLI not found in PATH. Install Docker Desktop (Linux Containers) or Docker Engine inside WSL2."
    }

    $ctxArgs = @()
    if ($EffContext -and $EffContext -ne "default") {
        $ctxArgs = @("--context", $EffContext)
    }

    $activeCtx = (& docker @ctxArgs context show).Trim()
    Write-Host "[aiagent-win] Active Docker Context: $activeCtx"

    $osType = (& docker @ctxArgs info --format "{{.OSType}}").Trim().ToLower()
    if ($osType -ne "linux") {
        throw "Docker is running in '$osType' container mode. Switch Docker Desktop to Linux Containers mode."
    }

    $composeVer = (& docker @ctxArgs compose version --short).Trim()
    Write-Host "[aiagent-win] Docker Compose: $composeVer (OSType=$osType)"

    $wslCmd = Get-Command wsl -ErrorAction SilentlyContinue
    if ($wslCmd) {
        Write-Host "[aiagent-win] WSL2 CLI detected."
    } else {
        Write-Warning "[aiagent-win] WSL2 CLI not found; ensure Docker Desktop Linux VM is healthy."
    }
    return @{ CtxArgs = $ctxArgs; ActiveContext = $activeCtx }
}

function Invoke-AiagentOps {
    param([string[]]$OpsArgs)
    $opsScript = Join-Path $PSScriptRoot "aiagent-ops.py"
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd) { $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue }
    if (-not $pyCmd) {
        throw "Python 3 is required to run aiagent-ops Cold Bootstrap and attestation verification."
    }
    & $pyCmd.Source $opsScript @OpsArgs
    if ($LASTEXITCODE -ne 0) {
        throw "aiagent-ops failed with exit code $LASTEXITCODE"
    }
}

$dockerInfo = Assert-DockerLinuxMode
$ctxArgs = $dockerInfo.CtxArgs
$activeCtx = $dockerInfo.ActiveContext

if ($Action -eq "doctor") {
    Write-Host "[aiagent-win] Checking localhost:$EffPort availability..."
    $conn = Test-NetConnection -ComputerName 127.0.0.1 -Port $EffPort -WarningAction SilentlyContinue
    if ($conn.TcpTestSucceeded) {
        Write-Warning "[aiagent-win] Port $EffPort is currently in use."
    } else {
        Write-Host "[aiagent-win] Port $EffPort is available."
    }
    Write-Host "[aiagent-win] Validating compose files ($OverlayName)..."
    & docker @ctxArgs compose -p $EffProject -f $ComposeBase -f $ComposeOverlay config --quiet
    Write-Host "[aiagent-win] Platform check passed (SUPPORTED_WITH_LIMITATIONS: WSL2/Docker Desktop lacks native Linux host nftables; relies on Docker internal networks + Sentinel)."
    exit 0
}

$env:AIAGENT_PORT = "$EffPort"
$env:AIAGENT_IMAGE_PREFIX = "$EffImagePrefix"
$env:TAG = "$EffTag"
$env:AIAGENT_DEPLOYMENT_MODE = "$EffMode"
$env:AIAGENT_RESOURCE_PROFILE = "$EffProfile"
$composeArgs = @("compose", "-p", $EffProject, "-f", $ComposeBase, "-f", $ComposeOverlay)

switch ($Action) {
    { $_ -in @("install", "bootstrap") } {
        $secretsDir = Join-Path $ComposeDir "secrets"
        $isoPath = Join-Path $ComposeDir "isolation.json"
        if (Test-Path $isoPath -PathType Container) {
            throw "$isoPath is a directory. Remove it before running install."
        }

        if (-not $DryRun) {
            Write-Host "[aiagent-win] Ensuring secrets via upgrade-safe gen-secrets.sh (existing secrets preserved)..."
            if (Get-Command bash -ErrorAction SilentlyContinue) {
                & bash (Join-Path $PSScriptRoot "gen-secrets.sh")
            } elseif (Get-Command wsl -ErrorAction SilentlyContinue) {
                & wsl sh "deploy/scripts/gen-secrets.sh"
            } else {
                throw "Neither bash nor wsl found to run gen-secrets.sh."
            }
        } else {
            Write-Host "[aiagent-win] [dry-run] Would run upgrade-safe gen-secrets.sh for $secretsDir"
        }

        $egressPath = Join-Path $ComposeDir "egress.json"
        if (-not (Test-Path $egressPath)) {
            if (-not $DryRun) {
                Copy-Item (Join-Path $ComposeDir "egress.json.example") $egressPath
            }
            Write-Host "[aiagent-win] Created $egressPath"
        }

        # Execute non-circular Cold Bootstrap state machine (cell probe -> signed isolation.json -> DB -> control services)
        $bootArgs = @(
            "bootstrap",
            "--mode", $EffMode,
            "--resource-profile", $EffProfile,
            "--project", $EffProject,
            "--docker-context", $activeCtx,
            "--image-prefix", $EffImagePrefix,
            "--tag", $EffTag,
            "--port", "$EffPort"
        )
        if ($BuildLocal) { $bootArgs += "--build-local" }
        if ($DryRun) { $bootArgs += "--dry-run" }
        if ($NoStart) { $bootArgs += "--no-start" }
        Invoke-AiagentOps -OpsArgs $bootArgs
    }
    "start"   { & docker @ctxArgs @composeArgs up -d }
    "stop"    { & docker @ctxArgs @composeArgs stop }
    "restart" { & docker @ctxArgs @composeArgs restart }
    "status"  { & docker @ctxArgs @composeArgs ps }
    "logs"    { & docker @ctxArgs @composeArgs logs --tail=100 }
    "update"  {
        Write-Host "[aiagent-win] Pulling updated images and restarting gracefully (no unattended auto-updates)..."
        if (-not $DryRun) {
            & docker @ctxArgs @composeArgs pull
            & docker @ctxArgs @composeArgs up -d
        }
    }
    "backup"  {
        $ts = Get-Date -Format "yyyyMMdd-HHmmss"
        $out = if ($BackupFile) { $BackupFile } else { Join-Path $RepoRoot "aiagent-pg-$ts.sql" }
        Write-Host "[aiagent-win] Backing up PostgreSQL to $out..."
        if (-not $DryRun) {
            & docker @ctxArgs @composeArgs exec -T postgres pg_dump -U postgres aiagent | Out-File -Encoding utf8 $out
            Write-Host "[aiagent-win] Backup written: $out"
        }
    }
    "restore" {
        if (-not $BackupFile -or -not (Test-Path $BackupFile)) {
            throw "Specify an existing -BackupFile for restore."
        }
        Write-Host "[aiagent-win] Use 'aiagent-ops restore' for manifest-verified quarantined restore with incarnation fencing."
    }
}
