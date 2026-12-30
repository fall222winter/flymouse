# Setup Windows client environment and compile native .NET 4.8 WPF HUD & UIA Probe.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "[1/3] Checking Python..."
$py = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $py) { throw "Python 3.11-3.13 not found in PATH." }

if (-not (Test-Path "$root\.venv\Scripts\python.exe")) {
    Write-Host "[1/3] Creating .venv ..."
    python -m venv "$root\.venv"
}

Write-Host "[2/3] Installing client Python dependencies..."
& "$root\.venv\Scripts\python.exe" -m pip install --upgrade pip
& "$root\.venv\Scripts\python.exe" -m pip install -r "$root\requirements.txt"

Write-Host "[3/3] Compiling native FreefallHUD.exe and UiaProbe.exe via .NET 4.8 csc.exe..."
& "$root\titan\hud\build_hud.ps1"
& "$root\titan\hud\build_uia.ps1"

if (-not (Test-Path "$root\titan\freefall_titan.toml")) {
    Copy-Item "$root\titan\freefall_titan.toml.example" "$root\titan\freefall_titan.toml"
}

Write-Host "SETUP_COMPLETE: FreefallHUD.exe and UiaProbe.exe built cleanly."
Write-Host "Note: Ensure upstream 'freefall' (>=0.3.2) is installed in .venv or app/brain/python."
