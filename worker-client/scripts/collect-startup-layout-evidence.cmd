@echo off
powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0collect-startup-layout-evidence.ps1" %*
set "collector_exit=%ERRORLEVEL%"
echo.
pause
exit /b %collector_exit%
