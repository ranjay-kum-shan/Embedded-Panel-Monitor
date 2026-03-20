# Data Analysis Viewer

Data Analysis Viewer is a Flask application for loading, exploring, and sharing tabular data from Excel workbooks and Google Sheets. The repository also includes Windows build scripts for creating a standalone executable and installer for non-technical users.

## What belongs in this repository

Tracked source files should include only the application code, templates, static assets, build scripts, packaging spec, installer definition, and documentation.

Generated and local-only content is intentionally excluded:

- `.venv/`
- `__pycache__/`
- `build/`
- `dist/`
- `dist-installer/`
- `.env`
- `credentials/`

This keeps the repository safe to share with the team and reproducible from a clean clone.

## Repository layout

- `app.py`: Flask entry point
- `services/`: data loading, analytics, panel monitoring, and telemetry services
- `templates/`: Jinja templates
- `static/`: CSS and frontend assets
- `Build-Standalone.bat`: creates the packaged standalone app with PyInstaller
- `Build-Installer.bat`: creates the Windows installer with Inno Setup
- `installer/`: Inno Setup script and installer assets
- `DataAnalysisViewer.spec`: PyInstaller build spec

## Local development

### 1. Create and activate a virtual environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### 2. Install dependencies

```powershell
pip install -r requirements.txt
```

### 3. Create local configuration

Copy `.env.example` to `.env` and update values as needed.

```env
APP_SECRET_KEY=replace-with-a-random-secret-key
GOOGLE_SERVICE_ACCOUNT_FILE=./credentials/google-service-account.json
```

Notes:

- `.env` is local only and should never be committed.
- `credentials/` is ignored so service account JSON files stay out of Git.
- For Google Sheets access, share the target sheet with the service account email.

### 4. Run the app

```powershell
flask --app app run --debug
```

Open `http://127.0.0.1:5000`.

Health check endpoint:

- `http://127.0.0.1:5000/health`

## Team usage options

### Option 1: Host once and share a URL

This is the best option for general team use.

Run the app on an internal Windows machine or server, keep `.env` and credentials on that machine only, and expose it on your network.

```powershell
flask --app app run --host 0.0.0.0 --port 5000
```

### Option 2: Run locally from source

Developers can clone the repository, create a local `.venv`, install requirements, and run the app directly.

### Option 3: Ship a Windows installer

For non-technical users, build and distribute the installer output instead of the source tree.

## Windows packaging

### Build the standalone app

```powershell
.\Build-Standalone.bat
```

Generated output:

- `dist/DataAnalysisViewer/DataAnalysisViewer.exe`

### Build the installer

```powershell
.\Build-Installer.bat
```

Generated output:

- `dist-installer/DataAnalysisViewer-Setup.exe`

`Build-Installer.bat` already checks the common per-user Inno Setup install path under `%LOCALAPPDATA%\Programs\Inno Setup 6`.

## Release checklist

1. Start from a clean clone or remove old `build/`, `dist/`, and `dist-installer/` folders.
2. Run `Build-Standalone.bat`.
3. Run `Build-Installer.bat`.
4. Install the generated setup on a clean Windows machine.
5. Verify app launch, dashboard flow, health page, Panel Monitor, and export behavior.
6. Share only the generated installer with end users, not the build folders.

## Data features

- Loads Google Sheets by URL or spreadsheet ID
- Loads Excel `.xlsx` and `.xls` files
- Auto-detects header rows and the most likely worksheet
- Supports worksheet switching when a workbook contains multiple tabs
- Normalizes common header variations and sanitizes imported data
- Shows health status for configured data sources

## Panel Monitor

The repository includes a live Panel Monitor view for Linux-based panels over SSH.

Capabilities:

- Enter host, username, and password per session
- Track memory, CPU, and load average live
- Monitor firmware processes such as `Eagle_Main`, `Eagle_Isom`, `CRM`, and `RAL`
- Detect likely memory-growth trends from RSS and PSS samples
- Export HTML, CSV, and JSON snapshots when stopping a session

Process target format:

```text
Display Name|match-pattern
```

Example:

```text
Eagle_Main|Eagle_Main
Eagle_Isom|Eagle_Isom
CRM|CRM
RAL|RAL
```

Notes:

- Panel credentials are entered at runtime and are not stored in the repository.
- Live monitor state is in memory and resets when the Flask app restarts.
- Export files are written outside the repository under `%LOCALAPPDATA%\DataAnalysisViewer\panel-monitor-exports`.

## GitHub upload checklist

Before pushing this project to GitHub, confirm that the repository does not contain:

- local virtual environments
- build outputs
- installer outputs
- `.env`
- service account JSON files
- temporary exports or logs

If those are excluded, the repository is ready for the team to clone, run, extend, and rebuild.