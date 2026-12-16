@echo off
REM Downloads the latest SearXNG version and restarts it with the current settings.
REM Run this after changing searxng\core-config\settings.yml, or when engines show parsing errors.
cd /d "%~dp0.."
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
%PY% searxng\make_settings.py
if errorlevel 1 (
  echo Could not create SearXNG settings. Run setup.bat first.
  exit /b 1
)
cd /d "%~dp0..\searxng"
echo Downloading the latest SearXNG image ...
docker compose pull
if errorlevel 1 (
  echo Could not download. Is Docker Desktop running?
  exit /b 1
)
docker compose up -d --force-recreate
if errorlevel 1 exit /b 1
echo.
echo SearXNG updated and restarted. Wait about 10 seconds, then run:
echo   run_crawler.bat --check-searxng
