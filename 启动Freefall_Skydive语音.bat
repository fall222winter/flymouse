@echo off
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "TEMP=%ROOT%"
set "TMP=%ROOT%"
set "TMPDIR=%ROOT%"

if not exist "%ROOT%\titan\hud\FreefallHUD.exe" (
    powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\titan\hud\build_hud.ps1" >nul
    if errorlevel 1 (
        echo [FreefallHUD] Build failed. Run titan\hud\build_hud.ps1 for details.
        pause
        exit /b 1
    )
)
if not exist "%ROOT%\titan\hud\UiaProbe.exe" (
    powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\titan\hud\build_uia.ps1" >nul
)

rem Default: windowless preview + pure delegate + Qwen3-ASR 2nd-pass; pass --fast-tools to re-enable fast tools
set "MODE=%~1"
if "%MODE%"=="" set "MODE=preview"
if /i "%MODE%"=="hud-demo" (
    start "" "%ROOT%\titan\hud\FreefallHUD.exe" --demo
    exit /b 0
)

set "PYW=%ROOT%\app\brain\python\pythonw.exe"
if not exist "%PYW%" set "PYW=%ROOT%\.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=pythonw.exe"

start "" /D "%ROOT%" "%PYW%" -I -B -u -X utf8 "%ROOT%\titan\amphion_client.py" %MODE% --windowless --no-fast-tools %2 %3 %4 %5
exit /b 0
