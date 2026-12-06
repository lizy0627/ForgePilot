@echo off
call "%~dp0scripts\Invoke-Desktop.cmd" -Action Check %*
exit /b %errorlevel%
