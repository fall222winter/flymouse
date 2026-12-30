# Build titan/hud/UiaProbe.exe using Windows built-in 64-bit .NET Framework 4.8 csc.exe (zero external SDK).
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$wpf = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\WPF'
$fx  = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319'

if (-not (Test-Path $csc)) {
    throw "csc.exe not found at $csc"
}

$src = Join-Path $here 'UiaProbe.cs'
$out = Join-Path $here 'UiaProbe.exe'
$tmpOut = Join-Path $here 'UiaProbe.new.exe'

$args = @(
    '/nologo',
    '/target:exe',
    '/platform:x64',
    '/optimize+',
    '/utf8output',
    "/out:$tmpOut",
    "/r:$wpf\UIAutomationClient.dll",
    "/r:$wpf\UIAutomationTypes.dll",
    "/r:$wpf\WindowsBase.dll",
    "/r:$fx\System.Web.Extensions.dll",
    "/r:$fx\System.dll",
    "/r:$fx\System.Core.dll",
    $src
)

& $csc @args
if ($LASTEXITCODE -ne 0) {
    if (Test-Path $tmpOut) { Remove-Item $tmpOut -Force }
    throw "csc.exe failed with exit code $LASTEXITCODE"
}

Move-Item -Path $tmpOut -Destination $out -Force
$fi = Get-Item $out
$sha = (Get-FileHash -Path $out -Algorithm SHA256).Hash.ToLower()
Write-Host ("BUILD_UIA_OK: {0} ({1} bytes) SHA256={2}" -f $fi.FullName, $fi.Length, $sha)
