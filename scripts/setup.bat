@echo off
REM One-time setup: creates a Python virtual environment and installs packages.
cd /d "%~dp0.."

where py >nul 2>nul
if %errorlevel%==0 (set "PY=py -3") else (set "PY=python")

echo Creating virtual environment in .venv ...
%PY% -m venv .venv
if errorlevel 1 (
  echo Could not create the virtual environment. Is Python 3.10 or newer installed?
  exit /b 1
)

.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  echo Package install failed. Check your internet or proxy settings.
  exit /b 1
)

echo.
echo Setup done. Next steps:
echo   run_crawler.bat --check-feeds
echo   run_crawler.bat --dry-run
echo   run_crawler.bat
