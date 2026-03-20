from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def _parse_timestamp(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _coerce_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_metric_points(
    history: list[dict[str, Any]],
    process_name: str,
    metric_name: str,
    window_seconds: int | None,
) -> list[tuple[datetime, float]]:
    latest_timestamp = _parse_timestamp(history[-1].get("timestamp", "")) if history else None
    cutoff = latest_timestamp - timedelta(seconds=window_seconds) if latest_timestamp and window_seconds is not None else None
    points: list[tuple[datetime, float]] = []

    for sample in history:
        timestamp = _parse_timestamp(sample.get("timestamp", ""))
        if not timestamp:
            continue
        if cutoff and timestamp < cutoff:
            continue
        process_metrics = sample.get("processes", {}).get(process_name, {})
        metric_value = _coerce_number(process_metrics.get(metric_name))
        if metric_value is None:
            continue
        points.append((timestamp, metric_value))

    return points


def _classify_growth(slope_kb_per_minute: float | None) -> str:
    if slope_kb_per_minute is None:
        return "insufficient-data"
    if slope_kb_per_minute >= 512:
        return "high"
    if slope_kb_per_minute >= 128:
        return "watch"
    if slope_kb_per_minute <= -128:
        return "recovering"
    return "stable"


def _classify_vmdata_leak(slope_kb_per_minute: float | None) -> str:
    if slope_kb_per_minute is None:
        return "insufficient-data"
    if slope_kb_per_minute >= 128:
        return "broken"
    if slope_kb_per_minute >= 30:
        return "watch"
    if slope_kb_per_minute >= 5:
        return "partial-fix"
    return "fixed"


def summarize_process_growth(
    history: list[dict[str, Any]],
    process_name: str,
    metric_name: str = "rss_kb",
    window_seconds: int = 900,
) -> dict[str, Any]:
    points = _extract_metric_points(history, process_name, metric_name, window_seconds)
    if len(points) < 2:
        return {
            "metric": metric_name,
            "current_kb": points[-1][1] if points else None,
            "slope_kb_per_minute": None,
            "risk": "insufficient-data",
            "samples": len(points),
        }

    first_timestamp, first_value = points[0]
    last_timestamp, last_value = points[-1]
    elapsed_minutes = max((last_timestamp - first_timestamp).total_seconds() / 60.0, 0.001)
    slope_kb_per_minute = (last_value - first_value) / elapsed_minutes

    return {
        "metric": metric_name,
        "current_kb": round(last_value, 2),
        "slope_kb_per_minute": round(slope_kb_per_minute, 2),
        "risk": _classify_growth(slope_kb_per_minute),
        "samples": len(points),
    }


def summarize_leak_watch(history: list[dict[str, Any]], process_name: str) -> dict[str, Any]:
    points = _extract_metric_points(history, process_name, "vmdata_kb", window_seconds=None)
    latest_process = history[-1].get("processes", {}).get(process_name, {}) if history else {}
    if len(points) < 2:
        return {
            "metric": "vmdata_kb",
            "baseline_kb": points[0][1] if points else None,
            "current_kb": points[-1][1] if points else None,
            "delta_kb": None,
            "slope_kb_per_minute": None,
            "verdict": "insufficient-data",
            "samples": len(points),
            "malloc_arena": latest_process.get("malloc_arena") or "",
            "arena_active": bool(latest_process.get("malloc_arena")),
            "fd_count": latest_process.get("fd_count"),
            "maps_count": latest_process.get("maps_count"),
            "thread_count": latest_process.get("thread_count"),
            "vmpeak_kb": latest_process.get("vmpeak_kb"),
            "target_met": None,
        }

    first_timestamp, first_value = points[0]
    last_timestamp, last_value = points[-1]
    elapsed_minutes = max((last_timestamp - first_timestamp).total_seconds() / 60.0, 0.001)
    slope_kb_per_minute = (last_value - first_value) / elapsed_minutes
    target_met = None
    if elapsed_minutes >= 120:
        target_met = last_value < 45000

    return {
        "metric": "vmdata_kb",
        "baseline_kb": round(first_value, 2),
        "current_kb": round(last_value, 2),
        "delta_kb": round(last_value - first_value, 2),
        "slope_kb_per_minute": round(slope_kb_per_minute, 2),
        "verdict": _classify_vmdata_leak(slope_kb_per_minute),
        "samples": len(points),
        "malloc_arena": latest_process.get("malloc_arena") or "",
        "arena_active": bool(latest_process.get("malloc_arena")),
        "fd_count": latest_process.get("fd_count"),
        "maps_count": latest_process.get("maps_count"),
        "thread_count": latest_process.get("thread_count"),
        "vmpeak_kb": latest_process.get("vmpeak_kb"),
        "target_met": target_met,
    }


def build_monitor_analysis(history: list[dict[str, Any]], process_names: list[str]) -> dict[str, Any]:
    process_summary: dict[str, Any] = {}
    leak_watch_summary: dict[str, Any] = {}
    for process_name in process_names:
        summary = summarize_process_growth(history, process_name, metric_name="pss_kb")
        if summary.get("current_kb") is None:
            summary = summarize_process_growth(history, process_name, metric_name="rss_kb")
        process_summary[process_name] = summary
        leak_watch_summary[process_name] = summarize_leak_watch(history, process_name)

    return {
        "processes": process_summary,
        "leak_watch": leak_watch_summary,
    }