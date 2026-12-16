@echo off
REM Ask a question against the local PageIndex-style news tree.
cd /d "%~dp0.."
".venv\Scripts\python.exe" wiki\query.py %*
