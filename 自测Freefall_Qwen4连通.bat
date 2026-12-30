@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0titan\run_freefall_qwen4.ps1" -Mode probe %*
set "rc=%errorlevel%"
if not defined FREEFALL_NONINTERACTIVE pause
exit /b %rc%
