@echo off
call "%~dp0scripts\Invoke-Desktop.cmd" -Action Configure %*
exit /b %errorlevel%
