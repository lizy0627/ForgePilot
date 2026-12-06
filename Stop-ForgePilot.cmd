@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Signal this installation's owner and wait for its client/backend jobs to exit.
call "%~dp0scripts\Invoke-Desktop.cmd" -Action Stop %*
exit /b %errorlevel%
