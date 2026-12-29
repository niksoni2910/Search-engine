@echo off
REM Starts the Neutrino-2 server the wiki uses by default (profile rtx_5080_neutrino in config\settings.yml): FermionResearch/Neutrino-2,
REM 4.8 GB, OpenAI-compatible API at http://127.0.0.1:8000/v1 with a 131K context. The first start downloads the weights.
REM It needs a GPU of its own: stop Strata first (strata launch --stop). Stop this with Ctrl+C in its window.
REM Setup once:  python -m venv C:\Users\AI\fermion-env  and  C:\Users\AI\fermion-env\Scripts\pip install -U fermion-research
setlocal
set "FERMION=C:\Users\AI\fermion-env\Scripts\fermion.exe"
if not exist "%FERMION%" (
  echo fermion is not installed: see the setup lines at the top of this file
  exit /b 1
)
"%FERMION%" serve neutrino-2 --ctx 131k
