@echo off
REM Ask questions about the saved articles: one question, or an interactive session with no question.
cd /d "%~dp0.."
".venv\Scripts\python.exe" wiki\ask.py %*
