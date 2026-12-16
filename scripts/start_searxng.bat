@echo off
REM Starts SearXNG in Docker (needs Docker Desktop running).
cd /d "%~dp0.."
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
%PY% searxng\make_settings.py
if errorlevel 1 (
  echo Could not create SearXNG settings. Run setup.bat first.
  exit /b 1
)
cd /d "%~dp0..\searxng"
docker compose up -d
if errorlevel 1 (
  echo Could not start SearXNG. Is Docker Desktop installed and running?
  exit /b 1
)
echo.
echo SearXNG is starting. Open http://localhost:8888 in a browser to check,
echo then run:  run_crawler.bat --check-searxng
