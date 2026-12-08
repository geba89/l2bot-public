@echo off
rem ===================================================================
rem  Geodata validator -- proves the map matches YOUR client in THIS zone.
rem  Run it with the game in-world and the bot (Project Helper.bat) started,
rem  then WALK AROUND for a minute: streets, past walls, up slopes, inside
rem  a catacomb. It checks that every hop you actually walked reads as
rem  clear, and that the map's ground height sits under your feet.
rem  Passive -- reads only, sends nothing.
rem ===================================================================
setlocal
cd /d "%~dp0"
rem the portable Python from the install zip, else one on PATH
set "PY=python"
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
title L2 - geodata validator
"%PY%" tools\geo_validate.py 60
echo.
pause
