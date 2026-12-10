@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-hook.ps1" -RestoreOriginalWeChat
set "RESULT=%ERRORLEVEL%"
pause
exit /b %RESULT%
