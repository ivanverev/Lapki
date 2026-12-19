@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Follow the setup instructions in README.md first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" manage.py telegram_bot
if errorlevel 1 pause
