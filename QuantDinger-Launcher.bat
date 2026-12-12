@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0scripts\launcher\desktop.ps1" -Action menu
set "result=%ERRORLEVEL%"
pause
exit /b %result%
