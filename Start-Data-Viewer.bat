@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

echo.
echo ================================================
echo  Honeywell Data Analysis Viewer - One Click Start
echo ================================================
echo.
echo  Maintained by: Ranjay Kumar Shandilya
echo  Company: Honeywell Inc.
echo  Department: HBT instrusion
echo.

:: ── 1. Locate Python if venv missing ───────────────────────────────────────
if not exist ".venv\Scripts\python.exe" (
    echo Virtual environment not found. Creating one...
    set "PYTHON="
    for %%C in (py.exe python.exe python3.exe) do (
        if not defined PYTHON (
            where %%C >nul 2>&1 && set "PYTHON=%%C"
        )
    )
    if not defined PYTHON (
        echo.
        echo [ERROR] Python not found on PATH.
        echo  Install Python 3.9+ from https://www.python.org/downloads/
        echo  Make sure "Add Python to PATH" is ticked during installation.
        pause
        exit /b 1
    )
    "!PYTHON!" -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
    echo [OK] Virtual environment created.
)

:: ── 2. Install / update dependencies ───────────────────────────────────────
echo Installing/updating required packages...
".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
".venv\Scripts\python.exe" -m pip install -r requirements.txt --quiet
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install dependencies.
    echo  Check your internet connection and requirements.txt.
    pause
    exit /b 1
)
echo [OK] Dependencies ready.

:: ── 3. Check app.py exists ──────────────────────────────────────────────────
if not exist "app.py" (
    echo [ERROR] app.py not found. Run this script from the project root.
    pause
    exit /b 1
)

:: ── 4. Pick a free port and launch ─────────────────────────────────────────
set "PORT=5000"

echo.
echo Starting app on http://127.0.0.1:!PORT!
echo A browser tab will open automatically.
echo Keep this window open while using the app.
echo Close this window (or press Ctrl+C) to stop the server.
echo Panel credentials are entered inside the app and are not bundled into the installer.
echo.

powershell -NoProfile -Command "Start-Sleep -Milliseconds 1200; Start-Process 'http://127.0.0.1:!PORT!'" >nul 2>&1 &
".venv\Scripts\python.exe" -m flask --app app run --host 0.0.0.0 --port !PORT!

endlocal
