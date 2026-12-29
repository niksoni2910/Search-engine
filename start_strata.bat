@echo off
REM Starts the Strata model server, an alternative to the default Neutrino-2 (use it with --profile rtx_5080_strata):
REM Qwen3.6-35B-A3B (UD-Q4_K_XL), 64k context, http://127.0.0.1:8081. It takes 1-2 minutes to load, then runs in
REM the background: ask questions with scripts\ask.bat, update the wiki with scripts\run_wiki_update.bat.
REM Stop it with:  strata launch --stop   (the model needs most of the GPU, so stop any other model server first).
REM Strata is installed under %LOCALAPPDATA%\Strata; the newest version folder is used.
setlocal
set "STRATA="
for /d %%D in ("%LOCALAPPDATA%\Strata\terminal\*") do if exist "%%D\bin\strata.cmd" set "STRATA=%%D\bin\strata.cmd"
if not defined STRATA (
  echo Strata is not installed under %LOCALAPPDATA%\Strata
  exit /b 1
)
"%STRATA%" launch --family qwen36 --model ud-q4_k_xl --context 64k --port 8081 --no-api-key --yes --no-tui
