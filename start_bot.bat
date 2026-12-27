@echo off
rem gigloop start - Windows launcher for the Telegram bot.
rem Double-click this file, or make a shortcut to it in your Startup folder.
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo.
  echo gigloop is not installed here yet. Run setup.bat first.
  echo.
  pause
  exit /b 1
)

echo Starting gigloop. Keep this window open. Press Ctrl+C to stop.
echo.
".venv\Scripts\python.exe" -m gigloop.cli serve
echo.
echo gigloop stopped.
pause
