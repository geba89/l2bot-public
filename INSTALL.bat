@echo off
rem ===================================================================
rem  l2bot INSTALLER -- run once on a new PC (after unzipping this folder
rem  to where you want the bot to live, e.g. C:\l2bot).
rem    1. checks the bundled Python
rem    2. finds your Lineage II folder (asks you to confirm or pick it)
rem    3. installs the bot's helper file (ddraw.dll) into the game
rem    4. puts shortcuts on your Desktop
rem  Safe to run again any time. To switch game folders later use
rem  "Change game folder.bat".
rem ===================================================================
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title l2bot installer
echo ===================================================================
echo   l2bot INSTALLER
echo ===================================================================
echo.

rem --- 0. files from a downloaded zip carry "came from the internet" marks: SmartScreen then
rem        blocks the launchers and Windows may refuse to load the DLL. Clear them once.
powershell -NoProfile -Command "Get-ChildItem -LiteralPath '%~dp0' -Recurse -File | Unblock-File" >nul 2>&1

rem --- 1. Python: the portable one shipped in runtime\, else one on PATH -----
set "PY=python"
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
"%PY%" -c "import yaml, certifi" >nul 2>&1
if errorlevel 1 (
    if exist "%~dp0runtime\python.exe" (
        echo  [X] The bundled Python in runtime\ is damaged -- unzip the package again.
        pause & exit /b 1
    )
    "%PY%" --version >nul 2>&1
    if errorlevel 1 (
        echo  [X] No Python found. Install it from https://www.python.org/downloads/
        echo      ^(tick "Add python.exe to PATH"^), then run INSTALL.bat again.
        pause & exit /b 1
    )
    echo  Installing Python components...
    "%PY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt
)
echo  [ok] Python ready.

rem --- 2. the game folder -----------------------------------------------------
set "GAME="
for /f "usebackq delims=" %%G in (`"%PY%" install_proxy.py find 2^>nul`) do set "GAME=%%G"
if defined GAME (
    echo.
    echo  Found Lineage II here:
    echo      !GAME!
    choice /c YN /m "  Use this folder"
    if errorlevel 2 set "GAME="
)
if not defined GAME (
    echo.
    echo  Pick your Lineage II folder in the window that opens
    echo  ^(the folder that contains  system\L2.exe^).
    for /f "usebackq delims=" %%P in (`powershell -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0tools\pick_folder.ps1"`) do set "GAME=%%P"
)
if not defined GAME (
    set /p "GAME=  No folder picked -- type or paste it here (Enter = skip): "
)
if not defined GAME (
    echo.
    echo  [!] Skipped the game step. Install Lineage II, then run
    echo      "Change game folder.bat" -- it finishes this part.
    goto shortcuts
)

rem --- 3. helper file into the game ------------------------------------------
echo.
echo  -----------------------------------------------------------------
echo   ^>^>  CLOSE Lineage II now if it is running, then press a key  ^<^<
echo  -----------------------------------------------------------------
pause >nul
"%PY%" install_proxy.py --client "!GAME!" install
if errorlevel 1 (
    echo.
    echo  [X] Could not install into that folder. Run "Change game folder.bat"
    echo      and pick the folder that contains system\L2.exe.
    pause & exit /b 1
)

:shortcuts
rem --- 4. Desktop shortcuts ---------------------------------------------------
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\make_shortcuts.ps1" -Root "%~dp0." 2>nul

echo.
echo ===================================================================
echo   Installed.
echo     1^) Start Lineage II, log in, stand in the world.
echo     2^) Double-click "L2 Bot - main" on your Desktop
echo        ^(second character: "L2 Bot - second character"^).
echo     3^) The panel opens in your browser at http://127.0.0.1:8777
echo ===================================================================
pause
