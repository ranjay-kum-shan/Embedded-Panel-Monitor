@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

echo.
echo ================================================
echo  Build Standalone App (PyInstaller)
echo ================================================
echo.

:: ── 1. Locate Python ───────────────────────────────────────────────────────
set "PYTHON="
for %%C in (py.exe python.exe python3.exe) do (
    if not defined PYTHON (
        where %%C >nul 2>&1 && set "PYTHON=%%C"
    )
)
if not defined PYTHON (
    echo [ERROR] Python not found on PATH.
    echo.
    echo  Please install Python 3.9 or later from https://www.python.org/downloads/
    echo  Make sure to tick "Add Python to PATH" during installation.
    echo.
    pause
    exit /b 1
)

:: Verify minimum version (3.9+)
for /f "tokens=2 delims= " %%V in ('"!PYTHON!" --version 2^>^&1') do set "PYVER=%%V"
for /f "tokens=1,2 delims=." %%A in ("!PYVER!") do (
    set "PY_MAJOR=%%A"
    set "PY_MINOR=%%B"
)
if !PY_MAJOR! LSS 3 (
    echo [ERROR] Python 3.9+ required. Found !PYVER!.
    pause
    exit /b 1
)
if !PY_MAJOR! EQU 3 if !PY_MINOR! LSS 9 (
    echo [ERROR] Python 3.9+ required. Found !PYVER!.
    pause
    exit /b 1
)
echo [OK] Python !PYVER! found.

:: ── 2. Create / reuse virtual environment ──────────────────────────────────
if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    "!PYTHON!" -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
    echo [OK] Virtual environment created.
) else (
    echo [OK] Virtual environment already exists.
)
set "VENV_PY=.venv\Scripts\python.exe"

:: ── 3. Upgrade pip quietly ──────────────────────────────────────────────────
echo Upgrading pip...
"%VENV_PY%" -m pip install --upgrade pip --quiet
if errorlevel 1 (
    echo [WARN] pip upgrade failed - continuing anyway.
)

:: ── 4. Install runtime dependencies ────────────────────────────────────────
echo Installing runtime dependencies from requirements.txt...
"%VENV_PY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install runtime dependencies.
    echo  Check your internet connection and requirements.txt.
    pause
    exit /b 1
)
echo [OK] Runtime dependencies installed.

:: ── 5. Install build dependencies ──────────────────────────────────────────
echo Installing build dependencies from requirements-build.txt...
"%VENV_PY%" -m pip install -r requirements-build.txt
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install build dependencies.
    echo  Check your internet connection and requirements-build.txt.
    pause
    exit /b 1
)
echo [OK] Build dependencies installed.

:: ── 6. Verify required source files exist ──────────────────────────────────
if not exist "app.py" (
    echo [ERROR] app.py not found. Run this script from the project root.
    pause
    exit /b 1
)
if not exist "templates" (
    echo [ERROR] templates\ folder not found.
    pause
    exit /b 1
)
if not exist "static" (
    echo [ERROR] static\ folder not found.
    pause
    exit /b 1
)

:: ── 7. Clean previous builds ────────────────────────────────────────────────
echo Cleaning previous builds...
if exist build rmdir /s /q build
if exist dist  rmdir /s /q dist
if exist DataAnalysisViewer.spec del /q DataAnalysisViewer.spec

:: ── 8. Run PyInstaller ──────────────────────────────────────────────────────
echo Building standalone executable...
"%VENV_PY%" -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --name DataAnalysisViewer ^
    --onedir ^
    --add-data "templates;templates" ^
    --add-data "static;static" ^
    --hidden-import=pandas ^
    --hidden-import=pandas._libs.tslibs.ccalendar ^
    --hidden-import=pandas._libs.tslibs.np_datetime ^
    --hidden-import=pandas._libs.tslibs.offsets ^
    --hidden-import=pandas._libs.properties ^
    --hidden-import=pandas.core.arrays.datetimelike ^
    --hidden-import=pandas.core.arrays.interval ^
    --hidden-import=plotly ^
    --hidden-import=plotly.graph_objects ^
    --hidden-import=plotly.express ^
    --hidden-import=plotly.subplots ^
    --hidden-import=waitress ^
    app.py

if errorlevel 1 (
    echo.
    echo [ERROR] PyInstaller build failed. See output above.
    pause
    exit /b 1
)

:: ── 9. Verify output ────────────────────────────────────────────────────────
if not exist "dist\DataAnalysisViewer\DataAnalysisViewer.exe" (
    echo [ERROR] Expected EXE not found after build.
    pause
    exit /b 1
)

if exist "Run-Server.bat" (
    copy /y "Run-Server.bat" "dist\DataAnalysisViewer\Run-Server.bat" >nul
)
if exist "TEAM_SHARE_INSTRUCTIONS.txt" (
    copy /y "TEAM_SHARE_INSTRUCTIONS.txt" "dist\DataAnalysisViewer\TEAM_SHARE_INSTRUCTIONS.txt" >nul
)

:: ── 10. Package portable ZIP ───────────────────────────────────────────────
if not exist "dist-installer" mkdir "dist-installer"

echo Packaging portable ZIP...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "Compress-Archive -Path 'dist\DataAnalysisViewer' -DestinationPath 'dist-installer\DataAnalysisViewer-Portable.zip' -Force"
if errorlevel 1 (
    echo [ERROR] Failed to create portable ZIP.
    pause
    exit /b 1
)

echo.
echo ================================================
echo  Build complete!
echo  EXE: dist\DataAnalysisViewer\DataAnalysisViewer.exe
echo  ZIP: dist-installer\DataAnalysisViewer-Portable.zip
echo ================================================
echo.
pause
endlocal
