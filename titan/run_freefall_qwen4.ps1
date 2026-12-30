# 中文控制台入口；不接管他人的端口，也不会从 Windows 终止服务器上的无关进程。
[CmdletBinding()]
param(
    [ValidateSet('menu','dry-run','settings','probe','preview','live','background')][string]$Mode='menu',
    [ValidateRange(1024,65535)][int]$LocalPort=17861,
    [string]$Task='',
    [string]$App='',
    [ValidateRange(0,1048576)][int]$CtxSize,
    [ValidateSet('off','on','auto')][string]$Reasoning,
    [ValidateRange(-1,8192)][int]$ReasoningBudget,
    [ValidateRange(1,4096)][int]$ImageMaxTokens,
    [ValidateRange(1,200)][int]$FrontSteps
)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)
$RootDir=Split-Path -Parent $PSScriptRoot
$pyCandidates=@(
    (Join-Path $RootDir 'app\brain\python\python.exe'),
    (Join-Path $RootDir '.venv\Scripts\python.exe')
)
$py=$pyCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $py) {
    $cmdPy = Get-Command python -ErrorAction SilentlyContinue
    if ($cmdPy) { $py = $cmdPy.Source }
}
$entry=Join-Path $PSScriptRoot 'freefall_titan_client.py'
if (-not $py) { throw '未找到可用 Python（请运行 scripts\setup_windows.ps1）' }
$argv=@('-I','-B','-u','-X','utf8',$entry,'--mode',$Mode,'--port',"$LocalPort")
if ($Task) { $argv += @("--task=$Task") }
if ($App) { $argv += @("--app=$App") }
$map=@{CtxSize='ctx-size'; Reasoning='reasoning'; ReasoningBudget='reasoning-budget'; ImageMaxTokens='image-max-tokens'; FrontSteps='front-steps'}
foreach ($opt in $map.Keys) {
    if ($PSBoundParameters.ContainsKey($opt)) { $argv += "--$($map[$opt])=$($PSBoundParameters[$opt])" }
}
& $py @argv
exit $LASTEXITCODE
