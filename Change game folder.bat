@echo off
rem ===================================================================
rem  Change game folder -- point the bot at a different Lineage II install.
rem  Opens a folder picker, moves the bot's helper (ddraw.dll) from the old
rem  game folder to the new one, and remembers the choice (client_path.txt).
rem ===================================================================
setlocal
cd /d "%~dp0"
title Project Helper -- change game folder

rem the portable Python from the install zip, else one on PATH
set "PY=python"
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"

set "OLD="
for /f "usebackq delims=" %%O in (`"%PY%" install_proxy.py find 2^>nul`) do set "OLD=%%O"
echo  Current game folder:
if defined OLD ( echo    %OLD% ) else ( echo    ^(none found yet^) )
echo.
echo  Please CLOSE Lineage II now (a running game locks its files),
echo  then press a key and pick your Lineage II folder.
pause >nul

set "NEW="
for /f "usebackq delims=" %%P in (`powershell -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0tools\pick_folder.ps1"`) do set "NEW=%%P"
if not defined NEW (
    echo.
    echo  No folder picked. You can also type or paste it here
    set /p "NEW=  (e.g. D:\Games\Lineage II) or press Enter to cancel: "
)
if not defined NEW ( echo  Cancelled -- nothing changed. & pause & exit /b 0 )

rem install into the NEW one first -- a wrong pick then changes nothing; this also remembers it
"%PY%" install_proxy.py --client "%NEW%" install
if errorlevel 1 (
    echo.
    echo  [X] That folder did not work. Pick the folder that CONTAINS "system\L2.exe".
    echo      Nothing was changed.
    pause & exit /b 1
)
rem only now put the OLD game folder back to normal (restore does nothing if it has no helper;
rem the remembered path is already the new one, so the old one is passed explicitly)
for /f "usebackq delims=" %%N in (`"%PY%" install_proxy.py find 2^>nul`) do set "NOW=%%N"
if defined OLD if /i not "%OLD%"=="%NOW%" "%PY%" install_proxy.py --client "%OLD%" restore
echo.
echo  Done. The bot now uses:  %NEW%
pause
