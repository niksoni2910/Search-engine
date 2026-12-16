@echo off
REM Runs the crawler. Extra options are passed through, e.g.
REM   run_crawler.bat --dry-run
REM   run_crawler.bat --tiers hot,all
REM   run_crawler.bat --stats
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
  echo Run setup.bat first.
  exit /b 1
)
".venv\Scripts\python.exe" crawl.py %*
