@echo off
cd /d "%~dp0"
if errorlevel 1 (
  echo Unable to access the project directory.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv. See README.md for installation.
  pause
  exit /b 1
)
if not exist ".env" (
  echo Missing .env. Copy .env.example to .env and configure USER_BOT_TOKEN.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m backend.main
set "STARTUP_EXIT=%ERRORLEVEL%"
if not "%STARTUP_EXIT%"=="0" (
  echo Startup failed. Check configuration and installed dependencies.
  pause
)
exit /b %STARTUP_EXIT%
