# Build titan/hud/FreefallHUD.exe using Windows built-in 64-bit .NET Framework 4.8 csc.exe (zero external SDK).
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$wpf = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\WPF'
$fx  = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319'

if (-not (Test-Path $csc)) {
    throw "csc.exe not found at $csc"
}

$src = Join-Path $here 'FreefallHUD.cs'
$cursorPng = Join-Path $here 'cursor_2x.png'
$out = Join-Path $here 'FreefallHUD.exe'
$tmpOut = Join-Path $here 'FreefallHUD.new.exe'

$args = @(
    '/nologo',
    '/target:winexe',
    '/platform:x64',
    '/optimize+',
    '/utf8output',
    "/out:$tmpOut",
    "/r:$wpf\PresentationFramework.dll",
    "/r:$wpf\PresentationCore.dll",
    "/r:$wpf\WindowsBase.dll",
    "/r:$fx\System.Xaml.dll",
    "/r:$fx\System.Web.Extensions.dll",
    "/r:$fx\System.Windows.Forms.dll",
    "/r:$fx\System.Drawing.dll",
    "/r:$fx\System.dll",
    "/r:$fx\System.Core.dll"
)
if (Test-Path $cursorPng) {
    $args += "/resource:$cursorPng,FreefallHud.cursor_2x.png"
}
$args += $src

& $csc @args
if ($LASTEXITCODE -ne 0) {
    if (Test-Path $tmpOut) { Remove-Item $tmpOut -Force }
    throw "csc.exe failed with exit code $LASTEXITCODE"
}

Move-Item -Path $tmpOut -Destination $out -Force
$fi = Get-Item $out
$sha = (Get-FileHash -Path $out -Algorithm SHA256).Hash.ToLower()
Write-Host ("BUILD_OK: {0} ({1} bytes) SHA256={2}" -f $fi.FullName, $fi.Length, $sha)
