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

Main app capabilities in this repository include:

- Export a full ZIP package that includes the telemetry payload, report files, and per-process maps/status data from the panel
- Send Eagle API requests from an in-app API Explorer and import Postman collections for reusable request presets
- Upload malloc_track leak artifacts, chart VmData and caller growth, inspect backtraces, and optionally resolve Eagle_Main symbols inside the same app
- Compare two SQLite databases, inspect schema and row-level drift, and search the saved compare run from the same Toolkit UI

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

```powershell
pip install -r requirements.txt
```

### 2. Configure local environment variables

Create a local `.env` file with the settings your workstation needs:

```text
APP_SECRET_KEY=replace-with-a-random-secret-key
GOOGLE_SERVICE_ACCOUNT_FILE=./credentials/google-service-account.json
APP_MAX_UPLOAD_MB=128
```

### 3. Optional app modules available from the Toolkit home page

- Open a Diagnostics Streaming page to launch PuTTY or run Linux commands directly against the active panel session
- Open the API Explorer page to send Eagle ISOM API calls or import Postman collections
- Open the Malloc Track Analysis page to upload malloc_track ZIP bundles or raw artifact files for leak visualization
- Open the Database Compare page to upload two SQLite files, inspect table/schema drift, and search a saved compare run

Notes:

- `.env` is local only and should never be committed.
- `credentials/` is ignored so service account JSON files stay out of Git.
- For Google Sheets access, share the target sheet with the service account email.
- `APP_MAX_UPLOAD_MB` controls the upload limit for large files such as `Eagle_Main_unstripped` used by Malloc Track Analysis.
- Database Compare works with readable SQLite files even when they use `.db`, `.sqlite`, or `.sqlite3` naming.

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

For the Windows-friendly hosted mode in this repository, use the included launcher:

```powershell
.\Run-Server.bat
```

That launcher binds the app to `0.0.0.0`, uses Waitress instead of the Flask development server, and opens the local browser automatically.

You can also manage hosted mode from inside the app:

- open the `Server Settings` page from the header panel
- save a hosted host/port/thread profile
- launch the hosted server directly from the app when you are in local-only mode

From another PC on the same network, open:

```text
http://HOST_MACHINE_IP:5000
```

The app also shows a small Server Access panel in the UI with copyable URLs.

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
6. Verify the Malloc Track Analysis upload flow using a representative malloc_track bundle.
7. Verify the Database Compare flow using two representative SQLite files and confirm export/search behavior.
8. Share only the generated installer with end users, not the build folders.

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

## API Explorer

The repository includes an API Explorer module for Eagle panel and future cloud workflows.

Capabilities:

- Send GET, POST, PUT, PATCH, DELETE, HEAD, and OPTIONS requests
- Use built-in Eagle ISOM starter requests
- Import Postman collection JSON files and replay those requests inside the app
- Substitute variables such as `{{panel-url}}` and `{{7810-url}}`
- Use none, basic, or bearer authentication
- Inspect resolved request details, response headers, and response payloads in one screen

## Database Compare

The repository includes an integrated Database Compare module for SQLite drift analysis.

Capabilities:

- Upload two SQLite databases directly inside the Toolkit
- Compare table presence on both sides to highlight missing or newly introduced tables
- Compare schema details from `PRAGMA table_info(...)`, including type, nullability, default, and primary-key differences
- Compare row-level deltas using shared primary keys when available, or fall back to a safe first-column or row-order strategy when the schema does not expose a usable key
- Override the per-table comparison key when a table needs a manual unique column list such as `users=id` or `accounts=account_id,site_id`
- Search both saved SQLite files for a string without re-uploading the same pair again
- Download the compare run as JSON, summary CSV, standalone HTML report, or ZIP with sampled diffs and search results

## Malloc Track Analysis

The repository includes an integrated Malloc Track Analysis module for uploaded leak runs.

Capabilities:

- Upload a ZIP bundle or raw malloc_track text artifacts directly inside the app
- Parse snapshot history from `malloc_track_log.txt` and `malloc_track_dump.txt`
- Visualize VmData growth, total allocation progress, and the top leaking callers over time
- Pin the highest-growth suspect with its runtime address, Eagle_Main offset, and any matching stack contexts found in the uploaded traces
- Inspect sampled and targeted backtraces when `malloc_track_btrace.txt` or `malloc_track_target_bt.txt` is available
- Visualize aggregated sampled and targeted caller-to-callee flows as call graphs from resolved backtrace stacks
- Use `malloc_track_maps.txt` for module-aware address display and optional PIE-aware symbol resolution
- Optionally upload `Eagle_Main_unstripped` so the app can resolve caller addresses when `addr2line` is available on the host
- When `addr2line` is not installed, the app can still resolve function names and call-stack symbols from `Eagle_Main_unstripped` with its Python ELF/DWARF fallback
- Download parsed run data as JSON, a flattened caller-history CSV, or a ZIP bundle that includes the raw uploaded artifacts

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
- Malloc Track Analysis exports are downloaded directly from the browser and do not use a separate export folder.

## GitHub upload checklist

Before pushing this project to GitHub, confirm that the repository does not contain:

- local virtual environments
- build outputs
- installer outputs
- `.env`
- service account JSON files
- temporary exports or logs

If those are excluded, the repository is ready for the team to clone, run, extend, and rebuild.