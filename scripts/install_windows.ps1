<#
.SYNOPSIS
    Set up Desknit on Windows for manual launching only.
.DESCRIPTION
    Checks Python 3.11+ and Edge WebView2 prerequisites, creates .venv,
    installs Desknit in editable mode, and optionally creates a manual Desktop shortcut.
    Never modifies the Windows Startup folder or registry Run keys.
#>
param(
    [switch]$Check,
    [switch]$CreateShortcut
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvDesknit = Join-Path $VenvDir "Scripts\desknit.exe"

function Test-PythonVersion {
    try {
        $verOutput = & python --version 2>&1
        if ($LASTEXITCODE -ne 0) {
            return @{ Ok = $false; Detail = "python command failed" }
        }
        & python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
        if ($LASTEXITCODE -eq 0) {
            return @{ Ok = $true; Detail = "$verOutput" }
        }
        return @{ Ok = $false; Detail = "$verOutput (Python 3.11+ required)" }
    } catch {
        return @{ Ok = $false; Detail = "python not found on PATH" }
    }
}

$pyStatus = Test-PythonVersion
$hasUv = $null -ne (Get-Command uv -ErrorAction SilentlyContinue)
$hasVenv = Test-Path $VenvPython

Write-Host "Desknit Windows environment check ($RepoRoot):"
if ($pyStatus.Ok) {
    Write-Host "  [ok] $($pyStatus.Detail)"
} else {
    Write-Host "  [missing] $($pyStatus.Detail)"
}

if ($hasUv) {
    Write-Host "  [ok] uv found"
} else {
    Write-Host "  [info] uv not found (will fall back to python -m venv .venv)"
}

if ($hasVenv) {
    Write-Host "  [ok] Existing virtualenv found: $VenvDir"
} else {
    Write-Host "  [info] Virtualenv not created yet: $VenvDir"
}

Write-Host "  [note] PyWebView on Windows requires Microsoft Edge WebView2 Runtime."
Write-Host "         (Pre-installed on Windows 11 and modern Windows 10.)"

if ($Check) {
    Write-Host ""
    Write-Host "Check complete. No files were modified."
    exit 0
}

if (-not $pyStatus.Ok) {
    Write-Error "Python 3.11+ is required before installing Desknit."
    exit 1
}

if (-not $hasVenv) {
    if ($hasUv) {
        Write-Host "Creating virtualenv with uv..."
        & uv venv $VenvDir
    } else {
        Write-Host "Creating virtualenv with python -m venv..."
        & python -m venv $VenvDir
    }
}

if ($hasUv) {
    Write-Host "Installing Desknit in editable mode with uv..."
    & uv pip install --python $VenvPython -e $RepoRoot
} else {
    Write-Host "Installing Desknit in editable mode with pip..."
    & $VenvPython -m pip install -e $RepoRoot
}

# Only create a manual Desktop shortcut when explicitly requested.
if ($CreateShortcut) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $ShortcutPath = Join-Path $DesktopDir "Desknit.lnk"
    $TargetPath = if (Test-Path $VenvDesknit) { $VenvDesknit } else { $VenvPython }
    $Arguments = if (Test-Path $VenvDesknit) { "" } else { "-m backend.main" }

    $Shell = New-Object -ComObject WScript.Shell
    $Shortcut = $Shell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $TargetPath
    $Shortcut.Arguments = $Arguments
    $Shortcut.WorkingDirectory = $RepoRoot
    $Shortcut.Description = "Desknit Local Control Center"
    $Shortcut.Save()
    Write-Host "Created manual Desktop shortcut: $ShortcutPath"
}

Write-Host ""
Write-Host "Launch Desknit manually:"
Write-Host "  .venv\Scripts\desknit.exe"
Write-Host "  # or:"
Write-Host "  .venv\Scripts\python.exe -m backend.main"
