from __future__ import annotations

import os
import re
from collections import defaultdict
from typing import Any


class MallocTrackError(Exception):
    pass


KNOWN_MALLOC_TRACK_ARTIFACTS: dict[str, str] = {
    "log": "malloc_track_log.txt",
    "dump": "malloc_track_dump.txt",
    "btrace": "malloc_track_btrace.txt",
    "maps": "malloc_track_maps.txt",
    "summary": "malloc_track_summary.txt",
    "target_btrace": "malloc_track_target_bt.txt",
}

ARTIFACT_NAME_LOOKUP = {
    file_name.lower(): artifact_key for artifact_key, file_name in KNOWN_MALLOC_TRACK_ARTIFACTS.items()
}

SYMBOL_BINARY_FILENAMES = {"eagle_main_unstripped", "eagle_main", "eagle_main_unstripped.exe"}

SNAPSHOT_HEADER_RE = re.compile(
    r"malloc_track\s+v(?P<version>\d+)\s*\|\s*SNAPSHOT\s+#(?P<num>\d+)\s*\|\s*Uptime:\s*(?P<minutes>\d+)m\s*(?P<seconds>\d+)s\s*\|\s*VmData:\s*(?P<vmdata>[\d.,]+\s*(?:KB|kB|MB|B))",
    re.IGNORECASE,
)

SNAPSHOT_TOTALS_RE = re.compile(
    r"Allocs:\s*(?P<allocs>[\d,]+)\s*\|\s*Frees:\s*(?P<frees>[\d,]+)(?:\s*\((?P<free_pct>\d+)%\))?\s*\|\s*Live ptrs:\s*(?P<live_ptrs>[\d,]+)\s*\|\s*Evictions:\s*(?P<evictions>[\d,]+)",
    re.IGNORECASE,
)

SNAPSHOT_ROW_RE = re.compile(
    r"^\s*(?P<rank>\d+)\s+"
    r"(?P<address>0x[0-9a-fA-F]+)\s+"
    r"(?P<module>\S+)\s+"
    r"(?P<live_count>[\d,]+)\s+"
    r"(?P<delta_count>[+-][\d,]+|--)\s+"
    r"(?P<live_size>[\d.,]+\s*(?:KB|MB|B)|0)\s+"
    r"(?P<delta_size>[+-]?[\d.,]+(?:\s*(?:KB|MB|B))?|--)\s+"
    r"(?P<alloc_count>[\d,]+)\s+"
    r"(?P<free_count>[\d,]+)\s+"
    r"(?P<free_pct>\d+%)\s+"
    r"(?P<avg_size>[\d.,]+\s*(?:KB|MB|B)|0)\s+"
    r"(?P<status>.+?)\s*$"
)

SUMMARY_ROW_RE = re.compile(
    r"^\s*(?P<rank>\d+)\s+"
    r"(?P<address>0x[0-9a-fA-F]+)\s+"
    r"(?P<module>\S+)\s+"
    r"(?P<live_count>[\d,]+)\s+"
    r"(?P<live_size>[\d.,]+\s*(?:KB|MB|B)|0)\s+"
    r"(?P<alloc_count>[\d,]+)\s+"
    r"(?P<free_count>[\d,]+)\s+"
    r"(?P<free_pct>\d+%)\s+"
    r"(?P<evictions>[\d,]+)\s*$"
)

MAP_LINE_RE = re.compile(
    r"^\s*(?P<start>[0-9a-f]+)-(?P<end>[0-9a-f]+)\s+(?P<perms>\S+)\s+\S+\s+\S+\s+\S+\s*(?P<name>.*)$",
    re.IGNORECASE,
)

BACKTRACE_HEADER_RE = re.compile(
    r"^(?P<type>BT|TGT)#(?P<num>\d+)\s+alloc#(?P<alloc_num>\d+)\s+caller=(?P<caller>0x[0-9a-fA-F]+).*?sz=(?P<size>\d+)\s+depth=(?P<depth>\d+)",
    re.MULTILINE,
)

BACKTRACE_FRAME_RE = re.compile(
    r"\[(?P<idx>\d+)\]\s+(?P<address>0x[0-9a-fA-F]+)\s+(?P<module>\S+)\+(?P<offset>0x[0-9a-fA-F]+)"
)


def canonical_artifact_key(file_name: str) -> str:
    return ARTIFACT_NAME_LOOKUP.get(os.path.basename(file_name).strip().lower(), "")


def is_symbol_binary_name(file_name: str) -> bool:
    return os.path.basename(file_name).strip().lower() in SYMBOL_BINARY_FILENAMES


def _parse_int(value: str) -> int:
    return int((value or "0").replace(",", "").strip() or "0")


def _parse_percent(value: str) -> int | None:
    if not value:
        return None
    cleaned = value.replace("%", "").strip()
    return int(cleaned) if cleaned.isdigit() else None


def _parse_human_size(value: str) -> int:
    cleaned = (value or "").strip()
    if not cleaned or cleaned == "--":
        return 0
    match = re.match(r"^(?P<sign>[+-]?)(?P<num>[\d.,]+)\s*(?P<unit>KB|kB|MB|B)?$", cleaned)
    if not match:
        raise MallocTrackError(f"Unsupported size value: {value}")
    numeric_value = float(match.group("num").replace(",", ""))
    unit = (match.group("unit") or "B").upper()
    multiplier = 1
    if unit == "KB":
        multiplier = 1024
    elif unit == "MB":
        multiplier = 1024 * 1024
    parsed = int(round(numeric_value * multiplier))
    if match.group("sign") == "-":
        return -parsed
    return parsed


def _normalize_status(raw_status: str) -> tuple[str, str]:
    status_text = (raw_status or "").strip()
    lowered = status_text.lower()
    if "leak" in lowered:
        return "leak", status_text
    if "suspect" in lowered:
        return "suspect", status_text
    if "growing" in lowered:
        return "growing", status_text
    if "baseline" in lowered:
        return "baseline", status_text
    return "ok", status_text or "ok"


def parse_maps_text(text: str) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    pie_base = 0
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = MAP_LINE_RE.match(line)
        if not match:
            continue
        start = int(match.group("start"), 16)
        end = int(match.group("end"), 16)
        perms = match.group("perms")
        name = match.group("name").strip()
        basename = os.path.basename(name) if name else "???"
        entries.append(
            {
                "start": start,
                "end": end,
                "perms": perms,
                "name": name,
                "basename": basename or "???",
            }
        )
        if not pie_base and "Eagle_Main" in basename and "x" in perms:
            pie_base = start
    return {"pie_base": pie_base, "entries": entries}


def resolve_map_address(address: int, maps_payload: dict[str, Any]) -> tuple[str, int]:
    for entry in maps_payload.get("entries", []):
        if entry["start"] <= address < entry["end"]:
            return entry["basename"], address - entry["start"]
    return "???", address


def parse_backtraces_text(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    payload = (text or "").strip()
    if not payload:
        return entries

    for raw_block in re.split(r"\n(?=(?:BT|TGT)#\d+)", payload):
        block = raw_block.strip()
        if not block:
            continue
        header_match = BACKTRACE_HEADER_RE.search(block)
        if not header_match:
            continue
        entry = {
            "type": header_match.group("type"),
            "num": int(header_match.group("num")),
            "alloc_num": int(header_match.group("alloc_num")),
            "caller": header_match.group("caller").lower(),
            "size_bytes": int(header_match.group("size")),
            "depth": int(header_match.group("depth")),
            "frames": [],
        }
        for frame_match in BACKTRACE_FRAME_RE.finditer(block):
            entry["frames"].append(
                {
                    "idx": int(frame_match.group("idx")),
                    "address": frame_match.group("address").lower(),
                    "module": frame_match.group("module"),
                    "offset_hex": frame_match.group("offset"),
                    "symbol": frame_match.group("address").lower(),
                    "source_location": "",
                }
            )
        entries.append(entry)
    return entries


def _parse_snapshot_rows(block: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw_line in block.splitlines():
        match = SNAPSHOT_ROW_RE.match(raw_line)
        if not match:
            continue
        status, status_label = _normalize_status(match.group("status"))
        delta_count_raw = match.group("delta_count")
        delta_count = None if delta_count_raw == "--" else _parse_int(delta_count_raw)
        delta_size_raw = match.group("delta_size")
        delta_live_bytes = None if delta_size_raw == "--" else _parse_human_size(delta_size_raw)
        rows.append(
            {
                "rank": int(match.group("rank")),
                "address": match.group("address").lower(),
                "module": match.group("module"),
                "live_count": _parse_int(match.group("live_count")),
                "delta_count": delta_count,
                "live_bytes": _parse_human_size(match.group("live_size")),
                "delta_live_bytes": delta_live_bytes,
                "alloc_count": _parse_int(match.group("alloc_count")),
                "free_count": _parse_int(match.group("free_count")),
                "free_pct": _parse_percent(match.group("free_pct")),
                "avg_size_bytes": _parse_human_size(match.group("avg_size")),
                "status": status,
                "status_label": status_label,
                "symbol": match.group("address").lower(),
                "source_location": "",
                "module_offset_hex": "",
            }
        )
    return rows


def parse_snapshots_text(text: str) -> list[dict[str, Any]]:
    snapshots: list[dict[str, Any]] = []
    payload = text or ""
    matches = list(SNAPSHOT_HEADER_RE.finditer(payload))
    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(payload)
        block = payload[start:end]
        totals_match = SNAPSHOT_TOTALS_RE.search(block)
        health_match = re.search(r"HEALTH CHECK:\s*(?P<health>.+)", block)
        estimated_rate_match = re.search(
            r"ESTIMATED LEAK RATE:\s*~(?P<kb_per_min>[\d.,]+)\s*KB/min\s*\(~(?P<mb_per_hour>[\d.,]+)\s*MB/hour\)",
            block,
            re.IGNORECASE,
        )
        time_to_oom_match = re.search(r"TIME TO OOM.*?:\s*~(?P<hours>[\d,]+)\s+hours", block, re.IGNORECASE)
        resolve_match = re.search(r"\[RESOLVE\]\s+Top leaker:\s*(?P<address>0x[0-9a-fA-F]+)", block)
        callers = _parse_snapshot_rows(block)
        snapshots.append(
            {
                "version": int(match.group("version")),
                "num": int(match.group("num")),
                "elapsed_seconds": (int(match.group("minutes")) * 60) + int(match.group("seconds")),
                "vmdata_kb": max(_parse_human_size(match.group("vmdata")) // 1024, 0),
                "total_allocs": _parse_int(totals_match.group("allocs")) if totals_match else 0,
                "total_frees": _parse_int(totals_match.group("frees")) if totals_match else 0,
                "free_pct": _parse_percent(totals_match.group("free_pct")) if totals_match else None,
                "live_ptrs": _parse_int(totals_match.group("live_ptrs")) if totals_match else 0,
                "evictions": _parse_int(totals_match.group("evictions")) if totals_match else 0,
                "health": (health_match.group("health").strip() if health_match else "BASELINE"),
                "estimated_leak_rate_kb_per_min": float(estimated_rate_match.group("kb_per_min").replace(",", "")) if estimated_rate_match else None,
                "estimated_leak_rate_mb_per_hour": float(estimated_rate_match.group("mb_per_hour").replace(",", "")) if estimated_rate_match else None,
                "time_to_oom_hours": _parse_int(time_to_oom_match.group("hours")) if time_to_oom_match else None,
                "focus_caller": resolve_match.group("address").lower() if resolve_match else "",
                "callers": callers,
            }
        )
    return snapshots


def parse_summary_text(text: str) -> dict[str, Any]:
    payload = (text or "").strip()
    if not payload:
        return {}

    duration_match = re.search(r"Run duration:\s*(?P<minutes>\d+)m\s*(?P<seconds>\d+)s", payload)
    snapshots_match = re.search(r"Total snapshots:\s*(?P<count>[\d,]+)", payload)
    allocs_match = re.search(r"Total malloc calls:\s*(?P<count>[\d,]+)", payload)
    frees_match = re.search(r"Total frees tracked:\s*(?P<count>[\d,]+)\s*\((?P<pct>\d+)%\)", payload)
    bt_match = re.search(r"BT samples taken:\s*(?P<count>[\d,]+)", payload)
    target_bt_match = re.search(r"Targeted BTs:\s*(?P<count>[\d,]+)", payload)
    ptrmap_match = re.search(r"PtrMap occupancy:\s*(?P<used>[\d,]+)/(?P<capacity>[\d,]+)\s*\((?P<pct>\d+)%\)", payload)
    evictions_match = re.search(r"PtrMap evictions:\s*(?P<count>[\d,]+)", payload)
    verdict_match = re.search(r"VERDICT:\s*(?P<verdict>.+)", payload)

    top_exit_leakers: list[dict[str, Any]] = []
    for raw_line in payload.splitlines():
        match = SUMMARY_ROW_RE.match(raw_line)
        if not match:
            continue
        top_exit_leakers.append(
            {
                "rank": int(match.group("rank")),
                "address": match.group("address").lower(),
                "module": match.group("module"),
                "live_count": _parse_int(match.group("live_count")),
                "live_bytes": _parse_human_size(match.group("live_size")),
                "alloc_count": _parse_int(match.group("alloc_count")),
                "free_count": _parse_int(match.group("free_count")),
                "free_pct": _parse_percent(match.group("free_pct")),
                "evictions": _parse_int(match.group("evictions")),
                "symbol": match.group("address").lower(),
                "source_location": "",
                "module_offset_hex": "",
            }
        )

    return {
        "run_duration_seconds": ((int(duration_match.group("minutes")) * 60) + int(duration_match.group("seconds"))) if duration_match else None,
        "total_snapshots": _parse_int(snapshots_match.group("count")) if snapshots_match else None,
        "total_malloc_calls": _parse_int(allocs_match.group("count")) if allocs_match else None,
        "total_frees_tracked": _parse_int(frees_match.group("count")) if frees_match else None,
        "total_frees_pct": _parse_int(frees_match.group("pct")) if frees_match else None,
        "bt_samples_taken": _parse_int(bt_match.group("count")) if bt_match else None,
        "targeted_bts": _parse_int(target_bt_match.group("count")) if target_bt_match else None,
        "ptrmap_occupancy": _parse_int(ptrmap_match.group("used")) if ptrmap_match else None,
        "ptrmap_capacity": _parse_int(ptrmap_match.group("capacity")) if ptrmap_match else None,
        "ptrmap_pct": _parse_int(ptrmap_match.group("pct")) if ptrmap_match else None,
        "ptrmap_evictions": _parse_int(evictions_match.group("count")) if evictions_match else None,
        "verdict": verdict_match.group("verdict").strip() if verdict_match else "",
        "top_exit_leakers": top_exit_leakers,
    }


def _annotate_address_entry(entry: dict[str, Any], maps_payload: dict[str, Any], symbols: dict[str, dict[str, Any]]) -> None:
    address = str(entry.get("address") or entry.get("caller") or "").lower()
    if not address:
        return
    module_name, module_offset = resolve_map_address(int(address, 16), maps_payload)
    if not entry.get("module") or entry.get("module") in {"???", ""}:
        entry["module"] = module_name
    entry["module_offset_hex"] = f"0x{module_offset:x}" if module_offset >= 0 else ""
    symbol_info = symbols.get(address, {})
    symbol_name = str(symbol_info.get("func") or "???")
    source_location = str(symbol_info.get("loc") or "")
    entry["symbol"] = symbol_name if symbol_name not in {"??", "???", ""} else address
    entry["source_location"] = "" if source_location in {"", "??", "???", "??:0", "??:?"} else source_location


def _build_backtrace_groups(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        grouped[str(entry.get("caller", "")).lower()].append(entry)

    groups: list[dict[str, Any]] = []
    for caller, samples in grouped.items():
        if not samples:
            continue
        first_sample = samples[0]
        groups.append(
            {
                "address": caller,
                "symbol": first_sample.get("symbol") or caller,
                "source_location": first_sample.get("source_location") or "",
                "module": first_sample.get("module") or "",
                "module_offset_hex": first_sample.get("module_offset_hex") or "",
                "sample_count": len(samples),
                "type": first_sample.get("type") or "BT",
                "sample_size_bytes": first_sample.get("size_bytes") or 0,
                "frames": first_sample.get("frames", []),
            }
        )
    return sorted(groups, key=lambda item: item["sample_count"], reverse=True)


def _frame_display_label(frame: dict[str, Any]) -> str:
    symbol = str(frame.get("symbol") or "").strip()
    address = str(frame.get("address") or "").strip()
    if symbol and symbol not in {"??", "???", address}:
        return symbol
    return address or "???"


def _truncate_label(label: str, max_length: int = 80) -> str:
    if len(label) <= max_length:
        return label
    return f"{label[: max_length - 3]}..."


def _filtered_stack_frames(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    seen_previous = ""
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        module = str(frame.get("module") or "")
        address = str(frame.get("address") or "").lower()
        if not address:
            continue
        if module == "malloc_track.so":
            continue
        if address == seen_previous:
            continue
        filtered.append(frame)
        seen_previous = address
    return filtered


def _graph_node_color(module: str) -> str:
    if "Eagle_Main" in module:
        return "rgba(37, 99, 235, 0.85)"
    if "libc" in module:
        return "rgba(124, 58, 237, 0.85)"
    if module in {"???", ""}:
        return "rgba(107, 114, 128, 0.80)"
    return "rgba(14, 165, 233, 0.82)"


def _build_call_graph(entries: list[dict[str, Any]], max_edges: int = 48) -> dict[str, Any]:
    edge_weights: dict[tuple[str, str], int] = defaultdict(int)
    node_meta: dict[str, dict[str, str]] = {}

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        frames = _filtered_stack_frames(entry.get("frames", []))
        if len(frames) < 2:
            continue
        weight = max(1, int(entry.get("sample_count") or 1))
        for index in range(len(frames) - 1):
            callee = frames[index]
            caller = frames[index + 1]
            caller_address = str(caller.get("address") or "").lower()
            callee_address = str(callee.get("address") or "").lower()
            if not caller_address or not callee_address:
                continue
            edge_weights[(caller_address, callee_address)] += weight
            node_meta[caller_address] = {
                "label": _truncate_label(_frame_display_label(caller)),
                "full_label": _frame_display_label(caller),
                "module": str(caller.get("module") or ""),
            }
            node_meta[callee_address] = {
                "label": _truncate_label(_frame_display_label(callee)),
                "full_label": _frame_display_label(callee),
                "module": str(callee.get("module") or ""),
            }

    if not edge_weights:
        return {
            "node_labels": [],
            "node_full_labels": [],
            "node_colors": [],
            "sources": [],
            "targets": [],
            "values": [],
            "link_labels": [],
        }

    sorted_edges = sorted(edge_weights.items(), key=lambda item: item[1], reverse=True)[:max_edges]
    node_addresses: list[str] = []
    for (source_address, target_address), _ in sorted_edges:
        if source_address not in node_addresses:
            node_addresses.append(source_address)
        if target_address not in node_addresses:
            node_addresses.append(target_address)

    node_index = {address: index for index, address in enumerate(node_addresses)}
    return {
        "node_labels": [node_meta[address]["label"] for address in node_addresses],
        "node_full_labels": [node_meta[address]["full_label"] for address in node_addresses],
        "node_colors": [_graph_node_color(node_meta[address]["module"]) for address in node_addresses],
        "sources": [node_index[source] for (source, _), _ in sorted_edges],
        "targets": [node_index[target] for (_, target), _ in sorted_edges],
        "values": [weight for _, weight in sorted_edges],
        "link_labels": [
            f"{node_meta[source]['full_label']} -> {node_meta[target]['full_label']} ({weight} samples)"
            for (source, target), weight in sorted_edges
        ],
    }


def _build_primary_suspect(
    top_growth_callers: list[dict[str, Any]],
    top_exit_leakers: list[dict[str, Any]],
    sample_entries: list[dict[str, Any]],
    target_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    primary = dict(top_growth_callers[0]) if top_growth_callers else dict(top_exit_leakers[0]) if top_exit_leakers else {}
    if not primary:
        return {}

    suspect_address = str(primary.get("address") or "").lower()
    if not suspect_address:
        return primary

    exact_sample_matches = 0
    exact_target_matches = 0
    frame_sample_matches = 0
    frame_target_matches = 0
    stack_examples: list[dict[str, Any]] = []
    seen_signatures: set[tuple[str, tuple[str, ...]]] = set()

    for source_name, entries in (("target", target_entries), ("sample", sample_entries)):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            caller_address = str(entry.get("caller") or "").lower()
            frames = _filtered_stack_frames(entry.get("frames", []))
            frame_addresses = [str(frame.get("address") or "").lower() for frame in frames]
            caller_match = caller_address == suspect_address
            frame_match = suspect_address in frame_addresses
            if not caller_match and not frame_match:
                continue

            if caller_match:
                if source_name == "target":
                    exact_target_matches += 1
                else:
                    exact_sample_matches += 1
            if frame_match and not caller_match:
                if source_name == "target":
                    frame_target_matches += 1
                else:
                    frame_sample_matches += 1

            signature = (source_name, tuple(frame_addresses))
            if signature in seen_signatures or len(stack_examples) >= 4:
                continue
            seen_signatures.add(signature)
            stack_examples.append(
                {
                    "source": source_name,
                    "source_label": "Targeted" if source_name == "target" else "Sampled",
                    "match_kind": "caller" if caller_match else "frame",
                    "caller_address": caller_address,
                    "caller_symbol": entry.get("symbol") or caller_address,
                    "sample_size_bytes": entry.get("size_bytes") or 0,
                    "frames": [
                        {
                            **frame,
                            "is_suspect": str(frame.get("address") or "").lower() == suspect_address,
                        }
                        for frame in frames[:12]
                    ],
                }
            )

    primary["exact_sample_matches"] = exact_sample_matches
    primary["exact_target_matches"] = exact_target_matches
    primary["frame_sample_matches"] = frame_sample_matches
    primary["frame_target_matches"] = frame_target_matches
    primary["stack_examples"] = stack_examples
    primary["recommended_target_env"] = f"MALLOC_TRACK_TARGET={suspect_address}"
    return primary


def _build_chart_data(
    snapshots: list[dict[str, Any]],
    sample_entries: list[dict[str, Any]],
    target_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    snapshot_labels = [f"#{snapshot['num']}" for snapshot in snapshots]
    elapsed_minutes = [round(snapshot["elapsed_seconds"] / 60.0, 2) for snapshot in snapshots]
    vmdata_kb = [snapshot["vmdata_kb"] for snapshot in snapshots]
    total_allocs = [snapshot["total_allocs"] for snapshot in snapshots]
    total_frees = [snapshot["total_frees"] for snapshot in snapshots]
    live_ptrs = [snapshot["live_ptrs"] for snapshot in snapshots]

    max_bytes_by_caller: dict[str, int] = {}
    for snapshot in snapshots:
        for caller in snapshot.get("callers", []):
            address = caller["address"]
            max_bytes_by_caller[address] = max(max_bytes_by_caller.get(address, 0), caller.get("live_bytes") or 0)

    top_addresses = sorted(max_bytes_by_caller, key=max_bytes_by_caller.get, reverse=True)[:8]
    caller_trends: list[dict[str, Any]] = []
    for address in top_addresses:
        series_values: list[int] = []
        label = address
        module = ""
        for snapshot in snapshots:
            matched = next((caller for caller in snapshot.get("callers", []) if caller.get("address") == address), None)
            if matched:
                series_values.append(matched.get("live_bytes") or 0)
                label = matched.get("symbol") or address
                module = matched.get("module") or module
            else:
                series_values.append(0)
        caller_trends.append(
            {
                "address": address,
                "label": label,
                "module": module,
                "values": series_values,
            }
        )

    return {
        "snapshot_labels": snapshot_labels,
        "elapsed_minutes": elapsed_minutes,
        "vmdata_kb": vmdata_kb,
        "total_allocs": total_allocs,
        "total_frees": total_frees,
        "live_ptrs": live_ptrs,
        "caller_trends": caller_trends,
        "sample_call_graph": _build_call_graph(sample_entries),
        "target_call_graph": _build_call_graph(target_entries),
    }


def _build_analysis(
    snapshots: list[dict[str, Any]],
    summary: dict[str, Any],
    backtraces: list[dict[str, Any]],
    target_backtraces: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    latest = snapshots[-1] if snapshots else {}
    first = snapshots[0] if snapshots else {}
    latest_callers = latest.get("callers", []) if isinstance(latest, dict) else []
    elapsed_minutes = max(((latest.get("elapsed_seconds") or 0) - (first.get("elapsed_seconds") or 0)) / 60.0, 0.0)
    vmdata_growth_kb = (latest.get("vmdata_kb") or 0) - (first.get("vmdata_kb") or 0)
    vmdata_slope = round(vmdata_growth_kb / elapsed_minutes, 2) if elapsed_minutes > 0 else None
    status_counts = {"leak": 0, "suspect": 0, "growing": 0, "baseline": 0, "ok": 0}
    for caller in latest_callers:
        status_counts[caller.get("status") or "ok"] = status_counts.get(caller.get("status") or "ok", 0) + 1

    top_growth_callers = sorted(
        latest_callers,
        key=lambda caller: caller.get("delta_live_bytes") or 0,
        reverse=True,
    )[:12]
    primary_suspect = _build_primary_suspect(
        top_growth_callers,
        summary.get("top_exit_leakers", []),
        backtraces,
        target_backtraces,
    )

    return {
        "snapshot_count": len(snapshots),
        "latest_health": latest.get("health") or "",
        "latest_vmdata_kb": latest.get("vmdata_kb"),
        "vmdata_growth_kb": vmdata_growth_kb,
        "vmdata_slope_kb_per_min": vmdata_slope,
        "latest_caller_count": len(latest_callers),
        "status_counts": status_counts,
        "backtrace_sample_count": len(backtraces),
        "target_backtrace_sample_count": len(target_backtraces),
        "top_growth_callers": top_growth_callers,
        "primary_suspect": primary_suspect,
        "verdict": summary.get("verdict") or latest.get("health") or "",
        "warnings": warnings,
    }


def collect_resolvable_addresses(payload: dict[str, Any]) -> set[str]:
    addresses: set[str] = set()
    maps_payload = payload.get("maps", {})
    has_maps = bool(maps_payload.get("entries"))

    for snapshot in payload.get("snapshots", []):
        for caller in snapshot.get("callers", []):
            address = str(caller.get("address") or "").lower()
            module = str(caller.get("module") or "")
            if not address:
                continue
            if has_maps and module and module != "???" and "Eagle_Main" not in module:
                continue
            addresses.add(address)

    for key in ("samples", "target_samples"):
        for entry in payload.get("backtraces", {}).get(key, []):
            caller = str(entry.get("caller") or "").lower()
            if caller:
                addresses.add(caller)
            for frame in entry.get("frames", []):
                address = str(frame.get("address") or "").lower()
                module = str(frame.get("module") or "")
                if not address:
                    continue
                if has_maps and module and module != "???" and "Eagle_Main" not in module:
                    continue
                addresses.add(address)

    for leaker in payload.get("summary", {}).get("top_exit_leakers", []):
        address = str(leaker.get("address") or "").lower()
        if address:
            addresses.add(address)
    return addresses


def apply_symbol_resolution(
    payload: dict[str, Any],
    symbols: dict[str, dict[str, Any]] | None = None,
    resolution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    symbol_map = symbols or {}
    maps_payload = payload.get("maps", {})

    for snapshot in payload.get("snapshots", []):
        for caller in snapshot.get("callers", []):
            _annotate_address_entry(caller, maps_payload, symbol_map)

    for key in ("samples", "target_samples"):
        for entry in payload.get("backtraces", {}).get(key, []):
            caller_address = str(entry.get("caller") or "").lower()
            temp_entry = {
                "address": caller_address,
                "module": entry.get("module") or "",
                "symbol": caller_address,
                "source_location": entry.get("source_location") or "",
                "module_offset_hex": entry.get("module_offset_hex") or "",
            }
            _annotate_address_entry(temp_entry, maps_payload, symbol_map)
            entry["module"] = temp_entry["module"]
            entry["symbol"] = temp_entry["symbol"]
            entry["source_location"] = temp_entry["source_location"]
            entry["module_offset_hex"] = temp_entry["module_offset_hex"]
            for frame in entry.get("frames", []):
                _annotate_address_entry(frame, maps_payload, symbol_map)

    for leaker in payload.get("summary", {}).get("top_exit_leakers", []):
        _annotate_address_entry(leaker, maps_payload, symbol_map)

    payload["backtraces"]["groups"] = _build_backtrace_groups(payload["backtraces"].get("samples", []))
    payload["backtraces"]["target_groups"] = _build_backtrace_groups(payload["backtraces"].get("target_samples", []))
    payload["latest"] = payload.get("snapshots", [])[-1] if payload.get("snapshots") else {}
    payload["chart_data"] = _build_chart_data(
        payload.get("snapshots", []),
        payload.get("backtraces", {}).get("samples", []),
        payload.get("backtraces", {}).get("target_samples", []),
    )
    payload["analysis"] = _build_analysis(
        payload.get("snapshots", []),
        payload.get("summary", {}),
        payload.get("backtraces", {}).get("samples", []),
        payload.get("backtraces", {}).get("target_samples", []),
        payload.get("warnings", []),
    )
    payload["resolution"] = resolution or payload.get("resolution") or {
        "enabled": False,
        "resolved_count": 0,
        "address_count": 0,
        "addr2line": "",
        "binary_path": "",
        "method": "",
        "error": "",
    }
    return payload


def parse_malloc_track_artifacts(raw_artifacts: dict[str, str]) -> dict[str, Any]:
    log_text = raw_artifacts.get("log", "")
    dump_text = raw_artifacts.get("dump", "")
    if not log_text and not dump_text:
        raise MallocTrackError("Upload malloc_track_log.txt or malloc_track_dump.txt to analyze a run.")

    combined_snapshot_source = "\n".join(part for part in [log_text, dump_text] if part)
    snapshots_by_number: dict[int, dict[str, Any]] = {}
    for snapshot in parse_snapshots_text(combined_snapshot_source):
        snapshots_by_number[snapshot["num"]] = snapshot
    snapshots = [snapshots_by_number[number] for number in sorted(snapshots_by_number)]
    if not snapshots:
        raise MallocTrackError("The uploaded malloc_track files did not contain any parseable snapshots.")

    maps_payload = parse_maps_text(raw_artifacts.get("maps", ""))
    summary = parse_summary_text(raw_artifacts.get("summary", ""))
    backtraces = parse_backtraces_text(raw_artifacts.get("btrace", ""))
    target_backtraces = parse_backtraces_text(raw_artifacts.get("target_btrace", ""))

    warnings: list[str] = []
    if summary.get("total_snapshots") not in {None, 0} and summary.get("total_snapshots") != len(snapshots):
        warnings.append(
            "malloc_track_summary.txt does not match the uploaded snapshot history. The dashboard uses snapshot data as the primary view."
        )
    if not raw_artifacts.get("maps"):
        warnings.append("malloc_track_maps.txt was not provided. Module offsets and PIE-aware symbol resolution are limited.")
    if not backtraces:
        warnings.append("malloc_track_btrace.txt was not provided or did not contain parseable backtrace samples.")

    artifact_info = {
        artifact_key: {
            "filename": file_name,
            "present": bool(raw_artifacts.get(artifact_key)),
            "size_bytes": len((raw_artifacts.get(artifact_key) or "").encode("utf-8")),
        }
        for artifact_key, file_name in KNOWN_MALLOC_TRACK_ARTIFACTS.items()
    }

    payload = {
        "artifact_info": artifact_info,
        "raw_files": {key: raw_artifacts.get(key, "") for key in KNOWN_MALLOC_TRACK_ARTIFACTS},
        "summary": summary,
        "snapshots": snapshots,
        "latest": snapshots[-1],
        "maps": {
            "pie_base": maps_payload.get("pie_base", 0),
            "entry_count": len(maps_payload.get("entries", [])),
            "entries": maps_payload.get("entries", []),
        },
        "backtraces": {
            "samples": backtraces,
            "target_samples": target_backtraces,
            "groups": [],
            "target_groups": [],
        },
        "warnings": warnings,
        "resolution": {
            "enabled": False,
            "resolved_count": 0,
            "address_count": 0,
            "addr2line": "",
            "binary_path": "",
            "method": "",
            "error": "",
        },
        "analysis": {},
        "chart_data": {},
    }
    return apply_symbol_resolution(payload, symbols={})