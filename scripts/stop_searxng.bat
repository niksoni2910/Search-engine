@echo off
REM Stops SearXNG.
cd /d "%~dp0..\searxng"
docker compose down
