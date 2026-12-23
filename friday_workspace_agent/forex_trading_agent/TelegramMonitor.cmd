@echo off
setlocal
cd /d "%~dp0" || exit /b 1
".venv\Scripts\python.exe" -B telegram_sync.py auto
set "result=%errorlevel%"
pause
exit /b %result%
