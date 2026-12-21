@echo off
setlocal
cd /d "%~dp0\.."
".venv\Scripts\python.exe" -m mediastudio.timeline_app %*
exit /b %ERRORLEVEL%
