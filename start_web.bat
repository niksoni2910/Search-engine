@echo off
REM Opens the web page for the news archive at http://127.0.0.1:8765 (this PC only). Ctrl+C in this window stops it.
REM Browsing works on its own; asking questions needs the model server: run start_neutrino.bat first.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (echo Run scripts\setup.bat first.& exit /b 1)
".venv\Scripts\python.exe" web\server.py %*
