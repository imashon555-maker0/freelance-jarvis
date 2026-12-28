@echo off
rem WorkJarvis - Windows launcher for the desktop window.
rem Double-click this file. Closing the window stops the app and the bot it started.
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo.
  echo WorkJarvis is not installed here yet. Run setup.bat first.
  echo.
  pause
  exit /b 1
)

rem The window needs pywebview (free). Without it, the page opens in your browser.
".venv\Scripts\python.exe" -c "import webview" >nul 2>nul
if errorlevel 1 (
  echo Installing the window library ^(pywebview^) ...
  ".venv\Scripts\python.exe" -m pip install "pywebview>=5" --quiet --disable-pip-version-check
)

".venv\Scripts\python.exe" -m workjarvis
echo.
echo WorkJarvis closed.
pause
