@echo off
REM Creates or replaces the crawler + wiki update task to run every 3 hours.
REM Remove it with: schtasks /Delete /TN "FinanceNewsCrawler" /F
cd /d "%~dp0.."
schtasks /Create /F /SC HOURLY /MO 3 /TN "FinanceNewsCrawler" /TR "\"%~dp0run_full_update.bat\""
if errorlevel 1 (
  echo Could not create the task. Try running this file as Administrator.
  exit /b 1
)
echo Scheduled every 3 hours. Check Task Scheduler under "FinanceNewsCrawler".
