from __future__ import annotations

from collections import deque
from copy import deepcopy
from threading import Lock
from typing import Any


class InMemoryTelemetryStore:
    def __init__(self, max_samples_per_session: int = 200000) -> None:
        self._max_samples_per_session = max(60, max_samples_per_session)
        self._sessions: dict[str, dict[str, Any]] = {}
        self._lock = Lock()

    def create_session(self, token: str, config_summary: dict[str, Any]) -> None:
        status = {
            "state": "starting",
            "connected": False,
            "host": config_summary.get("host", ""),
            "username": config_summary.get("username", ""),
            "poll_interval_sec": config_summary.get("poll_interval_sec", 5),
            "process_targets": deepcopy(config_summary.get("process_targets", [])),
            "started_at": config_summary.get("started_at", ""),
            "last_sample_at": "",
            "next_scheduled_at": "",
            "last_error": "",
            "sample_count": 0,
            "last_sample_duration_sec": None,
            "effective_interval_sec": None,
            "consecutive_error_count": 0,
        }
        with self._lock:
            self._sessions[token] = {
                "status": status,
                "history": deque(maxlen=self._max_samples_per_session),
            }

    def has_session(self, token: str) -> bool:
        with self._lock:
            return token in self._sessions

    def update_status(self, token: str, **fields: Any) -> None:
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return
            session["status"].update(fields)

    def append_sample(self, token: str, sample: dict[str, Any]) -> None:
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return
            session["history"].append(deepcopy(sample))
            session["status"].update(
                {
                    "state": "running",
                    "connected": True,
                    "last_sample_at": sample.get("timestamp", ""),
                    "last_error": "",
                    "sample_count": len(session["history"]),
                    "consecutive_error_count": 0,
                }
            )

    def set_error(self, token: str, message: str) -> None:
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return
            current_status = session["status"]
            error_count = int(current_status.get("consecutive_error_count", 0)) + 1
            has_history = bool(session["history"])
            session["status"].update(
                {
                    "state": "reconnecting" if has_history and error_count < 3 else "error",
                    "connected": False,
                    "last_error": message,
                    "consecutive_error_count": error_count,
                }
            )

    def stop_session(self, token: str, message: str = "Stopped") -> None:
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return
            session["status"].update(
                {
                    "state": "stopped",
                    "connected": False,
                    "last_error": message,
                    "consecutive_error_count": 0,
                }
            )

    def get_status(self, token: str) -> dict[str, Any] | None:
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return None
            return deepcopy(session["status"])

    def get_history(self, token: str, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return []
            history = list(session["history"])
            if limit is not None:
                history = history[-limit:]
            return deepcopy(history)