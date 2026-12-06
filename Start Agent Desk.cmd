@echo off
setlocal
cd /d "%~dp0"
where pythonw.exe >nul 2>nul
if not errorlevel 1 (
  start "" pythonw.exe -B "%~dp0desktop.pyw" %*
  exit /b
)
where python.exe >nul 2>nul
if not errorlevel 1 (
  python.exe -B "%~dp0desktop.pyw" %*
  exit /b
)
echo Python 3 with Tk is required.
pause
