@echo off
REM Markdown report of saved articles that mention contacts.
REM   run_contacts_report.bat              today
REM   run_contacts_report.bat 2026-12-08   one day
REM   run_contacts_report.bat --all        everything
cd /d "%~dp0.."
".venv\Scripts\python.exe" wiki\contacts_report.py %*
