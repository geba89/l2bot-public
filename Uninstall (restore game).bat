@echo off
rem Puts the game's original files back (removes the bot's helper). Safe to run any time.
setlocal
cd /d "%~dp0"
rem the portable Python from the install zip, else one on PATH
set "PY=python"
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
title Project Helper -- Uninstall

echo ===================================================================
echo   Restore your game files
echo ===================================================================
echo.
echo   Please CLOSE Lineage II first, then press any key.
echo.
pause

"%PY%" install_proxy.py restore
echo.
echo  Done. Your game is back to normal. You can delete this folder.
echo.
pause
