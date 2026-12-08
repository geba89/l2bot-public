@echo off
setlocal
cd /d "%~dp0"
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -products * -property installationPath`) do set "VSPATH=%%i"
call "%VSPATH%\VC\Auxiliary\Build\vcvarsall.bat" x64_x86 >nul 2>&1
rem MYTHIC_NO_CRYPT = the supported build: for Interlude servers whose GAME stream is NOT
rem encrypted (MythicLand is one). Do not drop it for an encrypted server: the code without it
rem targets a different client build with its own overlay (it parks the native HUD windows
rem off-screen and hooks input for that overlay), so a stock client would lose its HUD.
rem Standard GameCrypt support for stock clients is not implemented yet -- see README.
cl /nologo /LD /W3 /O2 /DL2CHILL_DRAW_MARKER /DMYTHIC_NO_CRYPT dllmain.c /link /OUT:ddraw.dll /SUBSYSTEM:WINDOWS /MAP:ddraw.map 2>&1
echo EXIT %errorlevel%
