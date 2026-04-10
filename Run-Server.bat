@echo off
setlocal
cd /d "%~dp0"

if "%APP_USE_SAVED_SERVER_SETTINGS%"=="" set "APP_USE_SAVED_SERVER_SETTINGS=1"
if "%APP_SERVER%"=="" set "APP_SERVER=waitress"
if "%OPEN_BROWSER%"=="" set "OPEN_BROWSER=1"

echo.
echo ================================================
echo  Eagle Engineering Toolkit LAN Server
echo ================================================
echo  Profile: hosted server settings
echo  Server : %APP_SERVER%
echo ================================================
echo.

if exist "%~dp0DataAnalysisViewer.exe" (
    echo Starting packaged application server...
    "%~dp0DataAnalysisViewer.exe"
    exit /b %errorlevel%
)

if exist "%~dp0.venv\Scripts\python.exe" (
    echo Starting source application server...
    "%~dp0.venv\Scripts\python.exe" "%~dp0app.py"
    exit /b %errorlevel%
)

echo [ERROR] Could not find DataAnalysisViewer.exe or .venv\Scripts\python.exe
echo Run Build-Standalone.bat first or create the local virtual environment.
pause
exit /b 1