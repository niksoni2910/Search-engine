@echo off
REM Stops SearXNG.
cd /d "%~dp0searxng"
docker compose down
