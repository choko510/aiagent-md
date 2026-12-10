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
    foreach ($p in $procs) {
        try {
            if ($p.MainWindowHandle -ne 0) {
                $null = $p.CloseMainWindow()
            }
        } catch {
            # Process already exited or has no main window
        }
    }

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $remaining = Get-Process -Name $ProcessName -ErrorAction SilentlyContinue
        if (-not $remaining) { return }
        Start-Sleep -Milliseconds 250
    }

    $stillRunning = Get-Process -Name $ProcessName -ErrorAction SilentlyContinue
    if ($stillRunning) {
        Write-Host "[uninstall-user] $ProcessName.exe did not exit within ${TimeoutSeconds}s; terminating..."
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

# 2. Remove optional HKCU Run startup entries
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
        Write-Host "[uninstall-user] -PurgeData specified: removing binaries AND user data under $InstallDir..."
        Remove-Item -Path $InstallDir -Recurse -Force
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
    Write-Host "[uninstall-user] Binaries removed. User journal/enrollment/policy data preserved under $InstallDir."
    Write-Host "[uninstall-user] Pass -PurgeData to also remove all local user data."
}
