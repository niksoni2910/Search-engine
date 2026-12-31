@echo off
cd /d "%~dp0.."
if not exist .venv\Scripts\python.exe (echo Run setup.bat first.& exit /b 1)
.venv\Scripts\python.exe tests\test_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_wiki_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_index_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_eval_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_ask_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_replycache_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_backend_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_typewriter_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_fetch_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_web_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_guardrails_offline.py || exit /b 1
.venv\Scripts\python.exe tests\test_logs_offline.py
