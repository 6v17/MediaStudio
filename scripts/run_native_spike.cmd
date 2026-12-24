@echo off
setlocal
cd /d "%~dp0\.."
".venv\Scripts\python.exe" -m mediastudio.native_spike %*
exit /b %ERRORLEVEL%
