@echo off
REM Fetch new articles, then update wiki pages, the news index and PageIndex.
cd /d "%~dp0.."
call "%~dp0run_crawler.bat"
if errorlevel 1 exit /b 1
REM The wiki step needs Ollama. Start it if it isn't answering (for example
REM when this runs from Task Scheduler before anyone has logged in).
curl -s -o nul http://localhost:11434/api/version
if errorlevel 1 (
  echo Starting Ollama...
  start "" /B ollama serve
  timeout /t 15 /nobreak >nul
)
call "%~dp0run_wiki_update.bat"
if errorlevel 1 exit /b 1
