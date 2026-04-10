@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "ISCC_USER=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"

echo.
echo ================================================
echo  Build Full Installer
echo ================================================
echo.

:: ── 1. Run standalone builder (does Python check + venv + deps + EXE) ──────
echo [Step 1/3] Building standalone EXE...
call "%~dp0Build-Standalone.bat"
if errorlevel 1 (
    echo.
    echo [ERROR] Standalone build failed. Installer aborted.
    exit /b 1
)

:: ── 2. Locate Inno Setup compiler ──────────────────────────────────────────
echo.
echo [Step 2/3] Locating Inno Setup 6...
set "ISCC="
set "ISCC_PROGRAMFILES_X86=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
set "ISCC_PROGRAMFILES=%ProgramFiles%\Inno Setup 6\ISCC.exe"
set "ISCC_ROOT=C:\InnoSetup6\ISCC.exe"

call :try_iscc "%ISCC_USER%"
for /f "delims=" %%P in ('where ISCC.exe 2^>nul') do call :try_iscc "%%~fP"
call :try_iscc "%ISCC_PROGRAMFILES_X86%"
call :try_iscc "%ISCC_PROGRAMFILES%"
call :try_iscc "%ISCC_ROOT%"

:: Auto-download and silently install Inno Setup if not found
if not defined ISCC (
    echo [INFO] Inno Setup 6 not found. Attempting silent download and install...
    set "ISCC_INSTALLER=%TEMP%\innosetup6-installer.exe"
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
        "Invoke-WebRequest -Uri 'https://jrsoftware.org/download.php/is.exe' -OutFile '!ISCC_INSTALLER!' -UseBasicParsing"
    if errorlevel 1 (
        echo [ERROR] Could not download Inno Setup installer.
        echo  Please install manually from: https://jrsoftware.org/isdl.php
        pause
        exit /b 1
    )
    echo Installing Inno Setup silently - requires admin...
    "!ISCC_INSTALLER!" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
    if errorlevel 1 (
        echo [ERROR] Inno Setup silent install failed.
        echo  Please install manually from: https://jrsoftware.org/isdl.php
        pause
        exit /b 1
    )
    :: Re-check after install
    call :try_iscc "%ISCC_USER%"
    for /f "delims=" %%P in ('where ISCC.exe 2^>nul') do call :try_iscc "%%~fP"
    call :try_iscc "%ISCC_PROGRAMFILES_X86%"
    call :try_iscc "%ISCC_PROGRAMFILES%"
    call :try_iscc "%ISCC_ROOT%"
)

if not defined ISCC (
    echo [ERROR] Inno Setup compiler still not found.
    echo  Please install manually from: https://jrsoftware.org/isdl.php
    pause
    exit /b 1
)
echo [OK] Inno Setup found: !ISCC!

:: ── 3. Compile installer ────────────────────────────────────────────────────
echo.
echo [Step 3/3] Compiling installer...
if not exist "installer\DataAnalysisViewer.iss" (
    echo [ERROR] installer\DataAnalysisViewer.iss not found.
    pause
    exit /b 1
)

if not exist "dist-installer" mkdir "dist-installer"

"!ISCC!" "installer\DataAnalysisViewer.iss"
if errorlevel 1 (
    echo.
    echo [ERROR] Installer compilation failed. See output above.
    pause
    exit /b 1
)

:: ── 4. Package as ZIP alongside EXE ─────────────────────────────────────────
if exist "dist-installer\DataAnalysisViewer-Setup.exe" (
    echo Packaging ZIP...
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
        "Compress-Archive -Path 'dist-installer\DataAnalysisViewer-Setup.exe' -DestinationPath 'dist-installer\DataAnalysisViewer-Setup.zip' -Force"
    echo [OK] ZIP created: dist-installer\DataAnalysisViewer-Setup.zip
)

if exist "dist\DataAnalysisViewer\DataAnalysisViewer.exe" (
    echo Packaging portable ZIP...
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
        "Compress-Archive -Path 'dist\DataAnalysisViewer' -DestinationPath 'dist-installer\DataAnalysisViewer-Portable.zip' -Force"
    if errorlevel 1 (
        echo [ERROR] Portable ZIP packaging failed.
        pause
        exit /b 1
    )
    echo [OK] ZIP created: dist-installer\DataAnalysisViewer-Portable.zip
)

echo.
echo ================================================
echo  All done!
echo  Portable  : dist-installer\DataAnalysisViewer-Portable.zip
echo  Installer : dist-installer\DataAnalysisViewer-Setup.exe
echo  ZIP       : dist-installer\DataAnalysisViewer-Setup.zip
echo ================================================
echo.
pause
endlocal
exit /b 0

:try_iscc
if defined ISCC exit /b 0
if "%~1"=="" exit /b 0
if exist "%~1" set "ISCC=%~1"
exit /b 0
