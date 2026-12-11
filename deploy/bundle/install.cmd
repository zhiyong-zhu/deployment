@echo off
setlocal
title CICT Docker Desktop Deploy
chcp 65001 >nul
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  pause
) else if "%~1"=="" (
  pause
)
exit /b %RC%
