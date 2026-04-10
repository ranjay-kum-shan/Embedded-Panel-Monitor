from __future__ import annotations

from bisect import bisect_right
import os
import subprocess
from typing import Iterable, Any

try:
    import itanium_demangler
except Exception:
    itanium_demangler = None

try:
    from elftools.dwarf.descriptions import describe_form_class
    from elftools.elf.elffile import ELFFile
    from elftools.elf.sections import SymbolTableSection
except Exception:
    describe_form_class = None
    ELFFile = None
    SymbolTableSection = None


ADDR2LINE_CANDIDATES = [
    "arm-fslc-linux-gnueabi-addr2line",
    "arm-poky-linux-gnueabi-addr2line",
    "arm-linux-gnueabi-addr2line",
    "arm-linux-gnueabihf-addr2line",
    "addr2line",
]


def find_addr2line(preferred: str | None = None) -> str:
    candidates = [preferred] if preferred else []
    candidates.extend(ADDR2LINE_CANDIDATES)
    for candidate in candidates:
        if not candidate:
            continue
        try:
            completed = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
        if completed.returncode == 0:
            return candidate
    return ""


def build_unresolved_symbols(addresses: Iterable[str]) -> dict[str, dict[str, Any]]:
    return {
        address: {"func": "???", "loc": "???", "resolved": False}
        for address in sorted({address for address in addresses if address})
    }


def _normalize_lookup_addresses(addresses: list[str], pie_base: int) -> dict[str, int]:
    lookup_addresses: dict[str, int] = {}
    for address in addresses:
        runtime_address = int(address, 16)
        if pie_base and runtime_address >= pie_base:
            lookup_addresses[address] = runtime_address - pie_base
        else:
            lookup_addresses[address] = runtime_address
    return lookup_addresses


def _demangle_symbol(symbol_name: str) -> str:
    cleaned = (symbol_name or "").strip()
    if not cleaned:
        return "???"
    if itanium_demangler and cleaned.startswith("_Z"):
        mangled_base, separator, suffix = cleaned.partition(".")
        try:
            demangled = str(itanium_demangler.parse(mangled_base))
            return f"{demangled}{separator}{suffix}" if separator else demangled
        except Exception:
            return cleaned
    return cleaned


def _decode_bytes(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _resolve_file_path(file_entry: object, include_directories: list[str], comp_dir: str) -> str:
    name = _decode_bytes(getattr(file_entry, "name", ""))
    if not name:
        return "???"
    if os.path.isabs(name):
        return os.path.normpath(name)

    dir_index = getattr(file_entry, "dir_index", 0) or 0
    try:
        dir_index = int(dir_index)
    except Exception:
        dir_index = 0

    base_dir = ""
    if dir_index > 0 and dir_index <= len(include_directories):
        base_dir = include_directories[dir_index - 1]
    elif comp_dir:
        base_dir = comp_dir

    if base_dir:
        return os.path.normpath(os.path.join(base_dir, name))
    return name


def _build_symbol_index(elffile: ELFFile) -> tuple[list[int], list[dict[str, Any]]]:
    raw_symbols: dict[tuple[int, int, str], dict[str, Any]] = {}
    for section in elffile.iter_sections():
        if SymbolTableSection is None or not isinstance(section, SymbolTableSection):
            continue
        for symbol in section.iter_symbols():
            entry = symbol.entry
            symbol_type = entry["st_info"]["type"]
            if symbol_type not in {"STT_FUNC", "STT_NOTYPE"}:
                continue
            start = int(entry["st_value"] or 0)
            size = int(entry["st_size"] or 0)
            name = _demangle_symbol(symbol.name)
            if start <= 0 or not name or name == "???":
                continue
            raw_symbols[(start, size, name)] = {
                "start": start,
                "size": size,
                "end": start + size if size > 0 else start,
                "name": name,
            }

    symbols = sorted(raw_symbols.values(), key=lambda item: (item["start"], item["end"], item["name"]))
    for index, symbol in enumerate(symbols):
        if symbol["end"] > symbol["start"]:
            continue
        next_start = symbols[index + 1]["start"] if index + 1 < len(symbols) else symbol["start"]
        symbol["end"] = next_start
    return [symbol["start"] for symbol in symbols], symbols


def _build_dwarf_function_index(elffile: ELFFile) -> tuple[list[int], list[dict[str, Any]]]:
    if describe_form_class is None or not elffile.has_dwarf_info():
        return [], []

    function_entries: dict[tuple[int, int, str], dict[str, Any]] = {}
    dwarf_info = elffile.get_dwarf_info()
    for cu in dwarf_info.iter_CUs():
        for die in cu.iter_DIEs():
            if die.tag != "DW_TAG_subprogram":
                continue
            low_pc_attr = die.attributes.get("DW_AT_low_pc")
            high_pc_attr = die.attributes.get("DW_AT_high_pc")
            name_attr = die.attributes.get("DW_AT_name")
            if not low_pc_attr or not high_pc_attr or not name_attr:
                continue

            start = int(low_pc_attr.value)
            high_pc_class = describe_form_class(high_pc_attr.form)
            if high_pc_class == "address":
                end = int(high_pc_attr.value)
            else:
                end = start + int(high_pc_attr.value)

            name = _decode_bytes(name_attr.value)
            if start <= 0 or end <= start or not name:
                continue
            function_entries[(start, end, name)] = {
                "start": start,
                "end": end,
                "name": name,
            }

    functions = sorted(function_entries.values(), key=lambda item: (item["start"], item["end"], item["name"]))
    return [entry["start"] for entry in functions], functions


def _build_line_index(elffile: ELFFile) -> tuple[list[int], list[dict[str, Any]]]:
    if not elffile.has_dwarf_info():
        return [], []

    line_entries: list[dict[str, Any]] = []
    dwarf_info = elffile.get_dwarf_info()
    for cu in dwarf_info.iter_CUs():
        line_program = dwarf_info.line_program_for_CU(cu)
        if line_program is None:
            continue
        top_die = cu.get_top_DIE()
        comp_dir_attr = top_die.attributes.get("DW_AT_comp_dir")
        comp_dir = _decode_bytes(comp_dir_attr.value if comp_dir_attr else "")
        include_directories = [_decode_bytes(value) for value in line_program["include_directory"]]
        file_entries = list(line_program["file_entry"])

        previous_state = None
        for entry in line_program.get_entries():
            state = entry.state
            if state is None:
                continue
            if previous_state and state.address > previous_state.address:
                file_index = getattr(previous_state, "file", 0) or 0
                file_path = "???"
                if file_index > 0 and file_index <= len(file_entries):
                    file_path = _resolve_file_path(file_entries[file_index - 1], include_directories, comp_dir)
                line_number = getattr(previous_state, "line", 0) or 0
                line_entries.append(
                    {
                        "start": int(previous_state.address),
                        "end": int(state.address),
                        "file": file_path,
                        "line": int(line_number),
                    }
                )
            previous_state = None if state.end_sequence else state

    line_entries.sort(key=lambda item: (item["start"], item["end"]))
    return [entry["start"] for entry in line_entries], line_entries


def _lookup_symbol_name(address: int, symbol_starts: list[int], symbol_entries: list[dict[str, Any]]) -> str:
    if not symbol_starts:
        return "???"
    index = bisect_right(symbol_starts, address) - 1
    if index < 0:
        return "???"
    symbol_entry = symbol_entries[index]
    if address < symbol_entry["start"]:
        return "???"
    next_start = symbol_entries[index + 1]["start"] if index + 1 < len(symbol_entries) else None
    if symbol_entry["end"] > symbol_entry["start"] and address >= symbol_entry["end"] and next_start is not None and address < next_start:
        return "???"
    if next_start is not None and address >= next_start and symbol_entry["end"] <= symbol_entry["start"]:
        return "???"
    offset = max(0, address - symbol_entry["start"])
    if offset:
        return f"{symbol_entry['name']} + 0x{offset:x}"
    return symbol_entry["name"]


def _lookup_dwarf_function_name(address: int, function_starts: list[int], function_entries: list[dict[str, Any]]) -> str:
    if not function_starts:
        return "???"
    index = bisect_right(function_starts, address) - 1
    if index < 0:
        return "???"
    function_entry = function_entries[index]
    if not (function_entry["start"] <= address < function_entry["end"]):
        return "???"
    offset = max(0, address - function_entry["start"])
    if offset:
        return f"{function_entry['name']} + 0x{offset:x}"
    return function_entry["name"]


def _lookup_source_location(address: int, line_starts: list[int], line_entries: list[dict[str, Any]]) -> str:
    if not line_starts:
        return "???"
    index = bisect_right(line_starts, address) - 1
    if index < 0:
        return "???"
    line_entry = line_entries[index]
    if not (line_entry["start"] <= address < line_entry["end"]):
        return "???"
    if line_entry["file"] in {"", "???"}:
        return "???"
    line_number = line_entry["line"]
    if line_number > 0:
        return f"{line_entry['file']}:{line_number}"
    return line_entry["file"]


def _resolve_with_python_elf(
    unique_addresses: list[str],
    binary_path: str,
    lookup_addresses: dict[str, int],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    if ELFFile is None or SymbolTableSection is None:
        return build_unresolved_symbols(unique_addresses), {
            "enabled": False,
            "resolved_count": 0,
            "address_count": len(unique_addresses),
            "addr2line": "",
            "binary_path": binary_path,
            "method": "Python ELF/DWARF",
            "error": "pyelftools is not available on the app host.",
        }

    try:
        with open(binary_path, "rb") as handle:
            elffile = ELFFile(handle)
            function_starts, function_entries = _build_dwarf_function_index(elffile)
            symbol_starts, symbol_entries = _build_symbol_index(elffile)
            line_starts, line_entries = _build_line_index(elffile)
    except Exception as exc:
        return build_unresolved_symbols(unique_addresses), {
            "enabled": False,
            "resolved_count": 0,
            "address_count": len(unique_addresses),
            "addr2line": "",
            "binary_path": binary_path,
            "method": "Python ELF/DWARF",
            "error": f"Python ELF resolver failed: {exc}",
        }

    symbols: dict[str, dict[str, Any]] = {}
    resolved_count = 0
    for address in unique_addresses:
        lookup_address = lookup_addresses[address]
        function_name = _lookup_dwarf_function_name(lookup_address, function_starts, function_entries)
        if function_name in {"??", "???", ""}:
            function_name = _lookup_symbol_name(lookup_address, symbol_starts, symbol_entries)
        location = _lookup_source_location(lookup_address, line_starts, line_entries)
        resolved = function_name not in {"??", "???", ""} or location not in {"??:0", "??:?", "??", "???", ""}
        if resolved:
            resolved_count += 1
        symbols[address] = {
            "func": function_name or "???",
            "loc": location or "???",
            "resolved": resolved,
        }

    error_text = ""
    if not resolved_count:
        error_text = "Python ELF resolver could not resolve any symbols from the provided binary."

    return symbols, {
        "enabled": resolved_count > 0,
        "resolved_count": resolved_count,
        "address_count": len(unique_addresses),
        "addr2line": "",
        "binary_path": binary_path,
        "method": "Python ELF/DWARF",
        "error": error_text,
    }


def _resolve_with_addr2line(
    unique_addresses: list[str],
    binary_path: str,
    lookup_addresses: dict[str, int],
    addr2line_cmd: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    lookup_arguments = [f"0x{lookup_addresses[address]:x}" for address in unique_addresses]

    try:
        completed = subprocess.run(
            [addr2line_cmd, "-e", binary_path, "-f", "-C", *lookup_arguments],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return build_unresolved_symbols(unique_addresses), {
            "enabled": False,
            "resolved_count": 0,
            "address_count": len(unique_addresses),
            "addr2line": addr2line_cmd,
            "binary_path": binary_path,
            "method": "addr2line",
            "error": "addr2line timed out while resolving symbols.",
        }
    except OSError as exc:
        return build_unresolved_symbols(unique_addresses), {
            "enabled": False,
            "resolved_count": 0,
            "address_count": len(unique_addresses),
            "addr2line": addr2line_cmd,
            "binary_path": binary_path,
            "method": "addr2line",
            "error": str(exc),
        }

    output_lines = completed.stdout.splitlines()
    symbols: dict[str, dict[str, Any]] = {}
    resolved_count = 0
    for index, address in enumerate(unique_addresses):
        func_index = index * 2
        loc_index = func_index + 1
        function_name = output_lines[func_index].strip() if func_index < len(output_lines) else "???"
        location = output_lines[loc_index].strip() if loc_index < len(output_lines) else "???"
        resolved = function_name not in {"??", "???", ""} or location not in {"??:0", "??:?", "??", "???", ""}
        if resolved:
            resolved_count += 1
        symbols[address] = {
            "func": function_name or "???",
            "loc": location or "???",
            "resolved": resolved,
        }

    error_text = ""
    if completed.returncode != 0 and not resolved_count:
        error_text = completed.stderr.strip() or "addr2line failed to resolve symbols."

    return symbols, {
        "enabled": resolved_count > 0,
        "resolved_count": resolved_count,
        "address_count": len(unique_addresses),
        "addr2line": addr2line_cmd,
        "binary_path": binary_path,
        "method": "addr2line",
        "error": error_text,
    }


def resolve_addresses(
    addresses: Iterable[str],
    binary_path: str | None,
    pie_base: int = 0,
    preferred_addr2line: str | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    unique_addresses = sorted({address for address in addresses if address})
    if not unique_addresses:
        return {}, {"enabled": False, "resolved_count": 0, "address_count": 0, "error": ""}

    if not binary_path or not os.path.isfile(binary_path):
        return build_unresolved_symbols(unique_addresses), {
            "enabled": False,
            "resolved_count": 0,
            "address_count": len(unique_addresses),
            "addr2line": "",
            "binary_path": binary_path or "",
            "method": "",
            "error": "Unstripped Eagle_Main binary not provided.",
        }

    lookup_addresses = _normalize_lookup_addresses(unique_addresses, pie_base)
    addr2line_cmd = find_addr2line(preferred_addr2line)
    addr2line_error = "addr2line was not found on the app host."
    if addr2line_cmd:
        symbols, metadata = _resolve_with_addr2line(unique_addresses, binary_path, lookup_addresses, addr2line_cmd)
        if metadata.get("resolved_count"):
            return symbols, metadata
        addr2line_error = str(metadata.get("error") or addr2line_error)

    symbols, metadata = _resolve_with_python_elf(unique_addresses, binary_path, lookup_addresses)
    if metadata.get("resolved_count"):
        if addr2line_cmd and addr2line_error and not metadata.get("error"):
            metadata["fallback_note"] = addr2line_error
        elif not addr2line_cmd:
            metadata["fallback_note"] = addr2line_error
        return symbols, metadata

    metadata["error"] = str(metadata.get("error") or addr2line_error)
    return symbols, metadata