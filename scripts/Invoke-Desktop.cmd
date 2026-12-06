@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "FORGEPILOT_LAUNCH_EXIT=1"
for /f "tokens=2 delims=:" %%C in ('chcp') do set "FORGEPILOT_LAUNCH_CP=%%C"
chcp 65001 >nul
title ForgePilot
rem Keep configured tool paths available to the backend, including with -SkipBuild.
rem Root entrypoints pass -Action as the first argument. Stop needs no tool settings.
set "FORGEPILOT_SOURCE_ENV_FAILED="
if /i "%~2"=="Stop" goto run
if not exist "%~dp0..\agent\desktop.py" goto run
if exist "%~dp0local-env.cmd" (
    call "%~dp0local-env.cmd"
    if errorlevel 1 set "FORGEPILOT_SOURCE_ENV_FAILED=1"
)
:run
rem Windows PowerShell must use its own modules when called from PowerShell 7.
set "PSModulePath="
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Invoke-Desktop.ps1" %*
set "FORGEPILOT_LAUNCH_EXIT=%errorlevel%"
if defined FORGEPILOT_LAUNCH_CP chcp %FORGEPILOT_LAUNCH_CP% >nul
exit /b %FORGEPILOT_LAUNCH_EXIT%
