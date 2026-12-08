@echo off
rem One launcher for every Lineage II client: a bot per L2.exe, all on http://127.0.0.1:8777/team.html
cd /d "%~dp0"
rem the portable Python from the install zip, else one on PATH
set "PY=python"
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
"%PY%" start_all.py %*
pause
