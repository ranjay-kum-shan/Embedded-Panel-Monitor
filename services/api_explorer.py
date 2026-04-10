import base64
import copy
import json
import re
import ssl
import time
from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request


class ApiExplorerError(Exception):
    pass


DEFAULT_EAGLE_API_PRESETS: list[dict[str, Any]] = [
    {
        "name": "Zone status single",
        "group": "Command and control",
        "method": "GET",
        "url": "{{panel-url}}/ISOM/AC/DetectorGroups/1/state",
        "headers": "Accept: application/json\nContent-Type: application/json",
        "body": "",
        "auth_mode": "basic",
        "description": "Read the state of a single detector group from the panel.",
    },
    {
        "name": "Fullset single partition",
        "group": "Command and control",
        "method": "PUT",
        "url": "{{panel-url}}/ISOM/AC/Partitions/2/setState/fullSet",
        "headers": "Accept: application/json\nContent-Type: application/json",
        "body": "",
        "auth_mode": "basic",
        "description": "Send a full-set command to a single partition.",
    },
    {
        "name": "Partset single partition",
        "group": "Command and control",
        "method": "PUT",
        "url": "{{panel-url}}/ISOM/AC/Partitions/2/setState/partSet",
        "headers": "Accept: application/json\nContent-Type: application/json",
        "body": "",
        "auth_mode": "basic",
        "description": "Send a part-set command to a single partition.",
    },
    {
        "name": "Bypass zone single",
        "group": "Command and control",
        "method": "PUT",
        "url": "{{panel-url}}/ISOM/AC/DetectorGroups/2/bypassState/bypass",
        "headers": "Accept: application/json\nContent-Type: application/json",
        "body": "",
        "auth_mode": "basic",
        "description": "Bypass a detector group from the panel API.",
    },
    {
        "name": "ArmingStation download",
        "group": "Arming Station",
        "method": "PUT",
        "url": "{{panel-url}}/ISOM/DeviceMgmt/KeyPads/2/config",
        "headers": "Accept: application/json\nContent-Type: application/json",
        "body": "{\n  \"identifiers\": {\n    \"id\": \"2\",\n    \"name\": \"IB2ArmingStation\"\n  },\n  \"relation\": [\n    {\n      \"name\": \"KeyPadPrimaryToPartition\",\n      \"entityId\": \"2\"\n    },\n    {\n      \"name\": \"KeyPadHasAccessToPartition\",\n      \"entityId\": \"2\"\n    },\n    {\n      \"name\": \"KeyPadHasAccessToPartition\",\n      \"entityId\": \"3\"\n    }\n  ]\n}",
        "auth_mode": "basic",
        "description": "Download keypad configuration to an arming station.",
    },
    {
        "name": "24-Hour Burglary audible alarm",
        "group": "Alarms/Events",
        "method": "POST",
        "url": "{{7810-url}}/ISOM/Events",
        "headers": "Content-Type: application/json",
        "body": "{\n  \"id\": \"5678\",\n  \"timeStamp\": \"2013-08-16T19:20:30.45Z\",\n  \"entityType\": \"ISOM/AC/DetectorGroups\",\n  \"entityId\": \"Zone Number\",\n  \"type\": \"alarmState.alarm\",\n  \"extension\": [\n    {\n      \"name\": \"Isom_Event_Details\",\n      \"partitionId\": \"1\",\n      \"detectorGroupTypeId\": \"9\"\n    }\n  ]\n}",
        "auth_mode": "none",
        "description": "Post an Eagle ISOM alarm/event payload to a 7810 endpoint.",
    },
]


def get_default_eagle_api_presets() -> list[dict[str, Any]]:
    return copy.deepcopy(DEFAULT_EAGLE_API_PRESETS)


def parse_headers_text(raw_headers: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for line in (raw_headers or "").splitlines():
        entry = line.strip()
        if not entry:
            continue
        if ":" not in entry:
            raise ApiExplorerError(f"Invalid header line: {entry}")
        key, value = entry.split(":", 1)
        header_name = key.strip()
        if not header_name:
            raise ApiExplorerError("Header name cannot be empty.")
        headers[header_name] = value.strip()
    return headers


def parse_variables_text(raw_variables: str) -> dict[str, str]:
    text = (raw_variables or "").strip()
    if not text:
        return {}

    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ApiExplorerError(f"Variables JSON is invalid: {exc}") from exc
        if not isinstance(payload, dict):
            raise ApiExplorerError("Variables JSON must be an object.")
        return {str(key): "" if value is None else str(value) for key, value in payload.items()}

    variables: dict[str, str] = {}
    for line in text.splitlines():
        entry = line.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise ApiExplorerError(f"Invalid variable line: {entry}")
        key, value = entry.split("=", 1)
        variable_name = key.strip()
        if not variable_name:
            raise ApiExplorerError("Variable name cannot be empty.")
        variables[variable_name] = value.strip()
    return variables


def substitute_variables(value: str, variables: dict[str, str]) -> str:
    if not value:
        return value

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        return variables.get(key, match.group(0))

    return re.sub(r"\{\{\s*([^{}]+?)\s*\}\}", _replace, value)


def execute_api_request(
    *,
    method: str,
    url: str,
    headers_text: str = "",
    body_text: str = "",
    variables_text: str = "",
    auth_mode: str = "none",
    username: str = "",
    password: str = "",
    bearer_token: str = "",
    timeout_sec: int = 30,
    verify_tls: bool = True,
) -> dict[str, Any]:
    http_method = (method or "GET").strip().upper()
    if http_method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
        raise ApiExplorerError(f"Unsupported HTTP method: {http_method}")

    raw_url = (url or "").strip()
    if not raw_url:
        raise ApiExplorerError("Request URL is required.")

    timeout = max(1, min(300, int(timeout_sec or 30)))
    variables = parse_variables_text(variables_text)
    resolved_url = substitute_variables(raw_url, variables)
    resolved_body = substitute_variables(body_text or "", variables)
    headers = {
        key: substitute_variables(value, variables)
        for key, value in parse_headers_text(headers_text).items()
        if key.lower() != "authorization"
    }

    selected_auth = (auth_mode or "none").strip().lower()
    if selected_auth == "basic":
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    elif selected_auth == "bearer":
        if not bearer_token.strip():
            raise ApiExplorerError("Bearer token is required for bearer authentication.")
        headers["Authorization"] = f"Bearer {bearer_token.strip()}"

    parsed_url = urllib_parse.urlparse(resolved_url)
    if parsed_url.scheme not in {"http", "https"}:
        raise ApiExplorerError("Request URL must start with http:// or https://")

    body_bytes = resolved_body.encode("utf-8") if resolved_body else None
    request_object = urllib_request.Request(
        resolved_url,
        data=body_bytes,
        method=http_method,
        headers=headers,
    )

    ssl_context = None
    if parsed_url.scheme == "https" and not verify_tls:
        ssl_context = ssl._create_unverified_context()

    started_at = time.perf_counter()
    try:
        with urllib_request.urlopen(request_object, timeout=timeout, context=ssl_context) as response:
            response_bytes = response.read()
            response_headers = dict(response.headers.items())
            status_code = response.getcode()
            reason = getattr(response, "reason", "") or ""
            final_url = response.geturl()
    except urllib_error.HTTPError as exc:
        response_bytes = exc.read()
        response_headers = dict(exc.headers.items()) if exc.headers else {}
        status_code = exc.code
        reason = getattr(exc, "reason", "") or ""
        final_url = getattr(exc, "url", resolved_url)
    except urllib_error.URLError as exc:
        raise ApiExplorerError(f"Request failed: {exc.reason}") from exc
    except Exception as exc:
        raise ApiExplorerError(f"Request failed: {exc}") from exc

    elapsed_ms = round((time.perf_counter() - started_at) * 1000, 1)
    response_text = _decode_response_body(response_bytes, response_headers)
    content_type = response_headers.get("Content-Type", "")
    body_json = _try_parse_json(response_text, content_type)

    return {
        "ok": 200 <= status_code < 400,
        "status_code": status_code,
        "reason": reason,
        "elapsed_ms": elapsed_ms,
        "final_url": final_url,
        "request": {
            "method": http_method,
            "url": resolved_url,
            "headers": headers,
            "body": resolved_body,
            "verify_tls": bool(verify_tls),
            "timeout_sec": timeout,
        },
        "response": {
            "headers": [{"name": key, "value": value} for key, value in response_headers.items()],
            "body": response_text,
            "body_json": body_json,
            "content_type": content_type,
            "size_bytes": len(response_bytes),
        },
    }


def parse_postman_collection_bytes(file_bytes: bytes) -> list[dict[str, Any]]:
    if not file_bytes:
        raise ApiExplorerError("Collection file is empty.")

    try:
        payload = json.loads(file_bytes.decode("utf-8-sig"))
    except Exception as exc:
        raise ApiExplorerError(f"Could not parse Postman collection JSON: {exc}") from exc

    items = payload.get("item")
    if not isinstance(items, list):
        raise ApiExplorerError("This Postman collection does not contain any request items.")

    presets: list[dict[str, Any]] = []
    _walk_postman_items(items, [], presets)

    if not presets:
        raise ApiExplorerError("No requests were found in the imported collection.")

    return presets


def _walk_postman_items(items: list[Any], parents: list[str], presets: list[dict[str, Any]]) -> None:
    for item in items:
        if not isinstance(item, dict):
            continue

        name = str(item.get("name", "Request")).strip() or "Request"
        nested_items = item.get("item")
        if isinstance(nested_items, list):
            _walk_postman_items(nested_items, parents + [name], presets)
            continue

        request_payload = item.get("request")
        if not isinstance(request_payload, dict):
            continue

        presets.append(_build_preset_from_postman_request(name, parents, request_payload))


def _build_preset_from_postman_request(name: str, parents: list[str], request_payload: dict[str, Any]) -> dict[str, Any]:
    headers_text_lines: list[str] = []
    auth_mode = "none"
    for header in request_payload.get("header", []):
        if not isinstance(header, dict):
            continue
        key = str(header.get("key", "")).strip()
        value = str(header.get("value", "")).strip()
        if not key:
            continue
        if key.lower() == "authorization":
            continue
        headers_text_lines.append(f"{key}: {value}")

    body_raw = ""
    body_payload = request_payload.get("body")
    if isinstance(body_payload, dict):
        body_raw = str(body_payload.get("raw", ""))

    url_value = request_payload.get("url")
    resolved_url = _extract_postman_url(url_value)
    description = str(request_payload.get("description", "") or "")

    return {
        "name": name,
        "group": " / ".join(parents) if parents else "Imported",
        "method": str(request_payload.get("method", "GET") or "GET").upper(),
        "url": resolved_url,
        "headers": "\n".join(headers_text_lines),
        "body": body_raw,
        "auth_mode": auth_mode,
        "description": description,
    }


def _extract_postman_url(url_value: Any) -> str:
    if isinstance(url_value, str):
        return url_value
    if not isinstance(url_value, dict):
        return ""
    raw_value = url_value.get("raw")
    if isinstance(raw_value, str) and raw_value.strip():
        return raw_value.strip()

    host = url_value.get("host", [])
    path = url_value.get("path", [])
    query = url_value.get("query", [])

    host_part = "".join(host) if isinstance(host, list) else str(host or "")
    path_part = "/".join(str(segment).strip("/") for segment in path) if isinstance(path, list) else str(path or "")
    base_url = host_part.rstrip("/")
    if path_part:
        base_url = f"{base_url}/{path_part}"

    if isinstance(query, list) and query:
        pairs = []
        for item in query:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key", "")).strip()
            value = str(item.get("value", "")).strip()
            if key:
                pairs.append(f"{key}={value}")
        if pairs:
            return f"{base_url}?{'&'.join(pairs)}"

    return base_url


def _decode_response_body(response_bytes: bytes, headers: dict[str, str]) -> str:
    if not response_bytes:
        return ""

    content_type = headers.get("Content-Type", "")
    match = re.search(r"charset=([^;]+)", content_type, flags=re.IGNORECASE)
    encodings = []
    if match:
        encodings.append(match.group(1).strip())
    encodings.extend(["utf-8", "utf-16", "latin-1"])

    for encoding in encodings:
        try:
            return response_bytes.decode(encoding)
        except Exception:
            continue

    return response_bytes.decode("utf-8", errors="replace")


def _try_parse_json(response_text: str, content_type: str) -> Any:
    if not response_text.strip():
        return None
    if "json" not in (content_type or "").lower() and response_text.lstrip()[:1] not in {"{", "["}:
        return None
    try:
        return json.loads(response_text)
    except Exception:
        return None