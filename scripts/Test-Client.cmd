@echo off
setlocal
call "%~dp0Check-Environment.cmd" client-test
if errorlevel 1 exit /b 1
set "PATH=%FORGEPILOT_QT_KIT%\bin;%PATH%"
"%FORGEPILOT_CTEST%" --test-dir "%~dp0..\client\build" -C Release --no-tests=error --output-on-failure %*
exit /b %errorlevel%
