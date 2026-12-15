@echo off
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 (
  echo Python was not found. Install it from https://www.python.org/downloads/ and try again.
  pause
  exit /b 1
)
py -3 -m console_agent %*
if errorlevel 1 (
  echo.
  echo PC Console stopped because of an error.
  pause
)
