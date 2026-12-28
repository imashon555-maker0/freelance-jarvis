@echo off
rem gigloop update - Windows helper after you copy a new version over this folder.
rem It backs up .env, gigloop.db and data, reinstalls the package, then runs doctor.
setlocal
cd /d "%~dp0"

set "BACKUP=backup-%RANDOM%"
mkdir "%BACKUP%" >nul 2>nul
if exist ".env" copy ".env" "%BACKUP%\.env" >nul
if exist "gigloop.db" copy "gigloop.db" "%BACKUP%\gigloop.db" >nul
if exist "data" xcopy "data" "%BACKUP%\data" /E /I /Q >nul
echo Backed up your settings and data to %BACKUP%
echo.

if not exist ".venv\Scripts\python.exe" (
  echo .venv is missing. Run setup.bat first, then run update.bat again.
  echo.
  pause
  exit /b 1
)

echo Installing the new version into .venv ...
".venv\Scripts\python.exe" -m pip install -e ".[dev,app]" --quiet --disable-pip-version-check
if errorlevel 1 (
  echo pip install failed. Read the lines above.
  pause
  exit /b 1
)

echo.
echo Running the offline demo check ...
".venv\Scripts\python.exe" -m gigloop.cli demo >nul
if errorlevel 1 (
  echo The offline demo failed. Read the output of: .venv\Scripts\python.exe -m gigloop.cli demo
  pause
  exit /b 1
)

echo.
echo Running doctor ...
".venv\Scripts\python.exe" -m gigloop.cli doctor
echo.
echo Update done. Start the app with workjarvis.bat, or the bot with start_bot.bat
pause
