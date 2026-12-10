@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Maintain-Hook.ps1" -Rollback
pause
