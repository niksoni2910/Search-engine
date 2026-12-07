@echo off
REM Creates a Windows scheduled task that runs the crawler every hour.
REM Remove it again with:  schtasks /Delete /TN "FinanceNewsCrawler" /F
cd /d "%~dp0"
schtasks /Create /F /SC HOURLY /MO 1 /TN "FinanceNewsCrawler" /TR "\"%~dp0run_crawler.bat\""
if errorlevel 1 (
  echo Could not create the task. Try running this file as Administrator.
  exit /b 1
)
echo Scheduled. Check it in Task Scheduler under "FinanceNewsCrawler".
