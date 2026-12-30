<#
.SYNOPSIS
  Download optional prebuilt release binaries or private companion assets via GitHub CLI (`gh`).
.EXAMPLE
  # Pull public prebuilt HUD/UIA binaries from this repo's latest release:
  .\scripts\fetch_release_assets.ps1 -Repo "fall222winter/flymouse" -Tag "v1.0.0" -Dest ".\titan\hud"

  # Pull your private companion bundle (private cursor/hotwords/configs) using your authenticated gh session:
  .\scripts\fetch_release_assets.ps1 -Repo "fall222winter/flymouse-private-assets" -Tag "latest" -Dest "."
#>
param(
    [Parameter(Mandatory=$true)][string]$Repo,
    [string]$Tag = "latest",
    [string]$Dest = ".\titan\hud"
)
$ErrorActionPreference = 'Stop'
if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    throw "GitHub CLI (gh) is required. Install via: winget install GitHub.cli"
}
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$args = @("release", "download")
if ($Tag -and $Tag -ne "latest") { $args += $Tag }
$args += @("-R", $Repo, "--dir", $Dest, "--clobber")
& gh @args
if ($LASTEXITCODE -ne 0) { throw "gh release download failed (rc=$LASTEXITCODE)" }

$sumFile = Join-Path $Dest "SHA256SUMS"
if (Test-Path $sumFile) {
    Write-Host "Verifying SHA256SUMS..."
    foreach ($line in Get-Content $sumFile) {
        if ($line -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
            $expected = $matches[1].ToLower()
            $target = Join-Path $Dest $matches[2].Trim()
            if (Test-Path $target) {
                $actual = (Get-FileHash $target -Algorithm SHA256).Hash.ToLower()
                if ($actual -ne $expected) { throw "SHA256 mismatch for $($matches[2]): expected $expected got $actual" }
                Write-Host "  OK: $($matches[2])"
            }
        }
    }
}
Write-Host "FETCH_ASSETS_OK -> $Dest"
