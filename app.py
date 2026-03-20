import os
import sys
import uuid
import webbrowser
import json
import csv
import io
import re
import subprocess
import tempfile
from threading import Timer
from datetime import datetime

from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for
from dotenv import load_dotenv

from services.data_loader import (
    DataLoadError,
    list_excel_sheets,
    load_from_excel_bytes,
    load_from_google_sheet,
)
from services.panel_analytics import build_monitor_analysis
from services.panel_monitor import (
    DEFAULT_PROCESS_TARGETS_TEXT,
    PanelMonitorManager,
    parse_process_targets,
)


load_dotenv()
EXCEL_FILE_CACHE: dict[str, dict[str, object]] = {}
DATA_SESSION_CACHE: dict[str, dict[str, object]] = {}  # Store headers and rows for analytics
PANEL_MONITOR_MANAGER = PanelMonitorManager()


def _resource_path(relative_path: str) -> str:
    if getattr(sys, "frozen", False):
        base_path = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    else:
        base_path = os.path.abspath(os.path.dirname(__file__))
    return os.path.join(base_path, relative_path)


def _config_base_path() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.abspath(os.path.dirname(__file__))


def _resolve_config_path(path_value: str) -> str:
    expanded = os.path.expandvars(os.path.expanduser(path_value))
    if os.path.isabs(expanded):
        return expanded
    return os.path.abspath(os.path.join(_config_base_path(), expanded))


def _first_run_marker_path() -> str:
    local_app_data = os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    state_dir = os.path.join(local_app_data, "DataAnalysisViewer")
    os.makedirs(state_dir, exist_ok=True)
    return os.path.join(state_dir, "first-run-complete")


def _is_first_launch() -> bool:
    return not os.path.exists(_first_run_marker_path())


def _mark_first_launch_complete() -> None:
    marker = _first_run_marker_path()
    with open(marker, "w", encoding="utf-8") as handle:
        handle.write("ok")


def _health_snapshot() -> dict[str, object]:
    checks: list[dict[str, str]] = []

    checks.append(
        {
            "name": "Application Runtime",
            "status": "pass" if bool(sys.executable) else "fail",
            "details": f"Python executable: {sys.executable}",
        }
    )

    template_dir = _resource_path("templates")
    static_dir = _resource_path("static")
    checks.append(
        {
            "name": "UI Resources",
            "status": "pass" if os.path.isdir(template_dir) and os.path.isdir(static_dir) else "fail",
            "details": "Templates and static files found." if os.path.isdir(template_dir) and os.path.isdir(static_dir) else "Missing templates/static files.",
        }
    )

    google_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    if not google_path:
        checks.append(
            {
                "name": "Google Sheets Credentials",
                "status": "warn",
                "details": "GOOGLE_SERVICE_ACCOUNT_FILE is not set. Excel mode works; Google mode is not configured.",
            }
        )
        google_ready = False
    else:
        resolved = _resolve_config_path(google_path)
        if not os.path.isfile(resolved):
            checks.append(
                {
                    "name": "Google Sheets Credentials",
                    "status": "fail",
                    "details": f"Credential file not found: {resolved}",
                }
            )
            google_ready = False
        else:
            try:
                with open(resolved, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                required_keys = ["client_email", "private_key", "project_id"]
                missing = [key for key in required_keys if key not in payload]
                if missing:
                    checks.append(
                        {
                            "name": "Google Sheets Credentials",
                            "status": "fail",
                            "details": f"Credential JSON missing keys: {', '.join(missing)}",
                        }
                    )
                    google_ready = False
                else:
                    checks.append(
                        {
                            "name": "Google Sheets Credentials",
                            "status": "pass",
                            "details": f"Credentials loaded for: {payload.get('client_email', 'service account')}",
                        }
                    )
                    google_ready = True
            except Exception as exc:
                checks.append(
                    {
                        "name": "Google Sheets Credentials",
                        "status": "fail",
                        "details": f"Credential file is not a valid JSON: {exc}",
                    }
                )
                google_ready = False

    has_fail = any(check["status"] == "fail" for check in checks)
    excel_ready = True
    overall = "ready" if not has_fail else "issues"

    return {
        "overall": overall,
        "checks": checks,
        "excel_ready": excel_ready,
        "google_ready": google_ready,
    }


def _cache_excel_file(file_bytes: bytes, filename: str) -> str:
    token = uuid.uuid4().hex
    EXCEL_FILE_CACHE[token] = {"file_bytes": file_bytes, "filename": filename}
    return token


def _get_cached_excel_file(token: str) -> tuple[bytes, str]:
    payload = EXCEL_FILE_CACHE.get(token)
    if not payload:
        raise DataLoadError("Excel session expired. Please upload your file again.")

    file_bytes = payload.get("file_bytes")
    filename = payload.get("filename")
    if not isinstance(file_bytes, bytes) or not isinstance(filename, str):
        raise DataLoadError("Excel session data is invalid. Please upload your file again.")

    return file_bytes, filename


def _cache_data_session(headers: list, rows: list, sheet_name: str) -> str:
    """Cache loaded data for analytics dashboard."""
    token = uuid.uuid4().hex
    DATA_SESSION_CACHE[token] = {
        "headers": headers,
        "rows": rows,
        "sheet_name": sheet_name
    }
    return token


def _get_cached_data_session(token: str) -> tuple[list, list, str]:
    """Retrieve cached data for analytics."""
    payload = DATA_SESSION_CACHE.get(token)
    if not payload:
        raise DataLoadError("Data session expired. Please load data again.")
    return payload["headers"], payload["rows"], payload["sheet_name"]


def _default_panel_monitor_form_state() -> dict[str, str]:
    return {
        "host": "",
        "username": "root",
        "poll_interval_sec": "5",
        "process_targets": DEFAULT_PROCESS_TARGETS_TEXT,
    }


def _get_panel_monitor_form_state() -> dict[str, str]:
    saved = session.get("panel_monitor_form")
    defaults = _default_panel_monitor_form_state()
    if not isinstance(saved, dict):
        return defaults
    merged = dict(defaults)
    for key in defaults:
        value = saved.get(key, defaults[key])
        merged[key] = str(value)
    return merged


def _get_all_panel_sessions() -> dict:
    """Return {token: {host}} for every active panel monitor session."""
    sessions = session.get("panel_monitor_sessions")
    if not isinstance(sessions, dict):
        old_token = str(session.get("panel_monitor_token", "")).strip()
        if old_token and PANEL_MONITOR_MANAGER.has_session(old_token):
            form = _get_panel_monitor_form_state()
            sessions = {old_token: {"host": form.get("host", "panel")}}
            session["panel_monitor_sessions"] = sessions
            session.pop("panel_monitor_token", None)
        else:
            sessions = {}
    alive = {t: info for t, info in sessions.items() if PANEL_MONITOR_MANAGER.has_session(t)}
    if len(alive) != len(sessions):
        session["panel_monitor_sessions"] = alive
    return alive


def _get_active_panel_monitor_token() -> str:
    all_sessions = _get_all_panel_sessions()
    if not all_sessions:
        return ""
    active = str(session.get("panel_monitor_active", "")).strip()
    if active in all_sessions:
        return active
    first = next(iter(all_sessions))
    session["panel_monitor_active"] = first
    return first


def _pop_panel_monitor_message() -> tuple[str, str]:
    payload = session.pop("panel_monitor_message", None)
    if not isinstance(payload, dict):
        return "", ""
    return str(payload.get("level", "")), str(payload.get("text", ""))


def _panel_monitor_exports_dir() -> str:
    local_app_data = os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    export_dir = os.path.join(local_app_data, "DataAnalysisViewer", "panel-monitor-exports")
    os.makedirs(export_dir, exist_ok=True)
    return export_dir


def _safe_name(value: str, fallback: str = "panel-monitor") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (value or "").strip()).strip("_")
    return cleaned or fallback


def _build_panel_monitor_export_payload(token: str) -> dict[str, object]:
    snapshot = PANEL_MONITOR_MANAGER.get_session_snapshot(token)
    status = snapshot.get("status", {})
    history = snapshot.get("history", [])
    process_names = [
        target.get("name", "")
        for target in status.get("process_targets", [])
        if isinstance(target, dict) and target.get("name")
    ]
    analysis = build_monitor_analysis(history, process_names)
    return {
        "status": status,
        "history": history,
        "analysis": analysis,
        "latest": history[-1] if history else None,
    }


def _panel_monitor_payload_to_csv(payload: dict[str, object]) -> str:
    status = payload.get("status", {})
    history = payload.get("history", [])
    process_names = [
        target.get("name", "")
        for target in status.get("process_targets", [])
        if isinstance(target, dict) and target.get("name")
    ]

    output = io.StringIO()
    writer = csv.writer(output)
    headers = [
        "timestamp",
        "memory_total_kb",
        "memory_available_kb",
        "memory_used_kb",
        "memory_used_pct",
        "cpu_percent",
        "load_1",
        "load_5",
        "load_15",
        "uptime_seconds",
    ]
    for process_name in process_names:
        headers.extend(
            [
                f"{process_name}_pid",
                f"{process_name}_rss_kb",
                f"{process_name}_pss_kb",
                f"{process_name}_cpu_percent",
                f"{process_name}_thread_count",
                f"{process_name}_fd_count",
            ]
        )
    writer.writerow(headers)

    for sample in history:
        system = sample.get("system", {}) if isinstance(sample, dict) else {}
        row = [
            sample.get("timestamp", "") if isinstance(sample, dict) else "",
            system.get("memory_total_kb", ""),
            system.get("memory_available_kb", ""),
            system.get("memory_used_kb", ""),
            system.get("memory_used_pct", ""),
            system.get("cpu_percent", ""),
            system.get("load_1", ""),
            system.get("load_5", ""),
            system.get("load_15", ""),
            system.get("uptime_seconds", ""),
        ]
        processes = sample.get("processes", {}) if isinstance(sample, dict) else {}
        for process_name in process_names:
            process_data = processes.get(process_name, {}) if isinstance(processes, dict) else {}
            row.extend(
                [
                    process_data.get("pid", ""),
                    process_data.get("rss_kb", ""),
                    process_data.get("pss_kb", ""),
                    process_data.get("cpu_percent", ""),
                    process_data.get("thread_count", ""),
                    process_data.get("fd_count", ""),
                ]
            )
        writer.writerow(row)

    return output.getvalue()


def _panel_monitor_payload_to_html(payload: dict[str, object]) -> str:
    status = payload.get("status", {})
    history = payload.get("history", [])
    return f"""<!DOCTYPE html>
<html lang=\"en\">
<head>
  <meta charset=\"UTF-8\">
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">
  <title>Panel Monitor Report</title>
  <script src=\"https://cdn.plot.ly/plotly-2.35.2.min.js\"></script>
  <style>
    body {{ font-family: Segoe UI, Arial, sans-serif; margin: 24px; background: #f3f6fb; color: #1c2230; }}
    .card {{ background: white; border-radius: 12px; padding: 16px; margin-bottom: 18px; box-shadow: 0 8px 24px rgba(34,55,92,0.08); }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }}
    .metric {{ background: #eef4ff; border-radius: 10px; padding: 12px; }}
    .label {{ font-size: 12px; color: #5f6c80; font-weight: 700; text-transform: uppercase; }}
    .value {{ font-size: 20px; font-weight: 700; margin-top: 6px; }}
    .chart {{ height: 320px; }}
    table {{ width: 100%; border-collapse: collapse; }}
    th, td {{ border: 1px solid #d9e2f0; padding: 8px; text-align: left; }}
    th {{ background: #edf4ff; }}
  </style>
</head>
<body>
  <div class=\"card\">
    <h1>Panel Monitor Report</h1>
    <p>Host: <strong>{status.get('host', '-')}</strong></p>
    <div class=\"grid\">
      <div class=\"metric\"><div class=\"label\">State</div><div class=\"value\">{status.get('state', '-')}</div></div>
      <div class=\"metric\"><div class=\"label\">Samples</div><div class=\"value\">{status.get('sample_count', 0)}</div></div>
      <div class=\"metric\"><div class=\"label\">Started</div><div class=\"value\">{status.get('started_at', '-')}</div></div>
      <div class=\"metric\"><div class=\"label\">Last Sample</div><div class=\"value\">{status.get('last_sample_at', '-')}</div></div>
    </div>
  </div>
  <div class=\"card\"><h2>System Memory Used %</h2><div id=\"memoryChart\" class=\"chart\"></div></div>
  <div class=\"card\"><h2>System CPU %</h2><div id=\"cpuChart\" class=\"chart\"></div></div>
  <div class=\"card\"><h2>Selected Process Memory</h2><div id=\"processChart\" class=\"chart\"></div></div>
  <script>
    const payload = {json.dumps(payload)};
    const history = payload.history || [];
    const processNames = (payload.status?.process_targets || []).map((item) => item.name).filter(Boolean);
    const timestamps = history.map((sample) => sample.timestamp || '');
    Plotly.newPlot('memoryChart', [{{x: timestamps, y: history.map((sample) => Number(sample.system?.memory_used_pct)), mode: 'lines+markers', name: 'Memory Used %'}}], {{margin: {{t: 20}}}});
    Plotly.newPlot('cpuChart', [{{x: timestamps, y: history.map((sample) => Number(sample.system?.cpu_percent)), mode: 'lines+markers', name: 'CPU %'}}], {{margin: {{t: 20}}}});
    Plotly.newPlot('processChart', processNames.map((name) => ({{
      x: timestamps,
      y: history.map((sample) => Number(sample.processes?.[name]?.pss_kb || sample.processes?.[name]?.rss_kb)),
      mode: 'lines+markers',
      name,
    }})), {{margin: {{t: 20}}}});
  </script>
</body>
</html>"""


def _write_panel_monitor_exports(token: str) -> dict[str, str]:
    payload = _build_panel_monitor_export_payload(token)
    status = payload.get("status", {})
    host = _safe_name(str(status.get("host", "panel")), fallback="panel")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"{host}_{timestamp}"
    export_dir = _panel_monitor_exports_dir()
    json_path = os.path.join(export_dir, f"{base_name}.json")
    csv_path = os.path.join(export_dir, f"{base_name}.csv")
    html_path = os.path.join(export_dir, f"{base_name}.html")

    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    with open(csv_path, "w", encoding="utf-8", newline="") as handle:
        handle.write(_panel_monitor_payload_to_csv(payload))
    with open(html_path, "w", encoding="utf-8") as handle:
        handle.write(_panel_monitor_payload_to_html(payload))

    return {"json": json_path, "csv": csv_path, "html": html_path}


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder=_resource_path("templates"),
        static_folder=_resource_path("static"),
    )
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
    app.secret_key = os.getenv("APP_SECRET_KEY", "data-analysis-viewer-dev-key")

    @app.route("/", methods=["GET"])
    def index():
        all_sessions = _get_all_panel_sessions()
        return render_template("hub.html", active_panels=len(all_sessions))

    @app.route("/data-viewer", methods=["GET", "POST"])
    def data_viewer():
        table_headers = []
        table_rows = []
        summary = {}
        error_message = ""
        selected_source = "excel"
        excel_worksheet_name = ""
        excel_header_row = ""
        excel_sheet_names = []
        excel_file_token = ""
        google_worksheet_name = ""
        google_header_row = ""
        google_service_account_file = ""
        sheet_url = ""
        sheet_name = ""
        analytics_token = ""

        if request.method == "POST":
            selected_source = request.form.get("source", "excel")
            excel_worksheet_name = request.form.get("excel_worksheet_name", "").strip()
            excel_header_row = request.form.get("excel_header_row", "").strip()
            excel_file_token = request.form.get("excel_file_token", "").strip()
            google_worksheet_name = request.form.get("worksheet_name", "").strip()
            google_header_row = request.form.get("google_header_row", "").strip()
            google_service_account_file = request.form.get("google_service_account_file", "").strip()
            sheet_url = request.form.get("sheet_url", "").strip()

            try:
                if selected_source == "excel":
                    header_row = int(excel_header_row) if excel_header_row else None
                    uploaded_file = request.files.get("excel_file")
                    if uploaded_file and uploaded_file.filename:
                        file_bytes = uploaded_file.read()
                        filename = uploaded_file.filename
                        if not file_bytes:
                            raise DataLoadError("Uploaded file is empty.")
                        excel_file_token = _cache_excel_file(file_bytes=file_bytes, filename=filename)
                    elif excel_file_token:
                        file_bytes, filename = _get_cached_excel_file(excel_file_token)
                    else:
                        raise DataLoadError("Please upload your Excel file.")

                    excel_sheet_names = list_excel_sheets(file_bytes=file_bytes, filename=filename)
                    table_headers, table_rows, sheet_name = load_from_excel_bytes(
                        file_bytes=file_bytes,
                        filename=filename,
                        worksheet_name=excel_worksheet_name or None,
                        header_row=header_row,
                    )
                    excel_worksheet_name = sheet_name
                else:
                    temp_service_account_path = None
                    service_account_file = (
                        google_service_account_file
                        or os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
                        or None
                    )
                    uploaded_service_account = request.files.get("google_service_account_json")
                    if uploaded_service_account and uploaded_service_account.filename:
                        if not uploaded_service_account.filename.lower().endswith(".json"):
                            raise DataLoadError("Service account file must be a .json file.")
                        payload = uploaded_service_account.read()
                        if not payload:
                            raise DataLoadError("Uploaded service account file is empty.")
                        with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as handle:
                            handle.write(payload)
                            temp_service_account_path = handle.name
                        service_account_file = temp_service_account_path

                    if not sheet_url:
                        raise DataLoadError("Please provide a Google Sheet URL.")

                    header_row = int(google_header_row) if google_header_row else None
                    try:
                        table_headers, table_rows, sheet_name = load_from_google_sheet(
                            sheet_url=sheet_url,
                            worksheet_name=google_worksheet_name or None,
                            service_account_file=service_account_file,
                            header_row=header_row,
                        )
                    finally:
                        if temp_service_account_path and os.path.exists(temp_service_account_path):
                            try:
                                os.remove(temp_service_account_path)
                            except OSError:
                                pass
                
                # Cache data for analytics
                analytics_token = _cache_data_session(table_headers, table_rows, sheet_name)
                
                summary = {
                    "rows": len(table_rows),
                    "columns": len(table_headers),
                    "sheet_name": sheet_name,
                }

                session["last_view"] = {
                    "selected_source": selected_source,
                    "excel_worksheet_name": excel_worksheet_name,
                    "excel_header_row": excel_header_row,
                    "excel_file_token": excel_file_token,
                    "google_worksheet_name": google_worksheet_name,
                    "google_header_row": google_header_row,
                    "google_service_account_file": google_service_account_file,
                    "sheet_url": sheet_url,
                    "analytics_token": analytics_token,
                }

                return redirect(url_for("dashboard", token=analytics_token))
            except DataLoadError as exc:
                error_message = str(exc)
            except ValueError:
                error_message = "Header row must be a whole number (for example: 1, 2, 3)."
            except Exception as exc:
                error_message = f"Unexpected error: {exc}"
        else:
            last_view = session.get("last_view")
            if isinstance(last_view, dict):
                selected_source = str(last_view.get("selected_source", "excel"))
                excel_worksheet_name = str(last_view.get("excel_worksheet_name", ""))
                excel_header_row = str(last_view.get("excel_header_row", ""))
                excel_file_token = str(last_view.get("excel_file_token", ""))
                google_worksheet_name = str(last_view.get("google_worksheet_name", ""))
                google_header_row = str(last_view.get("google_header_row", ""))
                google_service_account_file = str(last_view.get("google_service_account_file", ""))
                sheet_url = str(last_view.get("sheet_url", ""))
                analytics_token = str(last_view.get("analytics_token", ""))

                try:
                    if analytics_token:
                        table_headers, table_rows, sheet_name = _get_cached_data_session(analytics_token)
                        summary = {
                            "rows": len(table_rows),
                            "columns": len(table_headers),
                            "sheet_name": sheet_name,
                        }

                    if selected_source == "excel" and excel_file_token:
                        file_bytes, filename = _get_cached_excel_file(excel_file_token)
                        excel_sheet_names = list_excel_sheets(file_bytes=file_bytes, filename=filename)
                except DataLoadError:
                    session.pop("last_view", None)
                    table_headers = []
                    table_rows = []
                    summary = {}
                    excel_sheet_names = []
                    excel_file_token = ""
                    analytics_token = ""

        return render_template(
            "index.html",
            headers=table_headers,
            rows=table_rows,
            summary=summary,
            error_message=error_message,
            selected_source=selected_source,
            excel_worksheet_name=excel_worksheet_name,
            excel_header_row=excel_header_row,
            excel_sheet_names=excel_sheet_names,
            excel_file_token=excel_file_token,
            sheet_url=sheet_url,
            google_worksheet_name=google_worksheet_name,
            google_header_row=google_header_row,
            google_service_account_file=google_service_account_file,
            analytics_token=analytics_token,
        )

    @app.route("/health", methods=["GET"])
    def health():
        health_data = _health_snapshot()
        first_run = request.args.get("first_run", "0") == "1"
        if first_run and health_data.get("overall") == "ready":
            _mark_first_launch_complete()
            return redirect(url_for("welcome"))
        return render_template("health.html", health=health_data)

    @app.route("/welcome", methods=["GET"])
    def welcome():
        return render_template("welcome.html")

    @app.route("/reset", methods=["POST"])
    def reset():
        session.pop("last_view", None)
        EXCEL_FILE_CACHE.clear()
        DATA_SESSION_CACHE.clear()
        return redirect(url_for("data_viewer"))

    @app.route("/export/bi", methods=["GET"])
    def export_bi_csv():
        """Export loaded dataset as CSV for Power BI/Tableau import."""
        analytics_token = request.args.get("token", "").strip()
        selected_filter_col = request.args.get("filter_col", "").strip()
        filter_value = request.args.get("filter_value", "").strip()

        if not analytics_token:
            return Response("Missing analytics token.", status=400, mimetype="text/plain")

        try:
            headers, rows, sheet_name = _get_cached_data_session(analytics_token)
        except DataLoadError as exc:
            return Response(str(exc), status=400, mimetype="text/plain")

        export_rows = rows
        if selected_filter_col and filter_value and selected_filter_col in headers:
            filter_index = headers.index(selected_filter_col)
            normalized_filter = filter_value.lower()
            export_rows = [
                row
                for row in rows
                if filter_index < len(row) and normalized_filter in str(row[filter_index]).lower()
            ]

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(export_rows)

        base_name = sheet_name or "dataset"
        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", base_name).strip("_") or "dataset"
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{safe_name}_export_{timestamp}.csv"

        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/open-setup-folder", methods=["GET"])
    def open_setup_folder():
        """Open installer output folder in Windows Explorer."""
        analytics_token = request.args.get("token", "").strip()

        setup_path = os.path.join(_config_base_path(), "dist-installer")
        if not os.path.isdir(setup_path):
            setup_path = os.path.join(_config_base_path(), "dist")

        if os.name == "nt":
            try:
                subprocess.Popen(["explorer", setup_path])
            except Exception:
                pass

        if analytics_token:
            return redirect(url_for("dashboard", token=analytics_token))
        return redirect(url_for("data_viewer"))

    @app.route("/panel-monitor", methods=["GET"])
    def panel_monitor():
        all_sessions = _get_all_panel_sessions()
        active_token = _get_active_panel_monitor_token()
        monitor_status = PANEL_MONITOR_MANAGER.get_status(active_token) if active_token else None
        message_level, message_text = _pop_panel_monitor_message()
        return render_template(
            "panel_monitor.html",
            form_state=_get_panel_monitor_form_state(),
            active_token=active_token,
            all_sessions=all_sessions,
            monitor_status=monitor_status or {},
            message_level=message_level,
            message_text=message_text,
        )

    @app.route("/panel-monitor/start", methods=["POST"])
    def start_panel_monitor():
        host = request.form.get("host", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        poll_interval_text = request.form.get("poll_interval_sec", "5").strip()
        process_targets_text = request.form.get("process_targets", DEFAULT_PROCESS_TARGETS_TEXT).strip()

        session["panel_monitor_form"] = {
            "host": host,
            "username": username,
            "poll_interval_sec": poll_interval_text or "5",
            "process_targets": process_targets_text or DEFAULT_PROCESS_TARGETS_TEXT,
        }

        try:
            if not host:
                raise ValueError("Panel IP or hostname is required.")
            if not username:
                raise ValueError("Username is required.")
            if not password:
                raise ValueError("Password is required.")

            poll_interval_sec = max(1, int(poll_interval_text or "5"))
            process_targets = parse_process_targets(process_targets_text or DEFAULT_PROCESS_TARGETS_TEXT)

            token = PANEL_MONITOR_MANAGER.start_session(
                host=host,
                username=username,
                password=password,
                process_targets=process_targets,
                poll_interval_sec=poll_interval_sec,
            )
            all_sessions = _get_all_panel_sessions()
            all_sessions[token] = {"host": host}
            session["panel_monitor_sessions"] = all_sessions
            session["panel_monitor_active"] = token
            session["panel_monitor_message"] = {
                "level": "success",
                "text": f"Started monitoring {host}.",
            }
        except Exception as exc:
            session["panel_monitor_message"] = {
                "level": "error",
                "text": str(exc),
            }

        return redirect(url_for("panel_monitor"))

    @app.route("/panel-monitor/stop", methods=["POST"])
    def stop_panel_monitor():
        token = request.form.get("token", "").strip() or _get_active_panel_monitor_token()
        if token:
            PANEL_MONITOR_MANAGER.stop_session(token)
            all_sessions = _get_all_panel_sessions()
            all_sessions.pop(token, None)
            session["panel_monitor_sessions"] = all_sessions
            if str(session.get("panel_monitor_active", "")) == token:
                session["panel_monitor_active"] = next(iter(all_sessions), "")
            session["panel_monitor_message"] = {
                "level": "success",
                "text": "Stopped the live monitor session.",
            }
        return redirect(url_for("panel_monitor"))

    @app.route("/panel-monitor/switch", methods=["POST"])
    def switch_panel_monitor():
        token = request.form.get("token", "").strip()
        if token and PANEL_MONITOR_MANAGER.has_session(token):
            session["panel_monitor_active"] = token
        return redirect(url_for("panel_monitor"))

    @app.route("/panel-monitor/targets", methods=["POST"])
    def update_panel_monitor_targets():
        token = _get_active_panel_monitor_token()
        if not token:
            session["panel_monitor_message"] = {
                "level": "error",
                "text": "Start a monitor session before selecting processes.",
            }
            return redirect(url_for("panel_monitor"))

        process_targets_text = request.form.get("process_targets", "").strip()
        try:
            process_targets = parse_process_targets(process_targets_text)
            PANEL_MONITOR_MANAGER.update_process_targets(token, process_targets)
            panel_form = _get_panel_monitor_form_state()
            panel_form["process_targets"] = process_targets_text
            session["panel_monitor_form"] = panel_form
            session["panel_monitor_message"] = {
                "level": "success",
                "text": "Updated monitored processes for the active session.",
            }
        except Exception as exc:
            session["panel_monitor_message"] = {
                "level": "error",
                "text": str(exc),
            }

        return redirect(url_for("panel_monitor"))

    @app.route("/api/panel-monitor/history", methods=["GET"])
    def panel_monitor_history():
        token = request.args.get("token", "").strip() or _get_active_panel_monitor_token()
        if not token or not PANEL_MONITOR_MANAGER.has_session(token):
            return jsonify({"error": "No active panel monitor session."}), 404

        try:
            limit = max(10, min(100000, int(request.args.get("limit", "2000"))))
        except ValueError:
            limit = 2000

        payload = PANEL_MONITOR_MANAGER.get_history(token, limit=limit)
        status = payload.get("status", {})
        history = payload.get("history", [])
        process_names = [
            target.get("name", "")
            for target in status.get("process_targets", [])
            if isinstance(target, dict) and target.get("name")
        ]
        analysis = build_monitor_analysis(history, process_names)

        return jsonify(
            {
                "status": status,
                "history": history,
                "analysis": analysis,
                "latest": history[-1] if history else None,
            }
        )

    @app.route("/panel-monitor/export", methods=["GET"])
    def export_panel_monitor_session():
        token = request.args.get("token", "").strip() or _get_active_panel_monitor_token()
        export_format = request.args.get("format", "html").strip().lower()
        if not token or not PANEL_MONITOR_MANAGER.has_session(token):
            return Response("No active panel monitor session.", status=404, mimetype="text/plain")

        payload = _build_panel_monitor_export_payload(token)
        host = _safe_name(str(payload.get("status", {}).get("host", "panel")), fallback="panel")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base_name = f"{host}_{timestamp}"

        if export_format == "json":
            return Response(
                json.dumps(payload, indent=2),
                mimetype="application/json",
                headers={"Content-Disposition": f'attachment; filename="{base_name}.json"'},
            )
        if export_format == "csv":
            return Response(
                _panel_monitor_payload_to_csv(payload),
                mimetype="text/csv",
                headers={"Content-Disposition": f'attachment; filename="{base_name}.csv"'},
            )

        return Response(
            _panel_monitor_payload_to_html(payload),
            mimetype="text/html",
            headers={"Content-Disposition": f'attachment; filename="{base_name}.html"'},
        )

    @app.route("/panel-monitor/open-export-folder", methods=["GET"])
    def open_panel_monitor_export_folder():
        token = request.args.get("token", "").strip()
        export_dir = _panel_monitor_exports_dir()

        if os.name == "nt":
            try:
                subprocess.Popen(["explorer", export_dir])
            except Exception:
                pass

        if token and PANEL_MONITOR_MANAGER.has_session(token):
            return redirect(url_for("panel_monitor"))
        return redirect(url_for("panel_monitor"))

    def _handle_custom_analytics(headers, rows, custom_numeric_str, custom_categorical_str, row_start_str, row_end_str):
        """Generate custom charts for user-selected columns and row ranges."""
        try:
            from flask import jsonify
            from services.analytics import (
                get_numeric_distribution,
                get_pie_chart,
                get_multi_series_line_chart,
            )

            custom_charts = {}
            
            # Parse selected columns
            numeric_cols = [col.strip() for col in custom_numeric_str.split(",") if col.strip()]
            categorical_cols = [col.strip() for col in custom_categorical_str.split(",") if col.strip()]
            
            # Parse row range
            filtered_rows = rows
            try:
                row_start = int(row_start_str) - 1 if row_start_str else 0
                row_end = int(row_end_str) if row_end_str else len(rows)
                row_start = max(0, row_start)
                row_end = min(len(rows), row_end)
                if row_start < row_end:
                    filtered_rows = rows[row_start:row_end]
            except (ValueError, TypeError):
                pass  # Use all rows if parsing fails
            
            if not filtered_rows:
                return jsonify({"error": "No rows in selected range"})
            
            # Generate charts for selected numeric columns
            for idx, col in enumerate(numeric_cols):
                if col in headers:
                    chart = get_numeric_distribution(headers, filtered_rows, col, bins=20)
                    if chart:
                        custom_charts[f"numeric_{idx}_{col}"] = chart
            
            # Generate charts for selected categorical columns
            for idx, col in enumerate(categorical_cols):
                if col in headers:
                    chart = get_pie_chart(headers, filtered_rows, col, top_n=10)
                    if chart:
                        custom_charts[f"categorical_{idx}_{col}"] = chart
            
            # Generate trend chart if multiple numeric columns selected
            if len(numeric_cols) > 1:
                valid_numeric = [col for col in numeric_cols if col in headers]
                if valid_numeric:
                    trend_chart = get_multi_series_line_chart(headers, filtered_rows, numeric_cols=valid_numeric, limit_to=200)
                    if trend_chart:
                        custom_charts["multi_trend"] = trend_chart
            
            return jsonify({"charts": custom_charts})
            
        except Exception as e:
            from flask import jsonify
            return jsonify({"error": f"Failed to generate charts: {str(e)}"})

    @app.route("/dashboard", methods=["GET"])
    def dashboard():
        """Analytics and visualization dashboard."""
        analytics_token = request.args.get("token", "").strip()
        error_message = ""
        overview_metrics = {}
        summary_stats = {}
        charts = {}
        numeric_cols: list[str] = []
        categorical_cols: list[str] = []
        filter_columns: list[str] = []
        selected_numeric_col = request.args.get("numeric_col", "").strip()
        selected_category_col = request.args.get("category_col", "").strip()
        selected_filter_col = request.args.get("filter_col", "").strip()
        filter_value = request.args.get("filter_value", "").strip()
        selected_detail_cols = [item for item in request.args.getlist("detail_cols") if item.strip()]
        preview_headers: list[str] = []
        preview_rows: list[list[object]] = []
        filtered_row_count = 0
        top_n = max(3, min(30, int(request.args.get("top_n", "10"))))
        trend_limit = max(20, min(500, int(request.args.get("trend_limit", "100"))))
        detail_limit = max(5, min(200, int(request.args.get("detail_limit", "25"))))
        raw_headers: list[str] = []
        raw_rows: list[list[object]] = []

        def _is_numeric_like(value: object) -> bool:
            if value is None:
                return False
            raw = str(value).strip()
            if not raw:
                return False
            try:
                float(raw.replace(",", ""))
                return True
            except ValueError:
                return False

        def _split_column_types(headers_value: list[str], rows_value: list[list[object]]) -> tuple[list[str], list[str]]:
            numbers: list[str] = []
            categories: list[str] = []
            sample_size = min(len(rows_value), 150)
            for idx, header in enumerate(headers_value):
                sample_values = [
                    rows_value[row_index][idx]
                    for row_index in range(sample_size)
                    if idx < len(rows_value[row_index]) and str(rows_value[row_index][idx]).strip()
                ]
                if not sample_values:
                    categories.append(header)
                    continue
                numeric_hits = sum(1 for value in sample_values if _is_numeric_like(value))
                ratio = numeric_hits / len(sample_values)
                if ratio >= 0.6:
                    numbers.append(header)
                else:
                    categories.append(header)
            return numbers, categories

        try:
            try:
                from services.analytics import (
                    get_correlation_heatmap,
                    get_multi_series_line_chart,
                    get_numeric_comparison_chart,
                    get_numeric_distribution,
                    get_overview_metrics,
                    get_pie_chart,
                    get_summary_statistics,
                    get_top_categories_animated_chart,
                )
            except Exception:
                raise DataLoadError(
                    "Analytics dependencies are missing. Re-run Build-Standalone.bat or install requirements.txt."
                )

            if not analytics_token:
                raise DataLoadError("No data loaded. Please load a dataset first.")
            
            headers, rows, sheet_name = _get_cached_data_session(analytics_token)
            raw_headers = list(headers)
            raw_rows = list(rows)
            filter_columns = list(headers)
            numeric_cols, categorical_cols = _split_column_types(headers, rows)

            # Handle custom analytics mode (AJAX request)
            custom_mode = request.args.get("custom_mode", "0") == "1"
            if custom_mode:
                return _handle_custom_analytics(
                    headers, rows, 
                    request.args.get("custom_numeric", ""),
                    request.args.get("custom_categorical", ""),
                    request.args.get("row_start", ""),
                    request.args.get("row_end", "")
                )

            if not selected_numeric_col and numeric_cols:
                selected_numeric_col = numeric_cols[0]
            if selected_numeric_col and selected_numeric_col not in numeric_cols:
                selected_numeric_col = numeric_cols[0] if numeric_cols else ""

            if not selected_category_col and categorical_cols:
                selected_category_col = categorical_cols[0]
            if selected_category_col and selected_category_col not in categorical_cols:
                selected_category_col = categorical_cols[0] if categorical_cols else ""

            if selected_filter_col and selected_filter_col not in filter_columns:
                selected_filter_col = ""

            filtered_rows = rows
            if selected_filter_col and filter_value:
                filter_index = headers.index(selected_filter_col)
                normalized_filter = filter_value.lower()
                filtered_rows = [
                    row
                    for row in rows
                    if filter_index < len(row) and normalized_filter in str(row[filter_index]).lower()
                ]

            filtered_row_count = len(filtered_rows)
            if not filtered_rows:
                raise DataLoadError("No rows match your selected filters. Adjust filters and try again.")
            
            # Generate overview metrics
            overview_metrics = get_overview_metrics(headers, filtered_rows)
            
            # Generate summary statistics
            summary_stats = get_summary_statistics(headers, filtered_rows)
            
            # Generate charts
            charts["overview"] = {
                "title": "Dataset Overview",
                "metrics": overview_metrics,
                "sheet_name": sheet_name
            }
            
            if selected_numeric_col:
                dist_chart = get_numeric_distribution(headers, filtered_rows, selected_numeric_col, bins=20)
                if dist_chart:
                    charts["distribution"] = dist_chart
            
            if selected_category_col:
                top_cat_chart = get_top_categories_animated_chart(headers, filtered_rows, selected_category_col, top_n=top_n)
                if top_cat_chart:
                    charts["top_categories"] = top_cat_chart
                
                pie_chart = get_pie_chart(headers, filtered_rows, selected_category_col, top_n=min(12, top_n))
                if pie_chart:
                    charts["pie_chart"] = pie_chart
            
            corr_chart = get_correlation_heatmap(headers, filtered_rows)
            if corr_chart:
                charts["correlation"] = corr_chart
            
            selected_line_cols = [selected_numeric_col] if selected_numeric_col else None
            line_chart = get_multi_series_line_chart(headers, filtered_rows, numeric_cols=selected_line_cols, limit_to=trend_limit)
            if line_chart:
                charts["trends"] = line_chart
            
            if selected_numeric_col and selected_category_col:
                comparison_chart = get_numeric_comparison_chart(headers, filtered_rows, selected_numeric_col, selected_category_col)
                if comparison_chart:
                    charts["comparison"] = comparison_chart

            if not selected_detail_cols:
                selected_detail_cols = headers[: min(6, len(headers))]

            detail_indexes = [headers.index(column) for column in selected_detail_cols if column in headers]
            preview_headers = [headers[index] for index in detail_indexes]
            preview_rows = [
                [row[index] if index < len(row) else "" for index in detail_indexes]
                for row in filtered_rows[:detail_limit]
            ]
            
        except DataLoadError as exc:
            error_message = str(exc)
        except Exception as exc:
            error_message = f"Error generating analytics: {exc}"

        return render_template(
            "dashboard.html",
            analytics_token=analytics_token,
            overview_metrics=overview_metrics,
            summary_stats=summary_stats,
            charts=charts,
            numeric_cols=numeric_cols,
            categorical_cols=categorical_cols,
            filter_columns=filter_columns,
            selected_numeric_col=selected_numeric_col,
            selected_category_col=selected_category_col,
            selected_filter_col=selected_filter_col,
            filter_value=filter_value,
            selected_detail_cols=selected_detail_cols,
            preview_headers=preview_headers,
            preview_rows=preview_rows,
            filtered_row_count=filtered_row_count,
            top_n=top_n,
            trend_limit=trend_limit,
            detail_limit=detail_limit,
            raw_headers=raw_headers,
            raw_rows=raw_rows,
            error_message=error_message,
        )

    return app


app = create_app()


if __name__ == "__main__":
    host = os.getenv("APP_HOST", "127.0.0.1")
    port = int(os.getenv("APP_PORT", "5000"))
    open_browser = os.getenv("OPEN_BROWSER", "1") == "1"
    if open_browser:
        target_path = "/health?first_run=1" if _is_first_launch() else "/"
        Timer(1.0, lambda: webbrowser.open(f"http://{host}:{port}{target_path}")).start()
    app.run(host=host, port=port, debug=False, use_reloader=False)