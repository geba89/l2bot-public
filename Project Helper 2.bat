@echo off
rem ===================================================================
rem  Project Helper -- one-click launcher (web console).
rem  Double-click this. It sets everything up the first time, then just
rem  starts the helper and opens it in your browser.
rem ===================================================================
setlocal
cd /d "%~dp0"
rem the portable Python from the install zip, else one on PATH
set "PY=python"
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
title Project Helper (second character)

echo ===================================================================
echo   PROJECT HELPER -- SECOND CHARACTER (client #2, port 8778)
echo ===================================================================
echo.

rem --- 1. Python present? -------------------------------------------------
"%PY%" --version >nul 2>&1
if errorlevel 1 (
    echo  [X] Python is not installed.
    echo.
    echo      1^) Go to  https://www.python.org/downloads/
    echo      2^) Download and run the installer.
    echo      3^) IMPORTANT: tick "Add python.exe to PATH" on the first screen.
    echo      4^) Then run this file again.
    echo.
    pause
    exit /b 1
)

rem --- 2. Dependencies -----------------------------------------------------
rem Only call pip when something is actually missing. pip contacts the package index even when
rem everything is installed, and on a slow or blocked network that stalls here for MINUTES before
rem the bot even starts -- it looked like "the bot takes forever to load".
"%PY%" -c "import yaml, anthropic" >nul 2>&1
if errorlevel 1 (
    echo  Installing components ^(first run^)...
    "%PY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt
)

rem --- 3. Proxy installed and up to date? --------------------------------
"%PY%" install_proxy.py check
if errorlevel 1 (
    echo.
    echo  The bot needs to install a small file into your Lineage II client.
    echo  -----------------------------------------------------------------
    echo   ^>^>  Please CLOSE Lineage II completely now  ^<^<
    echo  -----------------------------------------------------------------
    echo.
    pause
    "%PY%" install_proxy.py install
    if errorlevel 1 (
        echo.
        echo  [X] Could not install into the client automatically.
        echo      Double-click  "Change game folder.bat"  and pick your Lineage II folder,
        echo      then run this file again.
        echo.
        pause
        exit /b 1
    )
    echo.
    echo  Installed.
)

echo.
echo ===================================================================
echo   Almost there:
echo     1^) Launch Lineage II and log in.
echo     2^) Get your character STANDING IN THE WORLD.
echo     3^) Then press any key here -- your browser will open the panel.
echo ===================================================================
echo.
pause

echo.
echo  Starting the bot...  (keep THIS window open while you play)
echo  When you are done, just close this window.
echo.
rem no --client: the bot takes an in-world client that the first bot does not hold
rem (to pin a character instead: add  --char YourName)
"%PY%" run_web.py --create --name second --port 8778

echo.
echo  The bot stopped. If it could not find the game, make sure you are
echo  in-world, then run this file again.
pause
