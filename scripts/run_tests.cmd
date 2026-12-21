@echo off
setlocal
set "ROOT=%~dp0.."
set "PYTHON=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo Missing .venv. Follow docs\environment.md first.
  exit /b 2
)
set "PYTHONPATH=%ROOT%\src"
set "PYTHONUTF8=1"
"%PYTHON%" -m pytest %*
exit /b %ERRORLEVEL%

