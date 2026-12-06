@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Source: prepare agent.venv, build Qt, then start agent/desktop.py.
rem Release: start the bundled backend. Forward -SkipBuild, -NoPause or -Config.
call "%~dp0scripts\Invoke-Desktop.cmd" -Action Start %*
exit /b %errorlevel%
