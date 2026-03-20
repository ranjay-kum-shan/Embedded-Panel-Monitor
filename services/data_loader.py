import io
import re
import unicodedata
from datetime import date, datetime
from typing import Optional

import gspread
from google.oauth2.service_account import Credentials
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
import xlrd


def _alias_key(value: str) -> str:
    cleaned = unicodedata.normalize("NFKC", value)
    cleaned = cleaned.replace("\u00A0", " ")
    cleaned = cleaned.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    cleaned = re.sub(r"[\s_\-]+", "", cleaned)
    return cleaned


COLUMN_SYNONYMS = {
    "Employee ID": ["employee id", "emp id", "employee_id", "emp_id", "eid", "id"],
    "Employee Name": [
        "employee name",
        "emp name",
        "name",
        "full name",
        "employee_name",
    ],
    "Department": ["dept", "department name", "dept name", "division", "function"],
    "Date": ["dt", "transaction date", "entry date", "record date"],
    "Amount": ["amt", "value", "total", "amount value"],
    "Status": ["state", "current status", "record status"],
    "Location": ["site", "plant", "city", "location name"],
    "Email": ["email id", "mail", "email address", "e-mail"],
    "Phone": ["phone number", "contact number", "mobile", "telephone", "tel"],
}

CANONICAL_HEADER_LOOKUP = {
    _alias: canonical
    for canonical, aliases in COLUMN_SYNONYMS.items()
    for _alias in [_alias_key(canonical)] + [_alias_key(alias) for alias in aliases]
}


class DataLoadError(Exception):
    pass


def load_from_excel(
    uploaded_file,
    worksheet_name: Optional[str] = None,
    header_row: Optional[int] = None,
) -> tuple[list[str], list[list[str]], str]:
    filename = (uploaded_file.filename or "").lower()
    if not (filename.endswith(".xlsx") or filename.endswith(".xls")):
        raise DataLoadError("Unsupported file type. Please upload .xlsx or .xls.")

    file_bytes = uploaded_file.read()
    if not file_bytes:
        raise DataLoadError("Uploaded file is empty.")

    return load_from_excel_bytes(
        file_bytes=file_bytes,
        filename=filename,
        worksheet_name=worksheet_name,
        header_row=header_row,
    )


def load_from_excel_bytes(
    file_bytes: bytes,
    filename: str,
    worksheet_name: Optional[str] = None,
    header_row: Optional[int] = None,
) -> tuple[list[str], list[list[str]], str]:
    normalized_filename = (filename or "").lower()
    if not (normalized_filename.endswith(".xlsx") or normalized_filename.endswith(".xls")):
        raise DataLoadError("Unsupported file type. Please upload .xlsx or .xls.")

    if not file_bytes:
        raise DataLoadError("Uploaded file is empty.")

    try:
        if normalized_filename.endswith(".xlsx"):
            selected_sheet, rows = _read_xlsx_rows(file_bytes, worksheet_name)
        else:
            selected_sheet, rows = _read_xls_rows(file_bytes, worksheet_name)
    except DataLoadError:
        raise
    except InvalidFileException as exc:
        raise DataLoadError(f"Unable to read Excel file: {exc}") from exc
    except Exception as exc:
        raise DataLoadError(f"Unable to read Excel file: {exc}") from exc

    if not rows:
        raise DataLoadError("Excel file is empty.")

    headers, data_rows = _extract_table(rows=rows, header_row=header_row)

    if worksheet_name is None and data_rows:
        current_score = len(headers) * len(data_rows)
        best_sheet, best_score = _find_best_excel_sheet(
            file_bytes=file_bytes,
            filename=normalized_filename,
            header_row=header_row,
        )
        if best_sheet and best_sheet != selected_sheet and best_score > current_score:
            return load_from_excel_bytes(
                file_bytes=file_bytes,
                filename=normalized_filename,
                worksheet_name=best_sheet,
                header_row=header_row,
            )

    if not data_rows:
        if worksheet_name:
            raise DataLoadError("Selected worksheet has no data rows.")

        best_sheet, _ = _find_best_excel_sheet(
            file_bytes=file_bytes,
            filename=normalized_filename,
            header_row=header_row,
        )
        if best_sheet and best_sheet != selected_sheet:
            return load_from_excel_bytes(
                file_bytes=file_bytes,
                filename=normalized_filename,
                worksheet_name=best_sheet,
                header_row=header_row,
            )

        raise DataLoadError("Excel file has no data rows.")

    return headers, data_rows, selected_sheet


def list_excel_sheets(file_bytes: bytes, filename: str) -> list[str]:
    normalized_filename = (filename or "").lower()
    if normalized_filename.endswith(".xlsx"):
        workbook = load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
        return list(workbook.sheetnames)
    if normalized_filename.endswith(".xls"):
        workbook = xlrd.open_workbook(file_contents=file_bytes)
        return list(workbook.sheet_names())
    raise DataLoadError("Unsupported file type. Please upload .xlsx or .xls.")


def load_from_google_sheet(
    sheet_url: str,
    worksheet_name: Optional[str] = None,
    service_account_file: Optional[str] = None,
    header_row: Optional[int] = None,
) -> tuple[list[str], list[list[str]], str]:
    spreadsheet_id = _extract_spreadsheet_id(sheet_url)
    if not spreadsheet_id:
        raise DataLoadError("Could not parse spreadsheet ID from the provided URL.")

    if not service_account_file:
        raise DataLoadError(
            "GOOGLE_SERVICE_ACCOUNT_FILE is not set. Add it in your environment to read Google Sheets."
        )

    try:
        scopes = [
            "https://www.googleapis.com/auth/spreadsheets.readonly",
            "https://www.googleapis.com/auth/drive.readonly",
        ]
        credentials = Credentials.from_service_account_file(service_account_file, scopes=scopes)
        client = gspread.authorize(credentials)
        spreadsheet = client.open_by_key(spreadsheet_id)
        worksheet = spreadsheet.get_worksheet(0)
        if worksheet_name:
            available_titles = [ws.title for ws in spreadsheet.worksheets()]
            resolved_title = _resolve_sheet_name(worksheet_name, available_titles)
            worksheet = spreadsheet.worksheet(resolved_title)
        values = worksheet.get_all_values()
    except Exception as exc:
        raise DataLoadError(f"Unable to read Google Sheet: {exc}") from exc

    if not values:
        raise DataLoadError("Google Sheet is empty.")

    headers, data_rows = _extract_table(rows=values, header_row=header_row)

    if not data_rows:
        raise DataLoadError("Google Sheet has no data rows.")

    return headers, data_rows, worksheet.title


def _extract_spreadsheet_id(sheet_url: str) -> Optional[str]:
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", sheet_url)
    if match:
        return match.group(1)

    if re.fullmatch(r"[a-zA-Z0-9-_]{20,}", sheet_url):
        return sheet_url

    return None


def _find_best_excel_sheet(
    file_bytes: bytes,
    filename: str,
    header_row: Optional[int] = None,
) -> tuple[Optional[str], int]:
    sheet_names = list_excel_sheets(file_bytes=file_bytes, filename=filename)
    best_sheet: Optional[str] = None
    best_score = -1

    for name in sheet_names:
        try:
            headers, rows, _ = load_from_excel_bytes(
                file_bytes=file_bytes,
                filename=filename,
                worksheet_name=name,
                header_row=header_row,
            )
            score = len(headers) * len(rows)
            if score > best_score:
                best_score = score
                best_sheet = name
        except Exception:
            continue

    return best_sheet, best_score


def _read_xlsx_rows(file_bytes: bytes, worksheet_name: Optional[str]) -> tuple[str, list[list[object]]]:
    workbook = load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
    if worksheet_name:
        resolved_name = _resolve_sheet_name(worksheet_name, workbook.sheetnames)
        worksheet = workbook[resolved_name]
    else:
        worksheet = workbook.active

    rows = [list(row) for row in worksheet.iter_rows(values_only=True)]
    return worksheet.title, rows


def _read_xls_rows(file_bytes: bytes, worksheet_name: Optional[str]) -> tuple[str, list[list[object]]]:
    workbook = xlrd.open_workbook(file_contents=file_bytes)
    if workbook.nsheets == 0:
        return "", []

    if worksheet_name:
        try:
            resolved_name = _resolve_sheet_name(worksheet_name, workbook.sheet_names())
            worksheet = workbook.sheet_by_name(resolved_name)
        except xlrd.biffh.XLRDError as exc:
            available_sheets = ", ".join(workbook.sheet_names())
            raise DataLoadError(
                f"Worksheet '{worksheet_name}' not found. Available sheets: {available_sheets}"
            ) from exc
    else:
        worksheet = workbook.sheet_by_index(0)

    rows: list[list[object]] = []
    for row_index in range(worksheet.nrows):
        parsed_row = []
        for column_index in range(worksheet.ncols):
            cell = worksheet.cell(row_index, column_index)
            if cell.ctype == xlrd.XL_CELL_DATE:
                cell_value = xlrd.xldate_as_datetime(cell.value, workbook.datemode)
            else:
                cell_value = cell.value
            parsed_row.append(cell_value)
        rows.append(parsed_row)

    return worksheet.name, rows


def _extract_table(rows: list[list[object]], header_row: Optional[int]) -> tuple[list[str], list[list[str]]]:
    trimmed_rows = _trim_table_rows(rows)
    if not trimmed_rows:
        return [], []

    if header_row is not None:
        if header_row < 1 or header_row > len(trimmed_rows):
            raise DataLoadError(
                f"Header row must be between 1 and {len(trimmed_rows)} for this sheet."
            )
        header_index = header_row - 1
    else:
        header_index = _detect_header_row(trimmed_rows)

    header_values = trimmed_rows[header_index]
    headers = _build_headers(header_values)
    column_count = len(headers)

    data_rows = []
    for row in trimmed_rows[header_index + 1 :]:
        normalized = [_format_value(cell) for cell in row[:column_count]]
        if len(normalized) < column_count:
            normalized.extend([""] * (column_count - len(normalized)))
        if any(value != "" for value in normalized):
            data_rows.append(normalized)

    return headers, data_rows


def _trim_table_rows(rows: list[list[object]]) -> list[list[object]]:
    cleaned_rows = []
    max_used_columns = 0

    for row in rows:
        values = list(row)
        while values and _is_empty(values[-1]):
            values.pop()
        if values:
            cleaned_rows.append(values)
            max_used_columns = max(max_used_columns, len(values))

    if max_used_columns == 0:
        return []

    normalized = []
    for row in cleaned_rows:
        padded = row + [""] * (max_used_columns - len(row))
        normalized.append(padded)
    return normalized


def _detect_header_row(rows: list[list[object]]) -> int:
    best_index = 0
    best_score = float("-inf")
    max_candidates = min(len(rows), 25)

    for index in range(max_candidates):
        row = rows[index]
        values = [_format_value(value) for value in row]
        non_empty_values = [value for value in values if value != ""]
        non_empty_count = len(non_empty_values)
        if non_empty_count == 0:
            continue

        text_like = sum(1 for value in non_empty_values if _is_text_like_header(value))
        numeric_like = sum(1 for value in non_empty_values if _is_numeric_like(value))
        unique_ratio = len({_canonical_text(value) for value in non_empty_values}) / max(non_empty_count, 1)
        next_rows_density = _next_rows_density(rows, start_index=index + 1, width=len(row))

        # Prefer rows that look like labels while still followed by dense data rows.
        score = (
            (non_empty_count * 3.0)
            + (text_like * 2.0)
            - (numeric_like * 1.5)
            + (unique_ratio * 2.0)
            + next_rows_density
            - (index * 0.1)
        )

        if score > best_score:
            best_score = score
            best_index = index

    return best_index


def _next_rows_density(rows: list[list[object]], start_index: int, width: int) -> float:
    if start_index >= len(rows):
        return 0.0

    look_ahead = rows[start_index : start_index + 5]
    if not look_ahead or width <= 0:
        return 0.0

    density_scores = []
    for row in look_ahead:
        limited = row[:width]
        non_empty = sum(1 for value in limited if not _is_empty(value))
        density_scores.append(non_empty / max(width, 1))

    return (sum(density_scores) / len(density_scores)) * 3.0


def _is_numeric_like(value: str) -> bool:
    if value == "":
        return False
    compact = value.replace(",", "")
    return bool(re.fullmatch(r"[-+]?\d+(\.\d+)?", compact))


def _is_text_like_header(value: str) -> bool:
    if value == "":
        return False
    if _is_numeric_like(value):
        return False
    has_letter = bool(re.search(r"[A-Za-z]", value))
    return has_letter


def _build_headers(header_values: list[object]) -> list[str]:
    headers = []
    seen = {}
    for index, value in enumerate(header_values, start=1):
        base_name = _sanitize_header_name(_format_value(value)) or f"Column {index}"
        base_name = _standardize_header_name(base_name)
        key = _canonical_text(base_name)
        count = seen.get(key, 0) + 1
        seen[key] = count
        headers.append(base_name if count == 1 else f"{base_name} ({count})")
    return headers


def _format_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    return _sanitize_text(str(value))


def _is_empty(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return _sanitize_text(value) == ""
    return False


def _resolve_sheet_name(requested_name: str, available_names: list[str]) -> str:
    requested = _canonical_text(requested_name)
    if not requested:
        raise DataLoadError("Worksheet name is empty.")

    exact_lookup = {_canonical_text(name): name for name in available_names}
    if requested in exact_lookup:
        return exact_lookup[requested]

    condensed_requested = _canonical_text(requested_name, strip_separators=True)
    condensed_lookup = {
        _canonical_text(name, strip_separators=True): name for name in available_names
    }
    if condensed_requested in condensed_lookup:
        return condensed_lookup[condensed_requested]

    available_sheets = ", ".join(available_names)
    raise DataLoadError(
        f"Worksheet '{requested_name}' not found. Available sheets: {available_sheets}"
    )


def _sanitize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    normalized = normalized.replace("\u00A0", " ")
    normalized = normalized.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _sanitize_header_name(value: str) -> str:
    cleaned = _sanitize_text(value)
    cleaned = re.sub(r"[\u200B-\u200D\uFEFF]", "", cleaned)
    return cleaned


def _canonical_text(value: str, strip_separators: bool = False) -> str:
    cleaned = _sanitize_text(value).casefold()
    if strip_separators:
        cleaned = re.sub(r"[\s_\-]+", "", cleaned)
    return cleaned


def _standardize_header_name(value: str) -> str:
    lookup_key = _canonical_text(value, strip_separators=True)
    canonical = CANONICAL_HEADER_LOOKUP.get(lookup_key)
    if canonical:
        return canonical
    return value