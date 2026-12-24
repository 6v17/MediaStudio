@echo off
setlocal
set "ROOT=%~dp0.."
set "PYTHON=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo Missing .venv. Follow docs\environment.md to create the Python 3.11 or 3.12 x64 environment.
  exit /b 2
)
set "PYTHONPATH=%ROOT%\src"
set "PYTHONUTF8=1"
"%PYTHON%" -m mediastudio %*
exit /b %ERRORLEVEL%

