import os
import sys
import uuid
import webbrowser
import json
import html
import csv
import io
import re
import socket
import subprocess
import tempfile
import shutil
import zipfile
from threading import Timer
from datetime import datetime

from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for
from dotenv import load_dotenv
from werkzeug.exceptions import RequestEntityTooLarge
try:
    from waitress import serve as waitress_serve
except Exception:
    waitress_serve = None

from services.api_explorer import (
    ApiExplorerError,
    execute_api_request,
    get_default_eagle_api_presets,
    parse_postman_collection_bytes,
)
from services.data_loader import (
    DataLoadError,
    list_excel_sheets,
    load_from_excel_bytes,
    load_from_google_sheet,
)
from services.database_compare import DatabaseCompareError, analyze_database_pair, parse_key_override_text
from services.malloc_track_parser import (
    KNOWN_MALLOC_TRACK_ARTIFACTS,
    MallocTrackError,
    apply_symbol_resolution,
    canonical_artifact_key,
    collect_resolvable_addresses,
    is_symbol_binary_name,
    parse_malloc_track_artifacts,
)
from services.malloc_track_resolver import resolve_addresses
from services.panel_analytics import build_monitor_analysis
from services.panel_monitor import (
    DEFAULT_PROCESS_TARGETS_TEXT,
    PanelMonitorManager,
    parse_process_targets,
)


load_dotenv()
EXCEL_FILE_CACHE: dict[str, dict[str, object]] = {}
DATA_SESSION_CACHE: dict[str, dict[str, object]] = {}  # Store headers and rows for analytics
DATABASE_COMPARE_RUN_CACHE: dict[str, dict[str, object]] = {}
MALLOC_TRACK_RUN_CACHE: dict[str, dict[str, object]] = {}
PANEL_MONITOR_MANAGER = PanelMonitorManager()

DEFAULT_SERVER_SETTINGS = {
    "host": "0.0.0.0",
    "port": "5000",
    "threads": "8",
    "open_browser": "1",
}


def _unique_preserve_order(values: list[str]) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        unique.append(value)
    return unique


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


def _state_dir() -> str:
    local_app_data = os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    state_dir = os.path.join(local_app_data, "DataAnalysisViewer")
    os.makedirs(state_dir, exist_ok=True)
    return state_dir


def _server_settings_path() -> str:
    return os.path.join(_state_dir(), "server-settings.json")


def _load_server_settings() -> dict[str, str]:
    settings = dict(DEFAULT_SERVER_SETTINGS)
    try:
        with open(_server_settings_path(), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict):
            for key in settings:
                value = payload.get(key)
                if value is not None:
                    settings[key] = str(value)
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return settings


def _save_server_settings(settings: dict[str, str]) -> None:
    with open(_server_settings_path(), "w", encoding="utf-8") as handle:
        json.dump(settings, handle, indent=2)


def _use_saved_server_settings() -> bool:
    return (os.getenv("APP_USE_SAVED_SERVER_SETTINGS", "0") or "0").strip() == "1"


def _saved_setting_value(key: str, fallback: str) -> str:
    if not _use_saved_server_settings():
        return fallback
    return _load_server_settings().get(key, fallback)


def _resolve_runtime_port() -> int:
    try:
        raw_port = os.getenv("APP_PORT")
        if raw_port is None:
            raw_port = _saved_setting_value("port", DEFAULT_SERVER_SETTINGS["port"])
        return max(1, min(65535, int(raw_port or DEFAULT_SERVER_SETTINGS["port"])))
    except ValueError:
        return 5000


def _resolve_runtime_host() -> str:
    raw_host = os.getenv("APP_HOST")
    if raw_host is None:
        raw_host = _saved_setting_value("host", "127.0.0.1")
    return (raw_host or "127.0.0.1").strip() or "127.0.0.1"


def _resolve_server_mode() -> str:
    return (os.getenv("APP_SERVER", "waitress") or "waitress").strip().lower() or "waitress"


def _resolve_runtime_threads() -> int:
    try:
        raw_threads = os.getenv("APP_THREADS")
        if raw_threads is None:
            raw_threads = _saved_setting_value("threads", DEFAULT_SERVER_SETTINGS["threads"])
        return max(1, min(64, int(raw_threads or DEFAULT_SERVER_SETTINGS["threads"])))
    except ValueError:
        return int(DEFAULT_SERVER_SETTINGS["threads"])


def _resolve_open_browser() -> bool:
    raw_value = os.getenv("OPEN_BROWSER")
    if raw_value is None:
        raw_value = _saved_setting_value("open_browser", "1")
    return (raw_value or "1").strip() == "1"


def _resolve_max_upload_bytes() -> int:
    default_mb = 128
    raw_value = (os.getenv("APP_MAX_UPLOAD_MB", str(default_mb)) or str(default_mb)).strip()
    try:
        max_mb = int(raw_value)
    except ValueError:
        max_mb = default_mb
    max_mb = max(20, min(512, max_mb))
    return max_mb * 1024 * 1024


def _format_upload_limit(max_bytes: int) -> str:
    if max_bytes >= 1024 * 1024:
        return f"{max(1, round(max_bytes / (1024 * 1024)))} MB"
    if max_bytes >= 1024:
        return f"{max(1, round(max_bytes / 1024))} KB"
    return f"{max(1, max_bytes)} bytes"


def _browser_host(host: str) -> str:
    return "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host


def _collect_local_ipv4_addresses() -> list[str]:
    addresses: list[str] = ["127.0.0.1"]
    host_candidates = [socket.gethostname(), socket.getfqdn()]

    for candidate in host_candidates:
        if not candidate:
            continue
        try:
            addresses.extend(socket.gethostbyname_ex(candidate)[2])
        except OSError:
            pass

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            addresses.append(sock.getsockname()[0])
    except OSError:
        pass

    filtered = [address for address in addresses if address and address != "0.0.0.0" and not address.startswith("169.254.")]
    return _unique_preserve_order(filtered)


def _build_access_urls(host: str, port: int) -> tuple[list[str], str]:
    bind_all = host in {"0.0.0.0", "::"}
    access_hosts = [_browser_host(host)]
    if bind_all:
        access_hosts.extend(_collect_local_ipv4_addresses())
    elif host not in {"127.0.0.1", "localhost"}:
        access_hosts.append(host)

    access_urls = [f"http://{address}:{port}" for address in _unique_preserve_order(access_hosts)]
    preferred_url = next((url for url in access_urls if "127.0.0.1" not in url), access_urls[0] if access_urls else "")
    return access_urls, preferred_url


def _server_runtime_info() -> dict[str, object]:
    host = _resolve_runtime_host()
    port = _resolve_runtime_port()
    bind_all = host in {"0.0.0.0", "::"}
    access_urls, preferred_url = _build_access_urls(host, port)
    settings = _load_server_settings()
    configured_port = max(1, min(65535, int(settings.get("port", DEFAULT_SERVER_SETTINGS["port"]) or DEFAULT_SERVER_SETTINGS["port"])))
    configured_urls, configured_preferred_url = _build_access_urls(settings.get("host", DEFAULT_SERVER_SETTINGS["host"]), configured_port)

    return {
        "host": host,
        "port": port,
        "threads": _resolve_runtime_threads(),
        "server_mode": _resolve_server_mode(),
        "bind_all": bind_all,
        "lan_ready": bind_all,
        "access_urls": access_urls,
        "preferred_url": preferred_url,
        "saved_settings": settings,
        "configured_access_urls": configured_urls,
        "configured_preferred_url": configured_preferred_url,
    }


def _resolve_config_path(path_value: str) -> str:
    expanded = os.path.expandvars(os.path.expanduser(path_value))
    if os.path.isabs(expanded):
        return expanded
    return os.path.abspath(os.path.join(_config_base_path(), expanded))


def _first_run_marker_path() -> str:
    return os.path.join(_state_dir(), "first-run-complete")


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


def _database_compare_runs_dir() -> str:
    runs_dir = os.path.join(_state_dir(), "database-compare-runs")
    os.makedirs(runs_dir, exist_ok=True)
    return runs_dir


def _database_compare_run_dir(token: str) -> str:
    run_dir = os.path.join(_database_compare_runs_dir(), token)
    os.makedirs(run_dir, exist_ok=True)
    return run_dir


def _database_compare_payload_path(token: str) -> str:
    return os.path.join(_database_compare_run_dir(token), "parsed-run.json")


def _database_compare_manifest_path(token: str) -> str:
    return os.path.join(_database_compare_run_dir(token), "run-manifest.json")


def _database_compare_database_path(token: str, slot: str) -> str:
    return os.path.join(_database_compare_run_dir(token), f"{slot}.sqlite")


def _cache_database_compare_run(token: str, payload: dict[str, object]) -> None:
    DATABASE_COMPARE_RUN_CACHE[token] = payload
    with open(_database_compare_payload_path(token), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def _get_cached_database_compare_run(token: str) -> dict[str, object]:
    payload = DATABASE_COMPARE_RUN_CACHE.get(token)
    if payload:
        return payload

    payload_path = _database_compare_payload_path(token)
    if not os.path.isfile(payload_path):
        raise DatabaseCompareError("Database compare run expired. Upload the SQLite files again.")

    with open(payload_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    DATABASE_COMPARE_RUN_CACHE[token] = payload
    return payload


def _write_database_compare_manifest(token: str, payload: dict[str, object]) -> None:
    with open(_database_compare_manifest_path(token), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def _load_database_compare_manifest(token: str) -> dict[str, object]:
    manifest_path = _database_compare_manifest_path(token)
    if not os.path.isfile(manifest_path):
        raise DatabaseCompareError("Saved database compare run metadata is missing. Upload the SQLite files again.")
    with open(manifest_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise DatabaseCompareError("Saved database compare run metadata is invalid. Upload the SQLite files again.")
    return payload


def _pop_database_compare_message() -> tuple[str, str]:
    payload = session.pop("database_compare_message", None)
    if not isinstance(payload, dict):
        return "", ""
    return str(payload.get("level", "")), str(payload.get("text", ""))


def _malloc_track_runs_dir() -> str:
    runs_dir = os.path.join(_state_dir(), "malloc-track-runs")
    os.makedirs(runs_dir, exist_ok=True)
    return runs_dir


def _malloc_track_run_dir(token: str) -> str:
    run_dir = os.path.join(_malloc_track_runs_dir(), token)
    os.makedirs(run_dir, exist_ok=True)
    return run_dir


def _malloc_track_payload_path(token: str) -> str:
    return os.path.join(_malloc_track_run_dir(token), "parsed-run.json")


def _cache_malloc_track_run(token: str, payload: dict[str, object]) -> None:
    MALLOC_TRACK_RUN_CACHE[token] = payload
    with open(_malloc_track_payload_path(token), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def _get_cached_malloc_track_run(token: str) -> dict[str, object]:
    payload = MALLOC_TRACK_RUN_CACHE.get(token)
    if payload:
        return payload

    payload_path = _malloc_track_payload_path(token)
    if not os.path.isfile(payload_path):
        raise MallocTrackError("Leak analysis run expired. Upload the malloc_track bundle again.")

    with open(payload_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    MALLOC_TRACK_RUN_CACHE[token] = payload
    return payload


def _pop_malloc_track_message() -> tuple[str, str]:
    payload = session.pop("malloc_track_message", None)
    if not isinstance(payload, dict):
        return "", ""
    return str(payload.get("level", "")), str(payload.get("text", ""))


def _write_upload_bytes(file_path: str, content: bytes) -> None:
    with open(file_path, "wb") as handle:
        handle.write(content)


def _refresh_database_compare_run(token: str, search_term: str, key_override_text: str | None = None) -> dict[str, object]:
    manifest = _load_database_compare_manifest(token)
    database_a_path = _database_compare_database_path(token, "database_a")
    database_b_path = _database_compare_database_path(token, "database_b")
    if not os.path.isfile(database_a_path) or not os.path.isfile(database_b_path):
        raise DatabaseCompareError("Saved SQLite files are missing for this compare run. Upload both files again.")

    if key_override_text is None:
        key_override_text = str(manifest.get("key_override_text", "") or "")

    key_overrides = parse_key_override_text(key_override_text)

    payload = analyze_database_pair(
        database_a_path,
        database_b_path,
        database_a_name=str(manifest.get("database_a_name", "") or "database_a.sqlite"),
        database_b_name=str(manifest.get("database_b_name", "") or "database_b.sqlite"),
        search_term=search_term,
        key_overrides=key_overrides,
    )
    _cache_database_compare_run(token, payload)
    manifest["search_term"] = search_term
    manifest["key_override_text"] = key_override_text
    _write_database_compare_manifest(token, manifest)
    return payload


def _create_database_compare_run(
    database_a_upload: object,
    database_b_upload: object,
    search_term: str,
    key_override_text: str,
) -> str:
    if not getattr(database_a_upload, "filename", ""):
        raise DatabaseCompareError("Upload the first SQLite database before running compare.")
    if not getattr(database_b_upload, "filename", ""):
        raise DatabaseCompareError("Upload the second SQLite database before running compare.")

    database_a_bytes = database_a_upload.read()
    database_b_bytes = database_b_upload.read()
    if not database_a_bytes:
        raise DatabaseCompareError("The first uploaded database file is empty.")
    if not database_b_bytes:
        raise DatabaseCompareError("The second uploaded database file is empty.")

    parse_key_override_text(key_override_text)

    token = uuid.uuid4().hex
    database_a_path = _database_compare_database_path(token, "database_a")
    database_b_path = _database_compare_database_path(token, "database_b")
    _write_upload_bytes(database_a_path, database_a_bytes)
    _write_upload_bytes(database_b_path, database_b_bytes)

    _write_database_compare_manifest(
        token,
        {
            "database_a_name": str(getattr(database_a_upload, "filename", "") or "database_a.sqlite"),
            "database_b_name": str(getattr(database_b_upload, "filename", "") or "database_b.sqlite"),
            "search_term": search_term,
            "key_override_text": key_override_text,
        },
    )

    _refresh_database_compare_run(token, search_term, key_override_text)
    return token


def _load_malloc_track_artifacts_from_run_dir(run_dir: str) -> tuple[dict[str, str], str]:
    raw_artifacts: dict[str, str] = {}
    for artifact_key, file_name in KNOWN_MALLOC_TRACK_ARTIFACTS.items():
        file_path = os.path.join(run_dir, file_name)
        if not os.path.isfile(file_path):
            continue
        with open(file_path, "r", encoding="utf-8", errors="replace") as handle:
            raw_artifacts[artifact_key] = handle.read()

    binary_path = ""
    for candidate_name in ["Eagle_Main_unstripped", "Eagle_Main"]:
        candidate_path = os.path.join(run_dir, candidate_name)
        if os.path.isfile(candidate_path):
            binary_path = candidate_path
            break
    return raw_artifacts, binary_path


def _create_malloc_track_run(upload_archive: object, uploaded_files: list[object], symbol_binary: object) -> str:
    token = uuid.uuid4().hex
    run_dir = _malloc_track_run_dir(token)
    found_any_artifact = False
    binary_path = ""

    if getattr(upload_archive, "filename", ""):
        archive_bytes = upload_archive.read()
        if not archive_bytes:
            raise MallocTrackError("The uploaded ZIP archive is empty.")
        try:
            archive = zipfile.ZipFile(io.BytesIO(archive_bytes))
        except zipfile.BadZipFile as exc:
            raise MallocTrackError("Upload a valid ZIP archive that contains malloc_track artifacts.") from exc

        for member in archive.infolist():
            if member.is_dir():
                continue
            base_name = os.path.basename(member.filename)
            artifact_key = canonical_artifact_key(base_name)
            member_is_binary = is_symbol_binary_name(base_name)
            if not artifact_key and not member_is_binary:
                continue
            member_bytes = archive.read(member)
            if not member_bytes:
                continue
            if artifact_key:
                target_path = os.path.join(run_dir, KNOWN_MALLOC_TRACK_ARTIFACTS[artifact_key])
                _write_upload_bytes(target_path, member_bytes)
                found_any_artifact = True
            elif member_is_binary:
                binary_path = os.path.join(run_dir, "Eagle_Main_unstripped")
                _write_upload_bytes(binary_path, member_bytes)

    for uploaded_file in uploaded_files:
        if not getattr(uploaded_file, "filename", ""):
            continue
        file_bytes = uploaded_file.read()
        if not file_bytes:
            continue
        artifact_key = canonical_artifact_key(uploaded_file.filename)
        if not artifact_key:
            continue
        target_path = os.path.join(run_dir, KNOWN_MALLOC_TRACK_ARTIFACTS[artifact_key])
        _write_upload_bytes(target_path, file_bytes)
        found_any_artifact = True

    if getattr(symbol_binary, "filename", ""):
        symbol_bytes = symbol_binary.read()
        if symbol_bytes:
            binary_path = os.path.join(run_dir, "Eagle_Main_unstripped")
            _write_upload_bytes(binary_path, symbol_bytes)

    if not found_any_artifact:
        raise MallocTrackError(
            "Upload a malloc_track ZIP archive or one or more malloc_track text files before running analysis."
        )

    raw_artifacts, saved_binary_path = _load_malloc_track_artifacts_from_run_dir(run_dir)
    binary_path = binary_path or saved_binary_path

    payload = parse_malloc_track_artifacts(raw_artifacts)
    resolvable_addresses = collect_resolvable_addresses(payload)
    symbols, resolution = resolve_addresses(
        resolvable_addresses,
        binary_path,
        int(payload.get("maps", {}).get("pie_base", 0) or 0),
    )
    payload = apply_symbol_resolution(payload, symbols, resolution)
    payload["uploaded_binary_name"] = os.path.basename(binary_path) if binary_path else ""
    _cache_malloc_track_run(token, payload)
    return token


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


def _pop_diagnostics_message() -> tuple[str, str]:
    payload = session.pop("diagnostics_message", None)
    if not isinstance(payload, dict):
        return "", ""
    return str(payload.get("level", "")), str(payload.get("text", ""))


def _pop_server_message() -> tuple[str, str]:
    payload = session.pop("server_message", None)
    if not isinstance(payload, dict):
        return "", ""
    return str(payload.get("level", "")), str(payload.get("text", ""))


def _validate_server_settings(form_data: dict[str, str]) -> dict[str, str]:
    host = str(form_data.get("host", DEFAULT_SERVER_SETTINGS["host"]) or DEFAULT_SERVER_SETTINGS["host"]).strip() or DEFAULT_SERVER_SETTINGS["host"]
    port = max(1, min(65535, int(str(form_data.get("port", DEFAULT_SERVER_SETTINGS["port"]) or DEFAULT_SERVER_SETTINGS["port"]))))
    threads = max(1, min(64, int(str(form_data.get("threads", DEFAULT_SERVER_SETTINGS["threads"]) or DEFAULT_SERVER_SETTINGS["threads"]))))
    open_browser = "1" if str(form_data.get("open_browser", "0")) == "1" else "0"
    return {
        "host": host,
        "port": str(port),
        "threads": str(threads),
        "open_browser": open_browser,
    }


def _launch_hosted_server_process(settings: dict[str, str]) -> None:
    env = os.environ.copy()
    env.update(
        {
            "APP_USE_SAVED_SERVER_SETTINGS": "1",
            "APP_SERVER": "waitress",
            "APP_HOST": settings["host"],
            "APP_PORT": settings["port"],
            "APP_THREADS": settings["threads"],
            "OPEN_BROWSER": settings["open_browser"],
        }
    )

    creation_flags = 0
    creation_flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    creation_flags |= getattr(subprocess, "DETACHED_PROCESS", 0)

    if getattr(sys, "frozen", False):
        command = [sys.executable]
    else:
        venv_python = os.path.join(_config_base_path(), ".venv", "Scripts", "python.exe")
        python_executable = venv_python if os.path.isfile(venv_python) else sys.executable
        command = [python_executable, os.path.join(_config_base_path(), "app.py")]

    subprocess.Popen(
        command,
        cwd=_config_base_path(),
        env=env,
        creationflags=creation_flags,
        close_fds=False,
    )


def _load_api_explorer_presets() -> list[dict[str, object]]:
    return get_default_eagle_api_presets()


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


def _collect_panel_monitor_process_entries(payload: dict[str, object]) -> list[dict[str, object]]:
    latest = payload.get("latest") or {}
    entries: list[dict[str, object]] = []
    seen_pids: set[int] = set()

    available_processes = latest.get("available_processes", []) if isinstance(latest, dict) else []
    for process in available_processes:
        if not isinstance(process, dict):
            continue
        pid = process.get("pid")
        if not isinstance(pid, int) or pid in seen_pids:
            continue
        seen_pids.add(pid)
        entries.append(
            {
                "pid": pid,
                "name": process.get("command") or f"pid_{pid}",
                "command": process.get("command") or "",
                "args": process.get("args") or "",
            }
        )

    latest_processes = latest.get("processes", {}) if isinstance(latest, dict) else {}
    if isinstance(latest_processes, dict):
        for process_name, process_data in latest_processes.items():
            if not isinstance(process_data, dict):
                continue
            pid = process_data.get("pid")
            if not isinstance(pid, int) or pid in seen_pids:
                continue
            seen_pids.add(pid)
            entries.append(
                {
                    "pid": pid,
                    "name": process_name,
                    "command": process_data.get("command") or process_name,
                    "args": process_data.get("command") or process_name,
                }
            )

    return entries


def _panel_monitor_payload_to_zip_bytes(token: str, payload: dict[str, object]) -> bytes:
    artifact_bundle: dict[str, object]
    try:
        artifact_bundle = PANEL_MONITOR_MANAGER.collect_process_artifacts(
            token,
            _collect_panel_monitor_process_entries(payload),
        )
    except Exception as exc:
        artifact_bundle = {
            "host": payload.get("status", {}).get("host", ""),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "error": str(exc),
            "process_artifacts": [],
        }

    latest = payload.get("latest") if isinstance(payload.get("latest"), dict) else {}
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("summary/payload.json", json.dumps(payload, indent=2))
        archive.writestr("summary/telemetry.csv", _panel_monitor_payload_to_csv(payload))
        archive.writestr("summary/report.html", _panel_monitor_payload_to_html(payload))
        archive.writestr("summary/analysis.json", json.dumps(payload.get("analysis", {}), indent=2))
        archive.writestr("summary/latest-sample.json", json.dumps(latest, indent=2))
        archive.writestr("summary/process-artifacts-manifest.json", json.dumps(artifact_bundle, indent=2))
        archive.writestr(
            "summary/available-processes.json",
            json.dumps(latest.get("available_processes", []), indent=2),
        )
        archive.writestr(
            "summary/top-processes.json",
            json.dumps(latest.get("top_processes", []), indent=2),
        )

        if artifact_bundle.get("error"):
            archive.writestr("summary/export-warning.txt", str(artifact_bundle.get("error")))

        for artifact in artifact_bundle.get("process_artifacts", []):
            if not isinstance(artifact, dict):
                continue
            pid = artifact.get("pid")
            name = _safe_name(str(artifact.get("name") or artifact.get("command") or f"pid_{pid}"), fallback=f"pid_{pid}")
            folder = f"process-artifacts/{name}_{pid}"
            archive.writestr(f"{folder}/metadata.json", json.dumps(artifact, indent=2))
            archive.writestr(f"{folder}/status.txt", str(artifact.get("status_text") or ""))
            archive.writestr(f"{folder}/maps.txt", str(artifact.get("maps_text") or ""))
            archive.writestr(f"{folder}/smaps_rollup.txt", str(artifact.get("smaps_rollup_text") or ""))
            if artifact.get("error"):
                archive.writestr(f"{folder}/error.txt", str(artifact.get("error")))

    zip_buffer.seek(0)
    return zip_buffer.getvalue()


def _find_putty_executable() -> str:
    local_app_data = os.getenv("LOCALAPPDATA") or ""
    candidates = [
        shutil.which("putty.exe"),
        shutil.which("putty"),
        os.path.join(local_app_data, "Programs", "PuTTY", "putty.exe") if local_app_data else "",
        os.path.join(os.getenv("ProgramFiles", ""), "PuTTY", "putty.exe"),
        os.path.join(os.getenv("ProgramFiles(x86)", ""), "PuTTY", "putty.exe"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return ""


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


def _build_malloc_track_export_payload(token: str) -> dict[str, object]:
    return _get_cached_malloc_track_run(token)


def _build_database_compare_export_payload(token: str) -> dict[str, object]:
    return _get_cached_database_compare_run(token)


def _database_compare_export_base_name(payload: dict[str, object]) -> str:
    meta = payload.get("meta", {}) if isinstance(payload.get("meta"), dict) else {}
    database_a = _safe_name(str(meta.get("database_a_name", "database_a") or "database_a"), fallback="database_a")[:40]
    database_b = _safe_name(str(meta.get("database_b_name", "database_b") or "database_b"), fallback="database_b")[:40]
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"db_compare_{database_a}_vs_{database_b}_{timestamp}"


def _database_compare_key_overrides_to_text(payload: dict[str, object]) -> str:
    meta = payload.get("meta", {}) if isinstance(payload.get("meta"), dict) else {}
    key_overrides = meta.get("key_overrides", {}) if isinstance(meta.get("key_overrides"), dict) else {}
    lines: list[str] = []
    for table_name in sorted(key_overrides.keys()):
        columns = key_overrides.get(table_name, [])
        if not isinstance(columns, list) or not columns:
            continue
        lines.append(f"{table_name}={','.join(str(column) for column in columns)}")
    return "\n".join(lines)


def _database_compare_payload_to_html(payload: dict[str, object]) -> str:
    meta = payload.get("meta", {}) if isinstance(payload.get("meta"), dict) else {}
    summary = payload.get("summary", {}) if isinstance(payload.get("summary"), dict) else {}
    table_results = payload.get("table_results", []) if isinstance(payload.get("table_results"), list) else []
    warnings = [str(item) for item in payload.get("warnings", []) if str(item).strip()] if isinstance(payload.get("warnings"), list) else []
    search = payload.get("search", {}) if isinstance(payload.get("search"), dict) else {}
    override_text = _database_compare_key_overrides_to_text(payload)
    database_a_name = str(meta.get("database_a_name", "database_a") or "database_a")
    database_b_name = str(meta.get("database_b_name", "database_b") or "database_b")

    def e(value: object) -> str:
        return html.escape("" if value is None else str(value))

    def e_json(value: object) -> str:
        return html.escape(json.dumps(value, indent=2))

    def joined_text(values: object) -> str:
        if not isinstance(values, list):
            return ""
        return ", ".join(str(item) for item in values if str(item).strip())

    def status_label(status: str) -> str:
        return str(status or "").replace("-", " ").title()

    status_rows: list[str] = []
    for result in table_results:
        if not isinstance(result, dict):
            continue
        row_differences = result.get("row_differences", {}) if isinstance(result.get("row_differences"), dict) else {}
        status_rows.append(
            "<tr>"
            f"<td>{e(result.get('name', ''))}</td>"
            f"<td>{e(status_label(str(result.get('status', ''))))}</td>"
            f"<td>{e(result.get('row_count_a', ''))}</td>"
            f"<td>{e(result.get('row_count_b', ''))}</td>"
            f"<td>{e(result.get('comparison_key_label', ''))}</td>"
            f"<td>{e(row_differences.get('only_in_a_count', 0))}</td>"
            f"<td>{e(row_differences.get('only_in_b_count', 0))}</td>"
            f"<td>{e(row_differences.get('changed_count', 0))}</td>"
            "</tr>"
        )

    detail_sections: list[str] = []
    for result in table_results:
        if not isinstance(result, dict) or str(result.get("status", "")) == "identical":
            continue
        row_differences = result.get("row_differences", {}) if isinstance(result.get("row_differences"), dict) else {}
        schema_differences = result.get("schema_differences", []) if isinstance(result.get("schema_differences"), list) else []
        warnings_html = "".join(f"<li>{e(warning)}</li>" for warning in result.get("warnings", []) if str(warning).strip()) if isinstance(result.get("warnings"), list) else ""
        schema_html: list[str] = []
        for diff in schema_differences:
            if not isinstance(diff, dict):
                continue
            kind = str(diff.get("kind", ""))
            if kind == "columns_only_in_a":
                schema_html.append(f"<li>Only in {e(database_a_name)}: {e(joined_text(diff.get('columns', [])))}</li>")
            elif kind == "columns_only_in_b":
                schema_html.append(f"<li>Only in {e(database_b_name)}: {e(joined_text(diff.get('columns', [])))}</li>")
            elif kind == "column_order":
                schema_html.append("<li>Column order differs between the two databases.</li>")
            elif kind == "column_mismatch":
                left = diff.get("database_a", {}) if isinstance(diff.get("database_a"), dict) else {}
                right = diff.get("database_b", {}) if isinstance(diff.get("database_b"), dict) else {}
                schema_html.append(
                    f"<li>Column {e(diff.get('column', ''))}: "
                    f"{e(database_a_name)} type={e(left.get('type', ''))}, pk={e(left.get('pk', ''))}; "
                    f"{e(database_b_name)} type={e(right.get('type', ''))}, pk={e(right.get('pk', ''))}</li>"
                )

        def sample_block(title: str, sample_items: list[dict[str, object]], row_key: str) -> str:
            if not sample_items:
                return f"<div class=\"sample-card\"><h4>{e(title)}</h4><p>No sampled rows to show.</p></div>"
            blocks: list[str] = [f"<div class=\"sample-card\"><h4>{e(title)}</h4>"]
            for item in sample_items[:5]:
                if not isinstance(item, dict):
                    continue
                blocks.append(f"<details><summary>{e(item.get('key', ''))}</summary>")
                if row_key == "changed":
                    blocks.append("<div class=\"sample-grid\">")
                    blocks.append(f"<pre>{e_json(item.get('row_a', {}))}</pre>")
                    blocks.append(f"<pre>{e_json(item.get('row_b', {}))}</pre>")
                    blocks.append("</div>")
                else:
                    blocks.append(f"<pre>{e_json(item.get(row_key, {}))}</pre>")
                blocks.append("</details>")
            blocks.append("</div>")
            return "".join(blocks)

        detail_sections.append(
            "<section class=\"detail-section\">"
            f"<h3>{e(result.get('name', ''))}</h3>"
            f"<p>{e(result.get('comparison_key_label', ''))}</p>"
            f"<div class=\"pill\">{e(status_label(str(result.get('status', ''))))}</div>"
            f"<div class=\"metric-row\"><span>Rows in {e(database_a_name)}: {e(result.get('row_count_a', 0))}</span>"
            f"<span>Rows in {e(database_b_name)}: {e(result.get('row_count_b', 0))}</span>"
            f"<span>Changed rows: {e(row_differences.get('changed_count', 0))}</span></div>"
            + (f"<ul>{warnings_html}</ul>" if warnings_html else "")
            + (f"<ul>{''.join(schema_html)}</ul>" if schema_html else "")
            + "<div class=\"sample-sections\">"
            + sample_block(f"Rows only in {database_a_name}", row_differences.get('only_in_a_sample', []), "row")
            + sample_block(f"Rows only in {database_b_name}", row_differences.get('only_in_b_sample', []), "row")
            + sample_block("Changed rows", row_differences.get('changed_sample', []), "changed")
            + "</div></section>"
        )

    search_sections: list[str] = []
    search_term = str(search.get("term", "") or "")
    if bool(search.get("enabled", False)):
        for bucket_key, title in (("database_a", database_a_name), ("database_b", database_b_name)):
            bucket = search.get(bucket_key, {}) if isinstance(search.get(bucket_key), dict) else {}
            rows: list[str] = []
            for match in bucket.get("matches", []):
                if not isinstance(match, dict):
                    continue
                rows.append(
                    "<tr>"
                    f"<td>{e(match.get('table', ''))}</td>"
                    f"<td>{e(match.get('column', ''))}</td>"
                    f"<td>{e(match.get('rowid', ''))}</td>"
                    f"<td>{e(match.get('value', ''))}</td>"
                    f"<td><pre>{e_json(match.get('row_preview', {}))}</pre></td>"
                    "</tr>"
                )
            search_sections.append(
                "<section class=\"detail-section\">"
                f"<h3>{e(title)}</h3>"
                f"<p>{e(bucket.get('match_count', 0))} match(es) for '{e(search_term)}'.</p>"
                + ("<p>Result set truncated.</p>" if bucket.get("truncated") else "")
                + (
                    "<table><thead><tr><th>Table</th><th>Column</th><th>Row ID</th><th>Value</th><th>Row Preview</th></tr></thead><tbody>"
                    + "".join(rows)
                    + "</tbody></table>"
                    if rows
                    else "<p>No matches found.</p>"
                )
                + "</section>"
            )

    return f"""<!DOCTYPE html>
<html lang=\"en\">
<head>
  <meta charset=\"UTF-8\">
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">
    <title>Database Compare Report</title>
  <style>
    body {{ font-family: Segoe UI, Arial, sans-serif; margin: 24px; background: #f4f7fb; color: #1f2937; }}
    .card {{ background: #ffffff; border-radius: 16px; padding: 18px; margin-bottom: 18px; box-shadow: 0 14px 34px rgba(25, 40, 72, 0.08); border: 1px solid rgba(74, 111, 255, 0.08); }}
    .metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-top: 16px; }}
    .metric {{ background: #eef4ff; border-radius: 12px; padding: 12px; }}
    .metric .label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: #5b6781; font-weight: 700; }}
    .metric .value {{ font-size: 22px; font-weight: 700; margin-top: 6px; }}
    .pill {{ display: inline-flex; align-items: center; padding: 6px 10px; border-radius: 999px; background: #e5eefc; color: #22406a; font-size: 12px; font-weight: 800; margin: 8px 0; }}
    .metric-row {{ display: flex; gap: 16px; flex-wrap: wrap; color: #475467; font-size: 13px; margin: 10px 0 0; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 14px; }}
    th, td {{ border: 1px solid #dbe4f3; padding: 8px 10px; text-align: left; vertical-align: top; }}
    th {{ background: #eef4ff; color: #29466f; text-transform: uppercase; font-size: 11px; letter-spacing: 0.05em; }}
    ul {{ margin: 12px 0 0; }}
    pre {{ margin: 8px 0 0; padding: 12px; background: #0f172a; color: #dbe7ff; border-radius: 12px; overflow-x: auto; font-size: 12px; white-space: pre-wrap; word-break: break-word; }}
    details {{ margin-top: 10px; }}
    summary {{ cursor: pointer; font-weight: 700; color: #22406a; }}
    .sample-sections {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; margin-top: 14px; }}
    .sample-card {{ background: #f9fbff; border: 1px solid #dbe4f3; border-radius: 14px; padding: 14px; }}
    .sample-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }}
  </style>
</head>
<body>
  <div class=\"card\">
    <h1>Database Compare Report</h1>
        <p><strong>{e(database_a_name)}</strong> vs <strong>{e(database_b_name)}</strong></p>
        <p>Generated: {e(meta.get('generated_at', ''))}</p>
    <div class=\"metrics\">
            <div class="metric"><div class="label">Common Tables</div><div class="value">{e(summary.get('common_table_count', 0))}</div></div>
            <div class="metric"><div class="label">Identical</div><div class="value">{e(summary.get('identical_tables', 0))}</div></div>
            <div class="metric"><div class="label">Schema Diffs</div><div class="value">{e(summary.get('schema_diff_tables', 0))}</div></div>
            <div class="metric"><div class="label">Data Diffs</div><div class="value">{e(summary.get('data_diff_tables', 0))}</div></div>
            <div class="metric"><div class="label">Only In A / B</div><div class="value">{e(summary.get('only_in_a_count', 0))} / {e(summary.get('only_in_b_count', 0))}</div></div>
            <div class="metric"><div class="label">Search Matches</div><div class="value">{e(summary.get('search_match_count', 0))}</div></div>
    </div>
  </div>
  <div class=\"card\">
    <h2>Table Summary</h2>
    <table>
      <thead><tr><th>Table</th><th>Status</th><th>Rows A</th><th>Rows B</th><th>Key Strategy</th><th>Only In A</th><th>Only In B</th><th>Changed Rows</th></tr></thead>
      <tbody>{''.join(status_rows)}</tbody>
    </table>
  </div>
  <div class=\"card\">
    <h2>Tables Only On One Side</h2>
        <p><strong>Only in {e(database_a_name)}:</strong> {e(joined_text(payload.get('tables_only_in_a', [])) or 'None')}</p>
        <p><strong>Only in {e(database_b_name)}:</strong> {e(joined_text(payload.get('tables_only_in_b', [])) or 'None')}</p>
  </div>
  <div class=\"card\">
    <h2>Key Overrides</h2>
        <pre>{e(override_text or '# none supplied')}</pre>
  </div>
  <div class=\"card\">
    <h2>Warnings</h2>
        {('<ul>' + ''.join(f'<li>{e(warning)}</li>' for warning in warnings) + '</ul>') if warnings else '<p>No compare warnings.</p>'}
  </div>
  <div class=\"card\">
    <h2>Changed Tables</h2>
    {''.join(detail_sections) or '<p>All shared tables are identical.</p>'}
  </div>
  <div class=\"card\">
    <h2>Search Results</h2>
    {''.join(search_sections) if search_sections else '<p>No saved-run search term was active for this export.</p>'}
  </div>
</body>
</html>"""


def _database_compare_payload_to_csv(payload: dict[str, object]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "table_name",
            "status",
            "schema_equal",
            "data_equal",
            "data_compare_skipped",
            "row_count_a",
            "row_count_b",
            "row_delta",
            "key_strategy",
            "key_columns",
            "key_override_applied",
            "only_in_a_count",
            "only_in_b_count",
            "changed_count",
            "warnings",
        ]
    )
    table_results = payload.get("table_results", []) if isinstance(payload.get("table_results"), list) else []
    for result in table_results:
        if not isinstance(result, dict):
            continue
        row_differences = result.get("row_differences", {}) if isinstance(result.get("row_differences"), dict) else {}
        writer.writerow(
            [
                result.get("name", ""),
                result.get("status", ""),
                result.get("schema_equal", ""),
                result.get("data_equal", ""),
                result.get("data_compare_skipped", ""),
                result.get("row_count_a", ""),
                result.get("row_count_b", ""),
                result.get("row_delta", ""),
                result.get("comparison_key_strategy", ""),
                ", ".join(result.get("comparison_key_columns", [])) if isinstance(result.get("comparison_key_columns"), list) else "",
                result.get("key_override_applied", ""),
                row_differences.get("only_in_a_count", ""),
                row_differences.get("only_in_b_count", ""),
                row_differences.get("changed_count", ""),
                " | ".join(str(item) for item in result.get("warnings", []) if str(item).strip()) if isinstance(result.get("warnings"), list) else "",
            ]
        )
    return output.getvalue()


def _database_compare_diff_samples_to_csv(payload: dict[str, object]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["table_name", "difference_type", "key", "changed_columns", "row_a_json", "row_b_json"])
    table_results = payload.get("table_results", []) if isinstance(payload.get("table_results"), list) else []
    for result in table_results:
        if not isinstance(result, dict):
            continue
        table_name = str(result.get("name", ""))
        row_differences = result.get("row_differences", {}) if isinstance(result.get("row_differences"), dict) else {}
        for item in row_differences.get("only_in_a_sample", []):
            if not isinstance(item, dict):
                continue
            writer.writerow([table_name, "only_in_a", item.get("key", ""), "", json.dumps(item.get("row", {}), ensure_ascii=True), ""])
        for item in row_differences.get("only_in_b_sample", []):
            if not isinstance(item, dict):
                continue
            writer.writerow([table_name, "only_in_b", item.get("key", ""), "", "", json.dumps(item.get("row", {}), ensure_ascii=True)])
        for item in row_differences.get("changed_sample", []):
            if not isinstance(item, dict):
                continue
            writer.writerow(
                [
                    table_name,
                    "changed",
                    item.get("key", ""),
                    ", ".join(item.get("changed_columns", [])) if isinstance(item.get("changed_columns"), list) else "",
                    json.dumps(item.get("row_a", {}), ensure_ascii=True),
                    json.dumps(item.get("row_b", {}), ensure_ascii=True),
                ]
            )
    return output.getvalue()


def _database_compare_search_to_csv(payload: dict[str, object]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["database", "table", "column", "rowid", "value", "row_preview_json"])
    search = payload.get("search", {}) if isinstance(payload.get("search"), dict) else {}
    for key, label in (("database_a", "database_a"), ("database_b", "database_b")):
        bucket = search.get(key, {}) if isinstance(search.get(key), dict) else {}
        for match in bucket.get("matches", []):
            if not isinstance(match, dict):
                continue
            writer.writerow(
                [
                    label,
                    match.get("table", ""),
                    match.get("column", ""),
                    match.get("rowid", ""),
                    match.get("value", ""),
                    json.dumps(match.get("row_preview", {}), ensure_ascii=True),
                ]
            )
    return output.getvalue()


def _database_compare_payload_to_zip_bytes(payload: dict[str, object]) -> bytes:
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("summary/payload.json", json.dumps(payload, indent=2))
        archive.writestr("summary/table-summary.csv", _database_compare_payload_to_csv(payload))
        archive.writestr("summary/diff-samples.csv", _database_compare_diff_samples_to_csv(payload))
        archive.writestr("summary/search-results.csv", _database_compare_search_to_csv(payload))
        archive.writestr("summary/report.html", _database_compare_payload_to_html(payload))
        archive.writestr("summary/summary.json", json.dumps(payload.get("summary", {}), indent=2))
        archive.writestr("summary/search.json", json.dumps(payload.get("search", {}), indent=2))
        warning_lines = [str(item) for item in payload.get("warnings", []) if str(item).strip()]
        if warning_lines:
            archive.writestr("summary/warnings.txt", "\n".join(warning_lines))
    zip_buffer.seek(0)
    return zip_buffer.getvalue()


def _malloc_track_export_base_name(payload: dict[str, object]) -> str:
    analysis = payload.get("analysis", {}) if isinstance(payload.get("analysis"), dict) else {}
    snapshot_count = analysis.get("snapshot_count") or 0
    verdict = _safe_name(str(analysis.get("verdict") or analysis.get("latest_health") or "run"), fallback="run")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"malloc_track_{verdict}_{snapshot_count}snap_{timestamp}"


def _malloc_track_payload_to_csv(payload: dict[str, object]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "snapshot_num",
            "elapsed_seconds",
            "snapshot_health",
            "vmdata_kb",
            "total_allocs",
            "total_frees",
            "live_ptrs",
            "evictions",
            "caller_rank",
            "address",
            "symbol",
            "source_location",
            "module",
            "module_offset_hex",
            "live_count",
            "delta_count",
            "live_bytes",
            "delta_live_bytes",
            "alloc_count",
            "free_count",
            "free_pct",
            "avg_size_bytes",
            "status",
            "status_label",
        ]
    )

    snapshots = payload.get("snapshots", []) if isinstance(payload.get("snapshots"), list) else []
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        snapshot_prefix = [
            snapshot.get("num", ""),
            snapshot.get("elapsed_seconds", ""),
            snapshot.get("health", ""),
            snapshot.get("vmdata_kb", ""),
            snapshot.get("total_allocs", ""),
            snapshot.get("total_frees", ""),
            snapshot.get("live_ptrs", ""),
            snapshot.get("evictions", ""),
        ]
        callers = snapshot.get("callers", []) if isinstance(snapshot.get("callers"), list) else []
        if not callers:
            writer.writerow(snapshot_prefix + [""] * 16)
            continue

        for caller in callers:
            if not isinstance(caller, dict):
                continue
            writer.writerow(
                snapshot_prefix
                + [
                    caller.get("rank", ""),
                    caller.get("address", ""),
                    caller.get("symbol", ""),
                    caller.get("source_location", ""),
                    caller.get("module", ""),
                    caller.get("module_offset_hex", ""),
                    caller.get("live_count", ""),
                    caller.get("delta_count", ""),
                    caller.get("live_bytes", ""),
                    caller.get("delta_live_bytes", ""),
                    caller.get("alloc_count", ""),
                    caller.get("free_count", ""),
                    caller.get("free_pct", ""),
                    caller.get("avg_size_bytes", ""),
                    caller.get("status", ""),
                    caller.get("status_label", ""),
                ]
            )

    return output.getvalue()


def _malloc_track_exit_leakers_to_csv(payload: dict[str, object]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "rank",
            "address",
            "symbol",
            "source_location",
            "module",
            "module_offset_hex",
            "live_count",
            "live_bytes",
            "alloc_count",
            "free_count",
            "free_pct",
            "evictions",
        ]
    )

    summary = payload.get("summary", {}) if isinstance(payload.get("summary"), dict) else {}
    top_exit_leakers = summary.get("top_exit_leakers", []) if isinstance(summary.get("top_exit_leakers"), list) else []
    for leaker in top_exit_leakers:
        if not isinstance(leaker, dict):
            continue
        writer.writerow(
            [
                leaker.get("rank", ""),
                leaker.get("address", ""),
                leaker.get("symbol", ""),
                leaker.get("source_location", ""),
                leaker.get("module", ""),
                leaker.get("module_offset_hex", ""),
                leaker.get("live_count", ""),
                leaker.get("live_bytes", ""),
                leaker.get("alloc_count", ""),
                leaker.get("free_count", ""),
                leaker.get("free_pct", ""),
                leaker.get("evictions", ""),
            ]
        )

    return output.getvalue()


def _malloc_track_payload_to_zip_bytes(payload: dict[str, object]) -> bytes:
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("summary/payload.json", json.dumps(payload, indent=2))
        archive.writestr("summary/analysis.json", json.dumps(payload.get("analysis", {}), indent=2))
        archive.writestr("summary/summary.json", json.dumps(payload.get("summary", {}), indent=2))
        archive.writestr("summary/latest-snapshot.json", json.dumps(payload.get("latest", {}), indent=2))
        archive.writestr("summary/resolution.json", json.dumps(payload.get("resolution", {}), indent=2))
        archive.writestr("summary/chart-data.json", json.dumps(payload.get("chart_data", {}), indent=2))
        archive.writestr("summary/snapshot-callers.csv", _malloc_track_payload_to_csv(payload))
        archive.writestr("summary/top-exit-leakers.csv", _malloc_track_exit_leakers_to_csv(payload))
        archive.writestr(
            "summary/backtrace-groups.json",
            json.dumps(
                {
                    "groups": payload.get("backtraces", {}).get("groups", []),
                    "target_groups": payload.get("backtraces", {}).get("target_groups", []),
                },
                indent=2,
            ),
        )
        archive.writestr("raw/manifest.json", json.dumps(payload.get("artifact_info", {}), indent=2))

        artifact_info = payload.get("artifact_info", {}) if isinstance(payload.get("artifact_info"), dict) else {}
        raw_files = payload.get("raw_files", {}) if isinstance(payload.get("raw_files"), dict) else {}
        for artifact_key, file_info in artifact_info.items():
            if not isinstance(file_info, dict) or not file_info.get("present"):
                continue
            file_name = str(file_info.get("filename") or KNOWN_MALLOC_TRACK_ARTIFACTS.get(str(artifact_key), f"{artifact_key}.txt"))
            raw_text = str(raw_files.get(artifact_key, ""))
            archive.writestr(f"raw/{file_name}", raw_text)

        warning_lines = [str(warning) for warning in payload.get("warnings", []) if str(warning).strip()]
        resolution = payload.get("resolution", {}) if isinstance(payload.get("resolution"), dict) else {}
        resolution_error = str(resolution.get("error") or "").strip()
        if resolution_error:
            warning_lines.append(f"Resolution: {resolution_error}")
        uploaded_binary_name = str(payload.get("uploaded_binary_name") or "").strip()
        if uploaded_binary_name:
            archive.writestr("summary/uploaded-symbol-binary.txt", uploaded_binary_name)
        if warning_lines:
            archive.writestr("summary/export-warning.txt", "\n".join(warning_lines))

    zip_buffer.seek(0)
    return zip_buffer.getvalue()


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder=_resource_path("templates"),
        static_folder=_resource_path("static"),
    )
    app.config["MAX_CONTENT_LENGTH"] = _resolve_max_upload_bytes()
    app.secret_key = os.getenv("APP_SECRET_KEY", "data-analysis-viewer-dev-key")

    @app.context_processor
    def inject_server_runtime_info():
        message_level, message_text = _pop_server_message()
        return {
            "server_runtime_info": _server_runtime_info(),
            "server_message_level": message_level,
            "server_message_text": message_text,
        }

    @app.errorhandler(RequestEntityTooLarge)
    def handle_request_entity_too_large(exc: RequestEntityTooLarge):
        limit_label = _format_upload_limit(int(app.config.get("MAX_CONTENT_LENGTH") or 0))
        if request.path.startswith("/database-compare"):
            session["database_compare_message"] = {
                "level": "error",
                "text": (
                    f"Upload exceeded the {limit_label} limit. "
                    "Use smaller SQLite files or increase APP_MAX_UPLOAD_MB for this app instance."
                ),
            }
            return redirect(url_for("database_compare"))
        if request.path.startswith("/malloc-track"):
            session["malloc_track_message"] = {
                "level": "error",
                "text": (
                    f"Upload exceeded the {limit_label} limit. "
                    "Use a smaller ZIP, skip Eagle_Main_unstripped if you do not need symbol resolution, "
                    "or increase APP_MAX_UPLOAD_MB for this app instance."
                ),
            }
            return redirect(url_for("malloc_track_analysis"))

        return Response(
            f"Upload exceeded the {limit_label} limit.",
            status=413,
            mimetype="text/plain",
        )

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

    @app.route("/database-compare", methods=["GET"])
    def database_compare():
        active_token = request.args.get("token", "").strip() or str(session.get("database_compare_last_token", "")).strip()
        message_level, message_text = _pop_database_compare_message()
        run_payload: dict[str, object] = {}
        key_override_text = ""

        if active_token:
            try:
                run_payload = _get_cached_database_compare_run(active_token)
                manifest = _load_database_compare_manifest(active_token)
                key_override_text = str(manifest.get("key_override_text", "") or "")
                if not key_override_text and run_payload:
                    key_override_text = _database_compare_key_overrides_to_text(run_payload)
                session["database_compare_last_token"] = active_token
            except Exception as exc:
                active_token = ""
                if not message_text:
                    message_level = "error"
                    message_text = str(exc)

        return render_template(
            "database_compare.html",
            active_token=active_token,
            run_payload=run_payload,
            key_override_text=key_override_text,
            message_level=message_level,
            message_text=message_text,
        )

    @app.route("/database-compare/analyze", methods=["POST"])
    def analyze_database_compare():
        database_a_upload = request.files.get("database_a")
        database_b_upload = request.files.get("database_b")
        search_term = request.form.get("search_term", "").strip()
        key_override_text = request.form.get("key_override_text", "")

        try:
            token = _create_database_compare_run(database_a_upload, database_b_upload, search_term, key_override_text)
            session["database_compare_last_token"] = token
            session["database_compare_message"] = {
                "level": "success",
                "text": "Loaded both SQLite databases into the integrated compare workspace.",
            }
            return redirect(url_for("database_compare", token=token))
        except Exception as exc:
            session["database_compare_message"] = {
                "level": "error",
                "text": str(exc),
            }
            return redirect(url_for("database_compare"))

    @app.route("/database-compare/search", methods=["POST"])
    def search_database_compare():
        token = request.form.get("token", "").strip() or str(session.get("database_compare_last_token", "")).strip()
        search_term = request.form.get("search_term", "").strip()
        key_override_text = request.form.get("key_override_text", "")
        if not token:
            session["database_compare_message"] = {
                "level": "error",
                "text": "Load a database compare run before searching across the saved SQLite files.",
            }
            return redirect(url_for("database_compare"))

        try:
            _refresh_database_compare_run(token, search_term, key_override_text)
            session["database_compare_last_token"] = token
            session["database_compare_message"] = {
                "level": "success",
                "text": (
                    "Updated search results for the saved database compare run."
                    if search_term
                    else "Cleared search results for the saved database compare run."
                ),
            }
            return redirect(url_for("database_compare", token=token))
        except Exception as exc:
            session["database_compare_message"] = {
                "level": "error",
                "text": str(exc),
            }
            return redirect(url_for("database_compare", token=token))

    @app.route("/database-compare/export", methods=["GET"])
    def export_database_compare_run():
        token = request.args.get("token", "").strip() or str(session.get("database_compare_last_token", "")).strip()
        export_format = request.args.get("format", "zip").strip().lower()
        if not token:
            return Response("No database compare run is loaded.", status=404, mimetype="text/plain")

        try:
            payload = _build_database_compare_export_payload(token)
        except Exception as exc:
            return Response(str(exc), status=404, mimetype="text/plain")

        base_name = _database_compare_export_base_name(payload)
        if export_format == "json":
            return Response(
                json.dumps(payload, indent=2),
                mimetype="application/json",
                headers={"Content-Disposition": f'attachment; filename="{base_name}.json"'},
            )
        if export_format == "csv":
            return Response(
                _database_compare_payload_to_csv(payload),
                mimetype="text/csv",
                headers={"Content-Disposition": f'attachment; filename="{base_name}.csv"'},
            )
        if export_format == "html":
            return Response(
                _database_compare_payload_to_html(payload),
                mimetype="text/html",
                headers={"Content-Disposition": f'attachment; filename="{base_name}.html"'},
            )
        if export_format == "zip":
            return Response(
                _database_compare_payload_to_zip_bytes(payload),
                mimetype="application/zip",
                headers={"Content-Disposition": f'attachment; filename="{base_name}_full_export.zip"'},
            )

        return Response(
            "Unsupported database compare export format. Use html, json, csv, or zip.",
            status=400,
            mimetype="text/plain",
        )

    @app.route("/malloc-track", methods=["GET"])
    def malloc_track_analysis():
        active_token = request.args.get("token", "").strip() or str(session.get("malloc_track_last_token", "")).strip()
        message_level, message_text = _pop_malloc_track_message()
        run_payload: dict[str, object] = {}

        if active_token:
            try:
                run_payload = _get_cached_malloc_track_run(active_token)
                session["malloc_track_last_token"] = active_token
            except Exception as exc:
                active_token = ""
                if not message_text:
                    message_level = "error"
                    message_text = str(exc)

        return render_template(
            "malloc_track.html",
            active_token=active_token,
            run_payload=run_payload,
            message_level=message_level,
            message_text=message_text,
        )

    @app.route("/malloc-track/analyze", methods=["POST"])
    def analyze_malloc_track():
        upload_archive = request.files.get("artifact_archive")
        uploaded_files = request.files.getlist("artifact_files")
        symbol_binary = request.files.get("symbol_binary")

        try:
            token = _create_malloc_track_run(upload_archive, uploaded_files, symbol_binary)
            session["malloc_track_last_token"] = token
            session["malloc_track_message"] = {
                "level": "success",
                "text": "Loaded malloc_track artifacts into the integrated leak analysis view.",
            }
            return redirect(url_for("malloc_track_analysis", token=token))
        except Exception as exc:
            session["malloc_track_message"] = {
                "level": "error",
                "text": str(exc),
            }
            return redirect(url_for("malloc_track_analysis"))

    @app.route("/malloc-track/export", methods=["GET"])
    def export_malloc_track_run():
        token = request.args.get("token", "").strip() or str(session.get("malloc_track_last_token", "")).strip()
        export_format = request.args.get("format", "zip").strip().lower()
        if not token:
            return Response("No malloc_track run is loaded.", status=404, mimetype="text/plain")

        try:
            payload = _build_malloc_track_export_payload(token)
        except Exception as exc:
            return Response(str(exc), status=404, mimetype="text/plain")

        base_name = _malloc_track_export_base_name(payload)

        if export_format == "json":
            return Response(
                json.dumps(payload, indent=2),
                mimetype="application/json",
                headers={"Content-Disposition": f'attachment; filename="{base_name}.json"'},
            )
        if export_format == "csv":
            return Response(
                _malloc_track_payload_to_csv(payload),
                mimetype="text/csv",
                headers={"Content-Disposition": f'attachment; filename="{base_name}.csv"'},
            )
        if export_format == "zip":
            return Response(
                _malloc_track_payload_to_zip_bytes(payload),
                mimetype="application/zip",
                headers={"Content-Disposition": f'attachment; filename="{base_name}_full_export.zip"'},
            )

        return Response(
            "Unsupported malloc_track export format. Use json, csv, or zip.",
            status=400,
            mimetype="text/plain",
        )

    @app.route("/server-settings", methods=["GET", "POST"])
    def server_settings():
        error_message = ""
        message_text = ""
        settings = _load_server_settings()

        if request.method == "POST":
            try:
                settings = _validate_server_settings(
                    {
                        "host": request.form.get("host", settings["host"]),
                        "port": request.form.get("port", settings["port"]),
                        "threads": request.form.get("threads", settings["threads"]),
                        "open_browser": "1" if request.form.get("open_browser") else "0",
                    }
                )
                _save_server_settings(settings)
                message_text = "Saved hosted server settings."
            except ValueError:
                error_message = "Port and thread count must be whole numbers."
            except Exception as exc:
                error_message = str(exc)

        preview_urls, preferred_url = _build_access_urls(settings["host"], int(settings["port"]))
        return render_template(
            "server_settings.html",
            settings=settings,
            preview_urls=preview_urls,
            preferred_url=preferred_url,
            message_text=message_text,
            error_message=error_message,
        )

    @app.route("/server/launch", methods=["POST"])
    def launch_hosted_server():
        try:
            if os.name != "nt":
                raise RuntimeError("Hosted server launch button is currently supported only on Windows.")

            settings = _load_server_settings()
            current_runtime = _server_runtime_info()
            if int(settings["port"]) == int(current_runtime["port"]):
                raise RuntimeError(
                    "Configured hosted server port conflicts with the currently running app instance. Change the hosted port in Server Settings first."
                )

            _launch_hosted_server_process(settings)
            preview_url = _build_access_urls(settings["host"], int(settings["port"]))[1]
            session["server_message"] = {
                "level": "success",
                "text": f"Started hosted server process. Open {preview_url} from another PC once the server finishes starting.",
            }
        except Exception as exc:
            session["server_message"] = {
                "level": "error",
                "text": str(exc),
            }

        return redirect(request.referrer or url_for("index"))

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

    @app.route("/diagnostics", methods=["GET"])
    def diagnostics_streaming():
        requested_token = request.args.get("token", "").strip()
        if requested_token and PANEL_MONITOR_MANAGER.has_session(requested_token):
            session["panel_monitor_active"] = requested_token

        all_sessions = _get_all_panel_sessions()
        active_token = _get_active_panel_monitor_token()
        monitor_status = PANEL_MONITOR_MANAGER.get_status(active_token) if active_token else None
        message_level, message_text = _pop_diagnostics_message()
        return render_template(
            "diagnostics.html",
            active_token=active_token,
            all_sessions=all_sessions,
            monitor_status=monitor_status or {},
            message_level=message_level,
            message_text=message_text,
            putty_available=bool(_find_putty_executable()),
        )

    @app.route("/api-explorer", methods=["GET"])
    def api_explorer():
        return render_template(
            "api_explorer.html",
            presets=_load_api_explorer_presets(),
        )

    @app.route("/api/api-explorer/request", methods=["POST"])
    def api_explorer_request():
        payload = request.get_json(silent=True) or {}

        try:
            result = execute_api_request(
                method=str(payload.get("method", "GET")),
                url=str(payload.get("url", "")),
                headers_text=str(payload.get("headers", "")),
                body_text=str(payload.get("body", "")),
                variables_text=str(payload.get("variables", "")),
                auth_mode=str(payload.get("auth_mode", "none")),
                username=str(payload.get("username", "")),
                password=str(payload.get("password", "")),
                bearer_token=str(payload.get("bearer_token", "")),
                timeout_sec=int(payload.get("timeout_sec", 30) or 30),
                verify_tls=bool(payload.get("verify_tls", True)),
            )
            return jsonify(result)
        except (ApiExplorerError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": f"Request failed: {exc}"}), 500

    @app.route("/api/api-explorer/import-collection", methods=["POST"])
    def api_explorer_import_collection():
        uploaded_file = request.files.get("collection_file")

        try:
            if not uploaded_file or not uploaded_file.filename:
                raise ApiExplorerError("Choose a Postman collection JSON file first.")
            presets = parse_postman_collection_bytes(uploaded_file.read())
            return jsonify(
                {
                    "count": len(presets),
                    "source": uploaded_file.filename,
                    "presets": presets,
                }
            )
        except ApiExplorerError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": f"Import failed: {exc}"}), 500

    @app.route("/diagnostics/putty", methods=["POST"])
    def diagnostics_launch_putty():
        token = request.form.get("token", "").strip() or _get_active_panel_monitor_token()
        redirect_token = token if token and PANEL_MONITOR_MANAGER.has_session(token) else ""

        try:
            if os.name != "nt":
                raise RuntimeError("PuTTY launch is only available when the app is running on Windows.")
            if not token or not PANEL_MONITOR_MANAGER.has_session(token):
                raise RuntimeError("Start or select an active panel monitor session first.")

            putty_exe = _find_putty_executable()
            if not putty_exe:
                raise RuntimeError("PuTTY was not found. Install PuTTY or add putty.exe to PATH.")

            config = PANEL_MONITOR_MANAGER.get_connection_config(token)
            if not config:
                raise RuntimeError("Could not resolve connection details for the active panel.")

            command = [putty_exe, "-ssh", f"{config.get('username', '')}@{config.get('host', '')}"]
            if config.get("password"):
                command.extend(["-pw", str(config.get("password"))])
            subprocess.Popen(command)

            session["diagnostics_message"] = {
                "level": "success",
                "text": f"Opened PuTTY for {config.get('host', 'panel')}.",
            }
        except Exception as exc:
            session["diagnostics_message"] = {
                "level": "error",
                "text": str(exc),
            }

        if redirect_token:
            return redirect(url_for("diagnostics_streaming", token=redirect_token))
        return redirect(url_for("diagnostics_streaming"))

    @app.route("/api/diagnostics/command", methods=["POST"])
    def diagnostics_run_command():
        payload = request.get_json(silent=True) or {}
        token = str(payload.get("token", "")).strip() or _get_active_panel_monitor_token()
        command = str(payload.get("command", "")).strip()

        try:
            if len(command) > 4000:
                raise ValueError("Command is too long.")
            result = PANEL_MONITOR_MANAGER.run_diagnostic_command(token, command)
            return jsonify(result)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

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
        if export_format == "zip":
            return Response(
                _panel_monitor_payload_to_zip_bytes(token, payload),
                mimetype="application/zip",
                headers={"Content-Disposition": f'attachment; filename="{base_name}_full_export.zip"'},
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
    host = _resolve_runtime_host()
    port = _resolve_runtime_port()
    open_browser = os.getenv("OPEN_BROWSER", "1") == "1"
    server_mode = _resolve_server_mode()
    if open_browser:
        target_path = "/health?first_run=1" if _is_first_launch() else "/"
        browser_host = _browser_host(host)
        Timer(1.0, lambda: webbrowser.open(f"http://{browser_host}:{port}{target_path}")).start()

    if server_mode == "waitress" and waitress_serve:
        threads = max(4, min(32, int(os.getenv("APP_THREADS", "8") or "8")))
        print(f"Starting Waitress server on http://{host}:{port} with {threads} threads")
        waitress_serve(app, host=host, port=port, threads=threads)
    else:
        if server_mode == "waitress" and not waitress_serve:
            print("Waitress is not available. Falling back to Flask development server.")
        app.run(host=host, port=port, debug=False, use_reloader=False)