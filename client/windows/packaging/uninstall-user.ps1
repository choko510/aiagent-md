[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "aiagent"),
    [switch]$PurgeData
)

$ErrorActionPreference = "Stop"

# Per-user non-admin uninstaller:
# NEVER elevates to Administrator, NEVER touches HKLM, and NEVER manages Session 0 Windows Services.
if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    throw "InstallDir cannot be empty. Ensure LOCALAPPDATA is set or pass -InstallDir."
}

Write-Host "[uninstall-user] Uninstalling aiagent unified Windows client from $InstallDir..."

# 1. Gracefully stop running processes
function Stop-UserProcessGracefully {
    param(
        [string]$ProcessName,
        [int]$TimeoutSeconds = 10
    )
    $procs = Get-Process -Name $ProcessName -ErrorAction SilentlyContinue
    if (-not $procs) { return }

    Write-Host "[uninstall-user] Stopping running $ProcessName.exe gracefully..."
    $hasHeadless = $false
    foreach ($p in $procs) {
        try {
            if ($p.MainWindowHandle -ne 0) {
                $null = $p.CloseMainWindow()
            } else {
                $hasHeadless = $true
                Write-Host "[uninstall-user]   PID $($p.Id) ($ProcessName.exe) has no main window (headless/console); requesting graceful exit..."
                $taskkill = Get-Command "taskkill.exe" -ErrorAction SilentlyContinue
                if ($taskkill) {
                    & $taskkill.Source /PID $p.Id 2>$null | Out-Null
                }
            }
        } catch {
            # Process already exited
        }
    }

    $waitSeconds = if ($hasHeadless) { [Math]::Min($TimeoutSeconds, 5) } else { $TimeoutSeconds }
    $deadline = (Get-Date).AddSeconds($waitSeconds)
    while ((Get-Date) -lt $deadline) {
        $remaining = Get-Process -Name $ProcessName -ErrorAction SilentlyContinue
        if (-not $remaining) {
            Write-Host "[uninstall-user] $ProcessName.exe exited cleanly."
            return
        }
        Start-Sleep -Milliseconds 250
    }

    $stillRunning = Get-Process -Name $ProcessName -ErrorAction SilentlyContinue
    if ($stillRunning) {
        Write-Host "[uninstall-user] $ProcessName.exe did not exit within ${waitSeconds}s; terminating with Stop-Process -Force..."
        foreach ($p in $stillRunning) {
            try {
                Stop-Process -Id $p.Id -Force -ErrorAction Stop
            } catch {
                # Process may have already exited
            }
        }
        Start-Sleep -Milliseconds 300
    }
}

Stop-UserProcessGracefully -ProcessName "aiagent" -TimeoutSeconds 10
Stop-UserProcessGracefully -ProcessName "aiagent-device" -TimeoutSeconds 10

# 2. Remove optional HKCU Run startup entries (both legacy AiAgentDesktop and AiAgentDeviceService)
$RunKeyPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
if (Test-Path $RunKeyPath) {
    foreach ($valName in @("AiAgentDesktop", "AiAgentDeviceService")) {
        $existing = Get-ItemProperty -Path $RunKeyPath -Name $valName -ErrorAction SilentlyContinue
        if ($null -ne $existing) {
            Remove-ItemProperty -Path $RunKeyPath -Name $valName -ErrorAction SilentlyContinue
            Write-Host "[uninstall-user] Removed HKCU Run startup entry: $valName"
        }
    }
}

# 3. Remove per-user Start Menu shortcut
if (-not [string]::IsNullOrWhiteSpace($env:APPDATA)) {
    $ShortcutPath = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\AI Agent.lnk"
    if (Test-Path $ShortcutPath) {
        Remove-Item -Path $ShortcutPath -Force
        Write-Host "[uninstall-user] Removed Start Menu shortcut: $ShortcutPath"
    }
}

# 4. Remove binaries and package metadata (preserve user data unless -PurgeData is passed)
if ($PurgeData) {
    if (Test-Path $InstallDir) {
        # Ensure current working directory is outside $InstallDir so Windows does not hold a directory lock
        # when uninstall-user.ps1 -PurgeData is invoked from inside $InstallDir.
        $ResolvedInstall = (Resolve-Path -Path $InstallDir).Path.TrimEnd('\', '/')
        $CurrentLoc = (Get-Location).Path.TrimEnd('\', '/')
        if ($CurrentLoc.Equals($ResolvedInstall, [System.StringComparison]::OrdinalIgnoreCase) -or
            $CurrentLoc.StartsWith("$ResolvedInstall\", [System.StringComparison]::OrdinalIgnoreCase)) {
            $SafeDir = if (-not [string]::IsNullOrWhiteSpace($env:TEMP) -and (Test-Path $env:TEMP)) {
                $env:TEMP
            } else {
                Split-Path -Parent $ResolvedInstall
            }
            if (-not [string]::IsNullOrWhiteSpace($SafeDir) -and (Test-Path $SafeDir)) {
                Set-Location -Path $SafeDir
            }
        }
        Write-Host "[uninstall-user] -PurgeData specified: removing binaries AND user data under $InstallDir..."
        Remove-Item -Path $ResolvedInstall -Recurse -Force
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $LegacyMockDir = Join-Path $env:LOCALAPPDATA "aiagent-device-mock"
        if (Test-Path $LegacyMockDir) {
            $ResolvedLegacy = (Resolve-Path -Path $LegacyMockDir).Path.TrimEnd('\', '/')
            $CurrentLoc = (Get-Location).Path.TrimEnd('\', '/')
            if ($CurrentLoc.Equals($ResolvedLegacy, [System.StringComparison]::OrdinalIgnoreCase) -or
                $CurrentLoc.StartsWith("$ResolvedLegacy\", [System.StringComparison]::OrdinalIgnoreCase)) {
                $SafeDir = if (-not [string]::IsNullOrWhiteSpace($env:TEMP) -and (Test-Path $env:TEMP)) {
                    $env:TEMP
                } else {
                    Split-Path -Parent $ResolvedLegacy
                }
                if (-not [string]::IsNullOrWhiteSpace($SafeDir) -and (Test-Path $SafeDir)) {
                    Set-Location -Path $SafeDir
                }
            }
            Write-Host "[uninstall-user] -PurgeData specified: removing legacy data directory $LegacyMockDir..."
            Remove-Item -Path $ResolvedLegacy -Recurse -Force
        }
    }
    Write-Host "[uninstall-user] Complete uninstall (including user data purge) finished."
} else {
    $BinDir = Join-Path $InstallDir "bin"
    if (Test-Path $BinDir) {
        Remove-Item -Path $BinDir -Recurse -Force
        Write-Host "[uninstall-user] Removed binaries directory: $BinDir"
    }
    $MetaFiles = @(
        "manifest.json",
        "sbom.cdx.json",
        "SHA256SUMS.txt",
        "THIRD_PARTY_LICENSES.txt",
        "BUILD-METADATA.txt",
        "README-WINDOWS.txt"
    )
    foreach ($mf in $MetaFiles) {
        $p = Join-Path $InstallDir $mf
        if (Test-Path $p) {
            Remove-Item -Path $p -Force
        }
    }
    Write-Host "[uninstall-user] Binaries removed. User journal/enrollment/policy data preserved under $(Join-Path $InstallDir 'data')."
    Write-Host "[uninstall-user] Pass -PurgeData to also remove all local user data."
}
