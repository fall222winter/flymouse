@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0titan\run_freefall_qwen4.ps1" %*
set "rc=%errorlevel%"
if not "%rc%"=="0" if not defined FREEFALL_NONINTERACTIVE pause
exit /b %rc%
