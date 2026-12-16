@echo off
REM Builds wiki pages from newly crawled articles using a local Ollama model.
REM   run_wiki_update.bat --dry-run
cd /d "%~dp0.."
".venv\Scripts\python.exe" wiki\update.py %*
