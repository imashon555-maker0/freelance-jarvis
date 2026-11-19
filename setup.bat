@echo off
rem gigloop setup - Windows launcher. Needs nothing but Python 3.12+.
setlocal
cd /d "%~dp0"

py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul
if not errorlevel 1 goto :run_py

python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul
if not errorlevel 1 goto :run_python

echo.
echo gigloop needs Python 3.12 or newer, and it is not on this machine.
echo.
echo   1. Install it from https://www.python.org/downloads/
echo   2. Tick "Add python.exe to PATH" in the installer
echo   3. Run setup.bat again
echo.
pause
exit /b 1

:run_py
py -3 -m setup_app %*
goto :done

:run_python
python -m setup_app %*
goto :done

:done
echo.
pause
