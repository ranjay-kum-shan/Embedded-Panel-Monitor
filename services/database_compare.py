import json
import os
import sqlite3
from datetime import datetime


class DatabaseCompareError(Exception):
    pass


def analyze_database_pair(
    database_a_path: str,
    database_b_path: str,
    *,
    database_a_name: str = "",
    database_b_name: str = "",
    search_term: str = "",
    key_overrides: dict[str, list[str]] | None = None,
    diff_sample_limit: int = 25,
    search_match_limit: int = 60,
) -> dict[str, object]:
    if not os.path.isfile(database_a_path):
        raise DatabaseCompareError("Upload the first SQLite database before running compare.")
    if not os.path.isfile(database_b_path):
        raise DatabaseCompareError("Upload the second SQLite database before running compare.")

    database_a_name = database_a_name or os.path.basename(database_a_path) or "database_a.sqlite"
    database_b_name = database_b_name or os.path.basename(database_b_path) or "database_b.sqlite"
    search_term = (search_term or "").strip()
    normalized_overrides = normalize_key_overrides(key_overrides)
    diff_sample_limit = max(1, min(100, int(diff_sample_limit or 25)))
    search_match_limit = max(1, min(250, int(search_match_limit or 60)))

    with _connect_read_only(database_a_path, database_a_name) as conn_a, _connect_read_only(database_b_path, database_b_name) as conn_b:
        tables_a = _list_user_tables(conn_a)
        tables_b = _list_user_tables(conn_b)

        only_in_a = sorted(set(tables_a) - set(tables_b))
        only_in_b = sorted(set(tables_b) - set(tables_a))
        common_tables = sorted(set(tables_a) & set(tables_b))

        table_results: list[dict[str, object]] = []
        warnings: list[str] = []
        for table_name in common_tables:
            result = _compare_table(
                conn_a,
                conn_b,
                table_name,
                diff_sample_limit,
                normalized_overrides.get(table_name, []),
            )
            table_results.append(result)
            warnings.extend(result.get("warnings", []))

        search_results = {
            "enabled": bool(search_term),
            "term": search_term,
            "database_a": {
                "name": database_a_name,
                "match_count": 0,
                "matches": [],
                "truncated": False,
            },
            "database_b": {
                "name": database_b_name,
                "match_count": 0,
                "matches": [],
                "truncated": False,
            },
        }
        if search_term:
            search_results["database_a"] = _search_database(conn_a, database_a_name, search_term, search_match_limit)
            search_results["database_b"] = _search_database(conn_b, database_b_name, search_term, search_match_limit)

    table_results.sort(key=_table_sort_key)
    warning_list = _unique_messages(warnings)
    summary = _build_summary(table_results, only_in_a, only_in_b, len(tables_a), len(tables_b), search_results)

    return {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "database_a_name": database_a_name,
            "database_b_name": database_b_name,
            "search_term": search_term,
            "key_overrides": normalized_overrides,
            "diff_sample_limit": diff_sample_limit,
            "search_match_limit": search_match_limit,
        },
        "summary": summary,
        "tables_only_in_a": only_in_a,
        "tables_only_in_b": only_in_b,
        "table_results": table_results,
        "warnings": warning_list,
        "search": search_results,
    }


def parse_key_override_text(override_text: str) -> dict[str, list[str]]:
    override_text = str(override_text or "")
    parsed: dict[str, list[str]] = {}
    invalid_lines: list[str] = []

    for raw_line in override_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            invalid_lines.append(line)
            continue
        table_name, raw_columns = line.split("=", 1)
        normalized_table = str(table_name).strip()
        columns = [column.strip() for column in str(raw_columns).split(",") if column.strip()]
        if not normalized_table or not columns:
            invalid_lines.append(line)
            continue
        parsed[normalized_table] = columns

    if invalid_lines:
        joined = "; ".join(invalid_lines)
        raise DatabaseCompareError(
            "Invalid table key override format. Use one line per table such as 'users=id' or 'accounts=account_id,site_id'. "
            f"Problem lines: {joined}"
        )

    return normalize_key_overrides(parsed)


def normalize_key_overrides(key_overrides: dict[str, list[str]] | None) -> dict[str, list[str]]:
    normalized: dict[str, list[str]] = {}
    if not isinstance(key_overrides, dict):
        return normalized

    for table_name, columns in key_overrides.items():
        cleaned_table = str(table_name or "").strip()
        if not cleaned_table or not isinstance(columns, list):
            continue
        cleaned_columns: list[str] = []
        seen: set[str] = set()
        for column_name in columns:
            cleaned_column = str(column_name or "").strip()
            if not cleaned_column or cleaned_column in seen:
                continue
            seen.add(cleaned_column)
            cleaned_columns.append(cleaned_column)
        if cleaned_columns:
            normalized[cleaned_table] = cleaned_columns
    return normalized


def _connect_read_only(database_path: str, display_name: str) -> sqlite3.Connection:
    try:
        database_uri = f"file:{os.path.abspath(database_path)}?mode=ro"
        connection = sqlite3.connect(database_uri, uri=True)
        connection.execute("PRAGMA schema_version")
        return connection
    except sqlite3.DatabaseError as exc:
        raise DatabaseCompareError(f"{display_name} is not a readable SQLite database: {exc}") from exc


def _quote_identifier(identifier: str) -> str:
    return '"' + str(identifier).replace('"', '""') + '"'


def _list_user_tables(connection: sqlite3.Connection) -> list[str]:
    cursor = connection.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    return [str(row[0]) for row in cursor.fetchall()]


def _load_table_schema(connection: sqlite3.Connection, table_name: str) -> list[dict[str, object]]:
    cursor = connection.cursor()
    cursor.execute(f"PRAGMA table_info({_quote_identifier(table_name)})")
    schema: list[dict[str, object]] = []
    for cid, name, col_type, notnull, default_value, pk in cursor.fetchall():
        schema.append(
            {
                "cid": int(cid),
                "name": str(name),
                "type": str(col_type or ""),
                "notnull": bool(notnull),
                "default": _normalize_value(default_value),
                "pk": int(pk or 0),
            }
        )
    return schema


def _load_table_rows(
    connection: sqlite3.Connection,
    table_name: str,
    column_names: list[str],
) -> list[dict[str, object]]:
    if not column_names:
        return []

    cursor = connection.cursor()
    select_columns = ", ".join(_quote_identifier(name) for name in column_names)
    cursor.execute(f"SELECT {select_columns} FROM {_quote_identifier(table_name)}")

    rows: list[dict[str, object]] = []
    for raw_row in cursor.fetchall():
        rows.append(
            {
                column_name: _normalize_value(raw_row[index])
                for index, column_name in enumerate(column_names)
            }
        )
    return rows


def _normalize_value(value: object) -> object:
    if isinstance(value, bytes):
        if len(value) <= 24:
            return f"0x{value.hex()}"
        return f"<{len(value)} bytes> 0x{value[:16].hex()}..."
    if isinstance(value, memoryview):
        return _normalize_value(value.tobytes())
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _pk_columns(schema: list[dict[str, object]]) -> list[str]:
    pk_entries = [column for column in schema if int(column.get("pk", 0) or 0) > 0]
    pk_entries.sort(key=lambda column: int(column.get("pk", 0) or 0))
    return [str(column.get("name", "")) for column in pk_entries if column.get("name")]


def _compare_table(
    connection_a: sqlite3.Connection,
    connection_b: sqlite3.Connection,
    table_name: str,
    diff_sample_limit: int,
    key_override_columns: list[str],
) -> dict[str, object]:
    schema_a = _load_table_schema(connection_a, table_name)
    schema_b = _load_table_schema(connection_b, table_name)
    columns_a = [str(column.get("name", "")) for column in schema_a if column.get("name")]
    columns_b = [str(column.get("name", "")) for column in schema_b if column.get("name")]
    rows_a = _load_table_rows(connection_a, table_name, columns_a)
    rows_b = _load_table_rows(connection_b, table_name, columns_b)

    common_columns = [column_name for column_name in columns_a if column_name in set(columns_b)]
    schema_differences = _compare_schema(schema_a, schema_b)
    schema_equal = not schema_differences
    key_strategy, key_columns, key_label, key_warning = _pick_key_strategy(
        schema_a,
        schema_b,
        rows_a,
        rows_b,
        common_columns,
        key_override_columns,
    )
    warnings = [warning for warning in [key_warning] if warning]

    data_compare_skipped = False
    row_differences: dict[str, object]
    if not common_columns:
        data_compare_skipped = True
        warnings.append(
            f"Table {table_name} has no common columns between the two databases, so row-level comparison was skipped."
        )
        row_differences = {
            "only_in_a_count": 0,
            "only_in_b_count": 0,
            "changed_count": 0,
            "only_in_a_sample": [],
            "only_in_b_sample": [],
            "changed_sample": [],
        }
    else:
        row_differences = _compare_rows(
            rows_a,
            rows_b,
            common_columns,
            key_strategy,
            key_columns,
            diff_sample_limit,
        )

    data_equal = (
        not data_compare_skipped
        and int(row_differences.get("only_in_a_count", 0) or 0) == 0
        and int(row_differences.get("only_in_b_count", 0) or 0) == 0
        and int(row_differences.get("changed_count", 0) or 0) == 0
        and len(rows_a) == len(rows_b)
    )
    if data_compare_skipped:
        data_equal = len(rows_a) == len(rows_b)

    status = _derive_table_status(schema_equal, data_equal, len(rows_a), len(rows_b), data_compare_skipped)
    return {
        "name": table_name,
        "status": status,
        "schema_equal": schema_equal,
        "data_equal": data_equal,
        "data_compare_skipped": data_compare_skipped,
        "row_count_a": len(rows_a),
        "row_count_b": len(rows_b),
        "row_delta": len(rows_b) - len(rows_a),
        "comparison_key_strategy": key_strategy,
        "comparison_key_columns": key_columns,
        "comparison_key_label": key_label,
        "key_override_requested": bool(key_override_columns),
        "key_override_columns": key_override_columns,
        "key_override_applied": key_strategy == "override-key",
        "schema_differences": schema_differences,
        "row_differences": row_differences,
        "warnings": warnings,
    }


def _compare_schema(
    schema_a: list[dict[str, object]],
    schema_b: list[dict[str, object]],
) -> list[dict[str, object]]:
    differences: list[dict[str, object]] = []
    names_a = [str(column.get("name", "")) for column in schema_a if column.get("name")]
    names_b = [str(column.get("name", "")) for column in schema_b if column.get("name")]

    only_in_a = [name for name in names_a if name not in set(names_b)]
    only_in_b = [name for name in names_b if name not in set(names_a)]
    if only_in_a:
        differences.append({"kind": "columns_only_in_a", "columns": only_in_a})
    if only_in_b:
        differences.append({"kind": "columns_only_in_b", "columns": only_in_b})

    schema_by_name_a = {str(column.get("name", "")): column for column in schema_a if column.get("name")}
    schema_by_name_b = {str(column.get("name", "")): column for column in schema_b if column.get("name")}
    for column_name in [name for name in names_a if name in schema_by_name_b]:
        left = schema_by_name_a[column_name]
        right = schema_by_name_b[column_name]
        if (
            str(left.get("type", "")) != str(right.get("type", ""))
            or bool(left.get("notnull", False)) != bool(right.get("notnull", False))
            or _stable_json(left.get("default")) != _stable_json(right.get("default"))
            or int(left.get("pk", 0) or 0) != int(right.get("pk", 0) or 0)
        ):
            differences.append(
                {
                    "kind": "column_mismatch",
                    "column": column_name,
                    "database_a": {
                        "type": left.get("type", ""),
                        "notnull": bool(left.get("notnull", False)),
                        "default": left.get("default"),
                        "pk": int(left.get("pk", 0) or 0),
                    },
                    "database_b": {
                        "type": right.get("type", ""),
                        "notnull": bool(right.get("notnull", False)),
                        "default": right.get("default"),
                        "pk": int(right.get("pk", 0) or 0),
                    },
                }
            )

    if names_a == names_b:
        return differences
    if [name for name in names_a if name in set(names_b)] == [name for name in names_b if name in set(names_a)]:
        return differences
    differences.append(
        {
            "kind": "column_order",
            "database_a": names_a,
            "database_b": names_b,
        }
    )
    return differences


def _pick_key_strategy(
    schema_a: list[dict[str, object]],
    schema_b: list[dict[str, object]],
    rows_a: list[dict[str, object]],
    rows_b: list[dict[str, object]],
    common_columns: list[str],
    key_override_columns: list[str],
) -> tuple[str, list[str], str, str]:
    if key_override_columns:
        available_columns = set(common_columns)
        missing_columns = [column_name for column_name in key_override_columns if column_name not in available_columns]
        if missing_columns:
            warning = (
                f"Key override for table could not be applied because these columns are missing from one side: {', '.join(missing_columns)}."
            )
            return "row-index", [], "Row order fallback", warning

        if _key_columns_are_unique(rows_a, key_override_columns) and _key_columns_are_unique(rows_b, key_override_columns):
            label = "Override key: " + ", ".join(key_override_columns)
            return "override-key", key_override_columns, label, ""

        warning = (
            f"Key override columns '{', '.join(key_override_columns)}' are not unique in both databases, so row order is used for row-level compare."
        )
        return "row-index", [], "Row order fallback", warning

    pk_a = _pk_columns(schema_a)
    pk_b = _pk_columns(schema_b)
    if pk_a and pk_a == pk_b and all(column_name in set(common_columns) for column_name in pk_a):
        label = "Primary key: " + ", ".join(pk_a)
        return "primary-key", pk_a, label, ""

    if common_columns:
        fallback_column = common_columns[0]
        unique_a = _column_is_unique(rows_a, fallback_column)
        unique_b = _column_is_unique(rows_b, fallback_column)
        if unique_a and unique_b:
            label = f"First common column fallback: {fallback_column}"
            return "first-column", [fallback_column], label, ""
        warning = (
            f"Fallback comparison column '{fallback_column}' contains duplicate values, so row order is used for row-level compare."
        )
        return "row-index", [], "Row order fallback", warning

    return "row-index", [], "Row order fallback", ""


def _column_is_unique(rows: list[dict[str, object]], column_name: str) -> bool:
    seen: set[str] = set()
    for row in rows:
        marker = _stable_json(row.get(column_name))
        if marker in seen:
            return False
        seen.add(marker)
    return True


def _key_columns_are_unique(rows: list[dict[str, object]], key_columns: list[str]) -> bool:
    seen: set[str] = set()
    for row in rows:
        marker = _stable_json({column_name: row.get(column_name) for column_name in key_columns})
        if marker in seen:
            return False
        seen.add(marker)
    return True


def _compare_rows(
    rows_a: list[dict[str, object]],
    rows_b: list[dict[str, object]],
    comparable_columns: list[str],
    key_strategy: str,
    key_columns: list[str],
    diff_sample_limit: int,
) -> dict[str, object]:
    indexed_a = _index_rows(rows_a, comparable_columns, key_strategy, key_columns)
    indexed_b = _index_rows(rows_b, comparable_columns, key_strategy, key_columns)
    all_keys = sorted(set(indexed_a.keys()) | set(indexed_b.keys()))

    only_in_a_sample: list[dict[str, object]] = []
    only_in_b_sample: list[dict[str, object]] = []
    changed_sample: list[dict[str, object]] = []
    only_in_a_count = 0
    only_in_b_count = 0
    changed_count = 0

    for key in all_keys:
        left = indexed_a.get(key)
        right = indexed_b.get(key)
        if left and not right:
            only_in_a_count += 1
            if len(only_in_a_sample) < diff_sample_limit:
                only_in_a_sample.append(
                    {
                        "key": left["key_label"],
                        "row": left["full_row"],
                    }
                )
            continue

        if right and not left:
            only_in_b_count += 1
            if len(only_in_b_sample) < diff_sample_limit:
                only_in_b_sample.append(
                    {
                        "key": right["key_label"],
                        "row": right["full_row"],
                    }
                )
            continue

        if not left or not right:
            continue

        if left["compare_row"] != right["compare_row"]:
            changed_count += 1
            if len(changed_sample) < diff_sample_limit:
                changed_columns = [
                    column_name
                    for column_name in comparable_columns
                    if _stable_json(left["compare_row"].get(column_name))
                    != _stable_json(right["compare_row"].get(column_name))
                ]
                changed_sample.append(
                    {
                        "key": left["key_label"],
                        "changed_columns": changed_columns,
                        "row_a": left["full_row"],
                        "row_b": right["full_row"],
                    }
                )

    return {
        "only_in_a_count": only_in_a_count,
        "only_in_b_count": only_in_b_count,
        "changed_count": changed_count,
        "only_in_a_sample": only_in_a_sample,
        "only_in_b_sample": only_in_b_sample,
        "changed_sample": changed_sample,
    }


def _index_rows(
    rows: list[dict[str, object]],
    comparable_columns: list[str],
    key_strategy: str,
    key_columns: list[str],
) -> dict[str, dict[str, object]]:
    indexed: dict[str, dict[str, object]] = {}
    for row_number, row in enumerate(rows, start=1):
        compare_row = {column_name: row.get(column_name) for column_name in comparable_columns}
        if key_strategy == "row-index":
            key_id = str(row_number)
            key_label = f"row {row_number}"
        else:
            key_values = {column_name: row.get(column_name) for column_name in key_columns}
            key_id = _stable_json(key_values)
            key_label = ", ".join(f"{name}={row.get(name)!r}" for name in key_columns)
        indexed[key_id] = {
            "key_label": key_label,
            "compare_row": compare_row,
            "full_row": row,
        }
    return indexed


def _derive_table_status(
    schema_equal: bool,
    data_equal: bool,
    row_count_a: int,
    row_count_b: int,
    data_compare_skipped: bool,
) -> str:
    if schema_equal and data_equal and row_count_a == row_count_b:
        return "identical"
    if not schema_equal and not data_equal:
        return "schema-and-data-diff"
    if not schema_equal:
        return "schema-diff"
    if data_compare_skipped and row_count_a != row_count_b:
        return "row-count-diff"
    return "data-diff"


def _search_database(
    connection: sqlite3.Connection,
    database_name: str,
    search_term: str,
    search_match_limit: int,
) -> dict[str, object]:
    matches: list[dict[str, object]] = []
    truncated = False
    remaining = search_match_limit

    for table_name in _list_user_tables(connection):
        if remaining <= 0:
            truncated = True
            break

        schema = _load_table_schema(connection, table_name)
        column_names = [str(column.get("name", "")) for column in schema if column.get("name")]
        if not column_names:
            continue

        cursor = connection.cursor()
        quoted_table = _quote_identifier(table_name)
        for column_name in column_names:
            if remaining <= 0:
                truncated = True
                break
            query = (
                f"SELECT rowid, * FROM {quoted_table} "
                f"WHERE CAST({_quote_identifier(column_name)} AS TEXT) LIKE ? LIMIT ?"
            )
            try:
                cursor.execute(query, (f"%{search_term}%", remaining))
            except sqlite3.DatabaseError:
                continue

            for row in cursor.fetchall():
                row_values = {
                    name: _normalize_value(row[index + 1])
                    for index, name in enumerate(column_names)
                }
                matches.append(
                    {
                        "table": table_name,
                        "column": column_name,
                        "rowid": int(row[0]),
                        "value": row_values.get(column_name),
                        "row_preview": _preview_row(row_values),
                    }
                )
                remaining -= 1
                if remaining <= 0:
                    truncated = True
                    break

    return {
        "name": database_name,
        "match_count": len(matches),
        "matches": matches,
        "truncated": truncated,
    }


def _preview_row(row_values: dict[str, object], limit: int = 6) -> dict[str, object]:
    preview: dict[str, object] = {}
    for index, (key, value) in enumerate(row_values.items()):
        if index >= limit:
            break
        preview[key] = value
    if len(row_values) > limit:
        preview["..."] = f"{len(row_values) - limit} more columns"
    return preview


def _build_summary(
    table_results: list[dict[str, object]],
    only_in_a: list[str],
    only_in_b: list[str],
    table_count_a: int,
    table_count_b: int,
    search_results: dict[str, object],
) -> dict[str, object]:
    identical = 0
    schema_diff = 0
    data_diff = 0
    row_count_diff = 0
    for result in table_results:
        status = str(result.get("status", ""))
        if status == "identical":
            identical += 1
        if not bool(result.get("schema_equal", False)):
            schema_diff += 1
        if not bool(result.get("data_equal", False)):
            data_diff += 1
        if status == "row-count-diff":
            row_count_diff += 1

    search_match_count = int(search_results.get("database_a", {}).get("match_count", 0) or 0) + int(
        search_results.get("database_b", {}).get("match_count", 0) or 0
    )
    return {
        "table_count_a": table_count_a,
        "table_count_b": table_count_b,
        "common_table_count": len(table_results),
        "only_in_a_count": len(only_in_a),
        "only_in_b_count": len(only_in_b),
        "identical_tables": identical,
        "schema_diff_tables": schema_diff,
        "data_diff_tables": data_diff,
        "row_count_diff_tables": row_count_diff,
        "diff_table_count": len([result for result in table_results if result.get("status") != "identical"]),
        "search_match_count": search_match_count,
    }


def _table_sort_key(result: dict[str, object]) -> tuple[int, str]:
    severity = {
        "schema-and-data-diff": 0,
        "schema-diff": 1,
        "data-diff": 2,
        "row-count-diff": 3,
        "identical": 4,
    }
    status = str(result.get("status", "identical"))
    return severity.get(status, 9), str(result.get("name", "")).lower()


def _stable_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, default=str)


def _unique_messages(messages: list[str]) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for message in messages:
        cleaned = str(message or "").strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique.append(cleaned)
    return unique