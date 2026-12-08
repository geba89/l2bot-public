@echo off
rem ===================================================================
rem  Message dumper -- a one-time discovery helper.
rem  Run this ALONGSIDE the bot (Project Helper.bat) while in-world, then
rem  in game pick up adena, pick up an item, and try an empty potion.
rem  It logs every system message + chat line so the exact message ids
rem  can be mapped. Output also goes to  logs\sysmsg_dump.log
rem ===================================================================
setlocal
cd /d "%~dp0"
rem the portable Python from the install zip, else one on PATH
set "PY=python"
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
title L2 - message dumper
echo ===================================================================
echo   MESSAGE DUMPER
echo ---------------------------------------------------------------
echo   Keep the game running in-world and the bot (Project Helper.bat)
echo   started. Then, in game:
echo       - pick up some ADENA
echo       - pick up an ITEM
echo       - try to drink a potion you do NOT have
echo   Watch the lines that appear here. Close this window when done.
echo ===================================================================
echo.
"%PY%" tools\sysmsg_dump.py
echo.
pause
