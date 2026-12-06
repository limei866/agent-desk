@echo off
setlocal
cd /d "%~dp0"
where pythonw.exe >nul 2>nul
if not errorlevel 1 (
  start "" pythonw.exe -B "%~dp0web_launcher.pyw" %*
  exit /b
)
python.exe -B "%~dp0web_launcher.pyw" %*
