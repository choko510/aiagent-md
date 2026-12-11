[CmdletBinding()]
param(
    [switch]$SkipBuild,
    [string]$Target = "x86_64-pc-windows-msvc",
    [string]$TargetDir = $env:CARGO_TARGET_DIR,
    [string]$OutDir = "",
    [string]$SigningCertPath = $env:WINDOWS_SIGNING_CERT_PATH,
    [string]$SigningCertThumbprint = $env:WINDOWS_SIGNING_CERT_THUMBPRINT
)

$ErrorActionPreference = "Stop"

# Unified Windows packaging entrypoint (delegates to client/windows/packaging/package-unified-windows.ps1)
$WorkspaceRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$UnifiedScript = Join-Path $WorkspaceRoot "windows\packaging\package-unified-windows.ps1"

if (-not (Test-Path $UnifiedScript)) {
    throw "Unified Windows packaging script not found at $UnifiedScript"
}

$ForwardParams = @{
    Target = $Target
}
if ($SkipBuild) {
    $ForwardParams["SkipBuild"] = $true
}
if (-not [string]::IsNullOrWhiteSpace($TargetDir)) {
    $ForwardParams["TargetDir"] = $TargetDir
}
if (-not [string]::IsNullOrWhiteSpace($OutDir)) {
    $ForwardParams["OutDir"] = $OutDir
}
if (-not [string]::IsNullOrWhiteSpace($SigningCertPath)) {
    $ForwardParams["SigningCertPath"] = $SigningCertPath
}
if (-not [string]::IsNullOrWhiteSpace($SigningCertThumbprint)) {
    $ForwardParams["SigningCertThumbprint"] = $SigningCertThumbprint
}

& $UnifiedScript @ForwardParams
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}
