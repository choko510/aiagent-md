<#
.SYNOPSIS
  Docker-first Setup & Lifecycle Helper for Windows 11 + WSL2 / Docker Desktop (D4-C, D5-A).
.DESCRIPTION
  Verifies WSL2, detects Docker Desktop vs WSL2 Docker Engine, displays the active Docker Context
  to prevent accidental multi-daemon deployments, verifies Linux Container Mode, and wraps
  install/start/stop/restart/status/logs/update/backup/restore safely without weakening security.
.EXAMPLE
  .\deploy\scripts\install.ps1 -Action doctor
  .\deploy\scripts\install.ps1 -Action install -Profile standard-4g
  .\deploy\scripts\install.ps1 -Action start -Profile core-2g
#>
[CmdletBinding()]
param(
    [ValidateSet("doctor", "install", "start", "stop", "restart", "status", "logs", "update", "backup", "restore")]
    [string]$Action = "doctor",

    [ValidateSet("core-2g", "standard-4g", "expanded-8g")]
    [string]$Profile = "standard-4g",

    [string]$DockerContext = "",
    [int]$Port = 8080,
    [switch]$DryRun,
    [string]$BackupFile = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ComposeDir = Join-Path $RepoRoot "deploy\compose"
$ComposeBase = Join-Path $ComposeDir "compose.yaml"
$ComposeOverlay = Join-Path $ComposeDir "compose.$Profile.yaml"

function Assert-DockerLinuxMode {
    $dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $dockerCmd) {
        throw "docker CLI not found in PATH. Install Docker Desktop (Linux Containers) or Docker Engine inside WSL2."
    }

    $ctxArgs = @()
    if ($DockerContext) {
        $ctxArgs = @("--context", $DockerContext)
    }

    $activeCtx = (& docker @ctxArgs context show).Trim()
    Write-Host "[aiagent-win] Active Docker Context: $activeCtx"

    $osType = (& docker @ctxArgs info --format "{{.OSType}}").Trim().ToLower()
    if ($osType -ne "linux") {
        throw "Docker is running in '$osType' container mode. Switch Docker Desktop to Linux Containers mode."
    }

    $composeVer = (& docker @ctxArgs compose version --short).Trim()
    Write-Host "[aiagent-win] Docker Compose: $composeVer (OSType=$osType)"

    # Detect WSL2 presence
    $wslCmd = Get-Command wsl -ErrorAction SilentlyContinue
    if ($wslCmd) {
        Write-Host "[aiagent-win] WSL2 CLI detected."
    } else {
        Write-Warning "[aiagent-win] WSL2 CLI not found; ensure Docker Desktop Linux VM is healthy."
    }
    return $ctxArgs
}

$ctxArgs = Assert-DockerLinuxMode

if ($Action -eq "doctor") {
    Write-Host "[aiagent-win] Checking localhost:$Port availability..."
    $conn = Test-NetConnection -ComputerName 127.0.0.1 -Port $Port -WarningAction SilentlyContinue
    if ($conn.TcpTestSucceeded) {
        Write-Warning "[aiagent-win] Port $Port is currently in use."
    } else {
        Write-Host "[aiagent-win] Port $Port is available."
    }
    Write-Host "[aiagent-win] Validating compose files..."
    & docker @ctxArgs compose -f $ComposeBase -f $ComposeOverlay config --quiet
    Write-Host "[aiagent-win] Platform check passed (SUPPORTED_WITH_LIMITATIONS: WSL2/Docker Desktop lacks native Linux host nftables; relies on Docker internal networks + Sentinel)."
    exit 0
}

$env:AIAGENT_PORT = "$Port"
$composeArgs = @("compose", "-f", $ComposeBase, "-f", $ComposeOverlay)

switch ($Action) {
    "install" {
        $secretsDir = Join-Path $ComposeDir "secrets"
        if (-not (Test-Path (Join-Path $secretsDir "migrate_dsn"))) {
            if ($DryRun) {
                Write-Host "[aiagent-win] [dry-run] Would initialize secrets in $secretsDir"
            } else {
                Write-Host "[aiagent-win] Initializing secrets via WSL/sh gen-secrets.sh..."
                if (Get-Command bash -ErrorAction SilentlyContinue) {
                    & bash (Join-Path $PSScriptRoot "gen-secrets.sh")
                } elseif (Get-Command wsl -ErrorAction SilentlyContinue) {
                    & wsl sh "deploy/scripts/gen-secrets.sh"
                } else {
                    throw "Neither bash nor wsl found to run gen-secrets.sh."
                }
            }
        } else {
            Write-Host "[aiagent-win] Existing secrets preserved at $secretsDir"
        }

        $egressPath = Join-Path $ComposeDir "egress.json"
        if (-not (Test-Path $egressPath)) {
            if (-not $DryRun) {
                Copy-Item (Join-Path $ComposeDir "egress.json.example") $egressPath
            }
            Write-Host "[aiagent-win] Created $egressPath"
        }

        $isoPath = Join-Path $ComposeDir "isolation.json"
        if (Test-Path $isoPath -PathType Container) {
            throw "$isoPath is a directory. Remove it before running install."
        }
        if (-not (Test-Path $isoPath) -and -not $DryRun) {
            Set-Content -Path $isoPath -Value "{}" -Encoding utf8
        }

        & docker @ctxArgs @composeArgs config --quiet
        if (-not $DryRun) {
            & docker @ctxArgs @composeArgs up -d
            Write-Host "[aiagent-win] Installed and started. Check http://127.0.0.1:$Port/readyz"
        }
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
