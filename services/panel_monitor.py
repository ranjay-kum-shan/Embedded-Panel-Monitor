from __future__ import annotations

import shlex
import uuid
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
import time
from typing import Any

import paramiko

from services.telemetry_store import InMemoryTelemetryStore


DEFAULT_PROCESS_TARGETS = [
    {"name": "Eagle_Main", "pattern": "Eagle_Main"},
    {"name": "Eagle_Isom", "pattern": "Eagle_Isom"},
    {"name": "CRM", "pattern": "CRM"},
    {"name": "RAL", "pattern": "RAL"},
]

DEFAULT_PROCESS_TARGETS_TEXT = "\n".join(
    f"{target['name']}|{target['pattern']}" for target in DEFAULT_PROCESS_TARGETS
)


def parse_process_targets(raw_text: str) -> list[dict[str, str]]:
    process_targets: list[dict[str, str]] = []
    seen_names: set[str] = set()
    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "|" in line:
            name, pattern = [part.strip() for part in line.split("|", 1)]
        else:
            name = line
            pattern = line
        if not name or not pattern or name in seen_names:
            continue
        process_targets.append({"name": name, "pattern": pattern})
        seen_names.add(name)

    if not process_targets:
        raise ValueError("Add at least one process target. Use one line per process in the form Name|match-pattern.")
    return process_targets


class PanelMonitorManager:
    def __init__(self, max_samples_per_session: int = 200000) -> None:
        self._store = InMemoryTelemetryStore(max_samples_per_session=max_samples_per_session)
        self._workers: dict[str, dict[str, Any]] = {}
        self._lock = Lock()

    def has_session(self, token: str) -> bool:
        return self._store.has_session(token)

    def start_session(
        self,
        host: str,
        username: str,
        password: str,
        process_targets: list[dict[str, str]],
        poll_interval_sec: int,
    ) -> str:
        token = uuid.uuid4().hex
        runtime_config = {
            "host": host,
            "username": username,
            "password": password,
            "poll_interval_sec": poll_interval_sec,
            "process_targets": process_targets,
        }
        config_summary = {
            "host": host,
            "username": username,
            "poll_interval_sec": poll_interval_sec,
            "process_targets": process_targets,
            "started_at": self._now_iso(),
        }
        self._store.create_session(token, config_summary)

        stop_event = Event()
        worker = Thread(
            target=self._run_session,
            args=(
                token,
                runtime_config,
                stop_event,
            ),
            daemon=True,
            name=f"panel-monitor-{host}",
        )
        with self._lock:
            self._workers[token] = {"thread": worker, "stop_event": stop_event, "config": runtime_config}
        worker.start()
        return token

    def stop_session(self, token: str) -> None:
        with self._lock:
            worker = self._workers.pop(token, None)
        if worker:
            worker["stop_event"].set()
        self._store.stop_session(token)

    def get_status(self, token: str) -> dict[str, Any] | None:
        return self._store.get_status(token)

    def get_history(self, token: str, limit: int | None = 120) -> dict[str, Any]:
        return {
            "status": self._store.get_status(token) or {},
            "history": self._store.get_history(token, limit=limit),
        }

    def get_session_snapshot(self, token: str) -> dict[str, Any]:
        return {
            "status": self._store.get_status(token) or {},
            "history": self._store.get_history(token, limit=None),
        }

    def get_connection_config(self, token: str) -> dict[str, Any] | None:
        with self._lock:
            worker = self._workers.get(token)
            if not worker:
                return None
            config = worker.get("config", {})
        return {
            "host": config.get("host", ""),
            "username": config.get("username", ""),
            "password": config.get("password", ""),
            "poll_interval_sec": config.get("poll_interval_sec"),
            "process_targets": config.get("process_targets", []),
        }

    def run_diagnostic_command(self, token: str, command: str, timeout_sec: int = 45) -> dict[str, Any]:
        config = self.get_connection_config(token)
        if not config:
            raise ValueError("No active panel monitor session is available for diagnostics.")
        if not (command or "").strip():
            raise ValueError("Enter a Linux command to run.")

        client = self._connect(config)
        started = time.monotonic()
        try:
            remote_command = f"sh -lc {shlex.quote(command)}"
            _, stdout, stderr = client.exec_command(remote_command, timeout=max(5, int(timeout_sec)))
            exit_status = stdout.channel.recv_exit_status()
            stdout_text = stdout.read().decode("utf-8", errors="replace")
            stderr_text = stderr.read().decode("utf-8", errors="replace")
            return {
                "command": command,
                "exit_status": exit_status,
                "stdout": stdout_text,
                "stderr": stderr_text,
                "duration_sec": round(time.monotonic() - started, 2),
                "ran_at": self._now_iso(),
            }
        finally:
            client.close()

    def collect_process_artifacts(self, token: str, processes: list[dict[str, Any]]) -> dict[str, Any]:
        config = self.get_connection_config(token)
        if not config:
            raise ValueError("No active panel monitor session is available for export.")

        process_index: dict[int, dict[str, Any]] = {}
        for process in processes:
            pid = self._safe_int(process.get("pid"))
            if pid is None or pid in process_index:
                continue
            process_index[pid] = {
                "pid": pid,
                "command": str(process.get("command") or ""),
                "args": str(process.get("args") or process.get("command") or ""),
                "name": str(process.get("name") or process.get("command") or f"pid_{pid}"),
            }

        if not process_index:
            return {
                "host": config.get("host", ""),
                "generated_at": self._now_iso(),
                "process_artifacts": [],
            }

        client = self._connect(config)
        try:
            command = self._build_process_artifacts_command(process_index)
            _, stdout, stderr = client.exec_command(command, timeout=180)
            output = stdout.read().decode("utf-8", errors="replace")
            error_output = stderr.read().decode("utf-8", errors="replace").strip()
            if error_output:
                raise RuntimeError(error_output)

            return {
                "host": config.get("host", ""),
                "generated_at": self._now_iso(),
                "process_artifacts": self._parse_process_artifacts_output(output, process_index),
            }
        finally:
            client.close()

    def _run_session(self, token: str, config: dict[str, Any], stop_event: Event) -> None:
        client: paramiko.SSHClient | None = None
        previous_cpu_sample: tuple[int, int] | None = None
        previous_process_cpu: dict[str, tuple[int, int]] = {}
        previous_success_monotonic: float | None = None
        poll_interval_sec = max(1, int(config["poll_interval_sec"]))
        next_run_monotonic = time.monotonic()

        while not stop_event.is_set():
            cycle_started = time.monotonic()
            try:
                if not self._client_is_active(client):
                    self._store.update_status(token, state="connecting", connected=False, last_error="")
                    client = self._connect(config)
                    self._store.update_status(token, state="sampling", connected=True, last_error="")

                sample, previous_cpu_sample = self._collect_sample(
                    client=client,
                    process_targets=config["process_targets"],
                    previous_cpu_sample=previous_cpu_sample,
                    previous_process_cpu=previous_process_cpu,
                )
                previous_process_cpu = {
                    process_name: (metrics["pid"], metrics["cpu_jiffies"])
                    for process_name, metrics in sample.get("processes", {}).items()
                    if metrics.get("pid") is not None and metrics.get("cpu_jiffies") is not None
                }
                self._store.append_sample(token, sample)

                completed_at = time.monotonic()
                sample_duration_sec = round(completed_at - cycle_started, 2)
                effective_interval_sec = None
                if previous_success_monotonic is not None:
                    effective_interval_sec = round(completed_at - previous_success_monotonic, 2)
                previous_success_monotonic = completed_at

                next_run_monotonic += poll_interval_sec
                if next_run_monotonic <= completed_at:
                    missed_intervals = int((completed_at - next_run_monotonic) // poll_interval_sec) + 1
                    next_run_monotonic += missed_intervals * poll_interval_sec

                wait_seconds = max(0.0, next_run_monotonic - completed_at)
                self._store.update_status(
                    token,
                    last_sample_duration_sec=sample_duration_sec,
                    effective_interval_sec=effective_interval_sec,
                    next_scheduled_at=(datetime.now(timezone.utc).astimezone() + timedelta(seconds=wait_seconds)).isoformat(timespec="seconds"),
                )
            except Exception as exc:
                self._store.set_error(token, str(exc))
                previous_cpu_sample = None
                previous_process_cpu = {}
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                next_run_monotonic = time.monotonic() + poll_interval_sec

            wait_seconds = max(0.0, next_run_monotonic - time.monotonic())
            if not stop_event.is_set():
                self._store.update_status(
                    token,
                    next_scheduled_at=(datetime.now(timezone.utc).astimezone() + timedelta(seconds=wait_seconds)).isoformat(timespec="seconds"),
                )
            stop_event.wait(wait_seconds)

        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _connect(self, config: dict[str, Any]) -> paramiko.SSHClient:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=config["host"],
            port=22,
            username=config["username"],
            password=config["password"],
            timeout=20,
            banner_timeout=20,
            auth_timeout=20,
            allow_agent=False,
            look_for_keys=False,
        )
        transport = client.get_transport()
        if transport is not None:
            transport.set_keepalive(15)
        return client

    def _collect_sample(
        self,
        client: paramiko.SSHClient,
        process_targets: list[dict[str, str]],
        previous_cpu_sample: tuple[int, int] | None,
        previous_process_cpu: dict[str, tuple[int, int]],
    ) -> tuple[dict[str, Any], tuple[int, int] | None]:
        command = self._build_snapshot_command(process_targets)
        _, stdout, stderr = client.exec_command(command, timeout=60)
        output = stdout.read().decode("utf-8", errors="replace")
        error_output = stderr.read().decode("utf-8", errors="replace").strip()
        if error_output:
            raise RuntimeError(error_output)

        parsed = self._parse_snapshot_output(output)
        meminfo = parsed.get("meminfo", {})
        loadavg = parsed.get("loadavg", "")
        uptime_raw = parsed.get("uptime", "")
        cpu_line = parsed.get("cpu", "")

        memory_total_kb = self._meminfo_value(meminfo, "MemTotal")
        memory_available_kb = self._meminfo_value(meminfo, "MemAvailable") or self._meminfo_value(meminfo, "MemFree")
        memory_used_kb = None
        memory_used_pct = None
        if memory_total_kb is not None and memory_available_kb is not None:
            memory_used_kb = max(memory_total_kb - memory_available_kb, 0)
            memory_used_pct = round((memory_used_kb / memory_total_kb) * 100, 2) if memory_total_kb else None

        current_cpu_sample = self._parse_cpu_sample(cpu_line)
        cpu_percent = self._compute_cpu_percent(previous_cpu_sample, current_cpu_sample)
        processes = self._parse_process_sections(parsed.get("processes", {}))
        self._populate_process_cpu(processes, previous_cpu_sample, current_cpu_sample, previous_process_cpu)

        sample = {
            "timestamp": self._now_iso(),
            "system": {
                "memory_total_kb": memory_total_kb,
                "memory_available_kb": memory_available_kb,
                "memory_used_kb": memory_used_kb,
                "memory_used_pct": memory_used_pct,
                "cpu_percent": cpu_percent,
                "uptime_seconds": self._parse_uptime_seconds(uptime_raw),
                **self._parse_loadavg(loadavg),
            },
            "processes": processes,
            "available_processes": self._parse_available_processes(parsed.get("top_processes", [])),
            "top_processes": self._parse_top_processes(parsed.get("top_processes", []), memory_total_kb),
        }
        return sample, current_cpu_sample

    def _build_snapshot_command(self, process_targets: list[dict[str, str]]) -> str:
        script_lines = [
            "find_pid_by_pattern() {",
            "  pattern=\"$1\"",
            "  self_pid=$$",
            "  parent_pid=$PPID",
            "  for proc_dir in /proc/[0-9]*; do",
            "    [ -r \"$proc_dir/status\" ] || continue",
            "    pid=${proc_dir#/proc/}",
            "    [ \"$pid\" = \"$self_pid\" ] && continue",
            "    [ \"$pid\" = \"$parent_pid\" ] && continue",
            "    name=$(awk '/^Name:/ {print $2; exit}' \"$proc_dir/status\" 2>/dev/null)",
            "    cmdline=$(cat \"$proc_dir/cmdline\" 2>/dev/null | tr '\\000' ' ')",
            "    comm=$(cat \"$proc_dir/comm\" 2>/dev/null)",
            "    [ -z \"$name$comm$cmdline\" ] && continue",
            "    haystack=\"$name $comm $cmdline\"",
            "    case \"$haystack\" in",
            "      *find_pid_by_pattern*|*__PROCESS__*|*emit_top_processes*)",
            "        continue",
            "        ;;",
            "    esac",
            "    case \"$haystack\" in",
            "      *\"$pattern\"*)",
            "        echo \"$pid\"",
            "        return 0",
            "        ;;",
            "    esac",
            "  done",
            "  return 1",
            "}",
            "emit_top_processes() {",
            "  self_pid=$$",
            "  parent_pid=$PPID",
            "  for proc_dir in /proc/[0-9]*; do",
            "    [ -r \"$proc_dir/status\" ] || continue",
            "    pid=${proc_dir#/proc/}",
            "    [ \"$pid\" = \"$self_pid\" ] && continue",
            "    [ \"$pid\" = \"$parent_pid\" ] && continue",
            "    name=$(awk '/^Name:/ {print $2; exit}' \"$proc_dir/status\" 2>/dev/null)",
            "    [ -z \"$name\" ] && continue",
            "    rss=$(awk '/^VmRSS:/ {print $2; exit}' \"$proc_dir/status\" 2>/dev/null)",
            "    vms=$(awk '/^VmSize:/ {print $2; exit}' \"$proc_dir/status\" 2>/dev/null)",
            "    cmdline=$(cat \"$proc_dir/cmdline\" 2>/dev/null | tr '\\000' ' ')",
            "    if [ -z \"$cmdline\" ]; then cmdline=$name; fi",
            "    case \"$cmdline\" in",
            "      *find_pid_by_pattern*|*__PROCESS__*|*emit_top_processes*)",
            "        continue",
            "        ;;",
            "    esac",
            "    printf '%s|%s|%s|%s|%s\\n' \"$pid\" \"$name\" \"${rss:-0}\" \"${vms:-0}\" \"$cmdline\"",
            "  done",
            "}",
            "echo __SYSTEM_MEMINFO__",
            "cat /proc/meminfo",
            "echo __LOADAVG__",
            "cat /proc/loadavg",
            "echo __UPTIME__",
            "cat /proc/uptime",
            "echo __CPU_STAT__",
            "head -n 1 /proc/stat",
            "echo __TOP_PROCESSES_BEGIN__",
            "emit_top_processes",
            "echo __TOP_PROCESSES_END__",
        ]

        for process_target in process_targets:
            name = process_target["name"]
            pattern = process_target["pattern"]
            script_lines.extend(
                [
                    f"printf '__PROCESS__|%s\\n' {shlex.quote(name)}",
                    f"pid=\"$(find_pid_by_pattern {shlex.quote(pattern)})\"",
                    'if [ -z "$pid" ]; then',
                    '  echo "PID="',
                    "else",
                    '  echo "PID=$pid"',
                    '  awk \'/^(Name|State|VmRSS|VmSize|VmPeak|VmData|Threads):/ {print}\' "/proc/$pid/status" 2>/dev/null',
                    '  if [ -r "/proc/$pid/smaps_rollup" ]; then awk \'/^Pss:/ {print}\' "/proc/$pid/smaps_rollup" 2>/dev/null; fi',
                    '  stat_line=$(cat "/proc/$pid/stat" 2>/dev/null)',
                    '  if [ -n "$stat_line" ]; then set -- $stat_line; echo "ProcJiffies=$(( $14 + $15 ))"; fi',
                    '  echo "FDCount=$(ls /proc/$pid/fd 2>/dev/null | wc -l)"',
                    '  echo "MapsCount=$(wc -l < /proc/$pid/maps 2>/dev/null)"',
                    '  arena=$(tr "\\000" "\\n" < "/proc/$pid/environ" 2>/dev/null | grep "^MALLOC_ARENA_MAX=" | head -n 1)',
                    '  printf "MallocArena=%s\\n" "$arena"',
                    '  cmdline=$(cat "/proc/$pid/cmdline" 2>/dev/null | tr "\\000" " ")',
                    '  if [ -z "$cmdline" ]; then cmdline=$(cat "/proc/$pid/comm" 2>/dev/null); fi',
                    '  printf "Cmdline=%s\\n" "$cmdline"',
                    "fi",
                    "echo __PROCESS_END__",
                ]
            )

        return f"sh -lc {shlex.quote(chr(10).join(script_lines))}"

    def _build_process_artifacts_command(self, process_index: dict[int, dict[str, Any]]) -> str:
        script_lines = []
        for pid in process_index:
            script_lines.extend(
                [
                    f"printf '__ARTIFACT__|%s\\n' {shlex.quote(str(pid))}",
                    f"if [ -d /proc/{pid} ]; then",
                    f"  echo __STATUS_BEGIN__",
                    f"  cat /proc/{pid}/status 2>/dev/null",
                    f"  echo __STATUS_END__",
                    f"  echo __MAPS_BEGIN__",
                    f"  cat /proc/{pid}/maps 2>/dev/null",
                    f"  echo __MAPS_END__",
                    f"  echo __SMAPS_ROLLUP_BEGIN__",
                    f"  cat /proc/{pid}/smaps_rollup 2>/dev/null",
                    f"  echo __SMAPS_ROLLUP_END__",
                    "else",
                    "  echo __ERROR__|Process no longer exists",
                    "fi",
                    "echo __ARTIFACT_END__",
                ]
            )
        return f"sh -lc {shlex.quote(chr(10).join(script_lines))}"

    def _parse_snapshot_output(self, output: str) -> dict[str, Any]:
        parsed: dict[str, Any] = {
            "meminfo": {},
            "loadavg": "",
            "uptime": "",
            "cpu": "",
            "top_processes": [],
            "processes": {},
        }
        section = ""
        current_process_name = ""

        for raw_line in output.splitlines():
            line = raw_line.rstrip()
            if line == "__SYSTEM_MEMINFO__":
                section = "meminfo"
                continue
            if line == "__LOADAVG__":
                section = "loadavg"
                continue
            if line == "__UPTIME__":
                section = "uptime"
                continue
            if line == "__CPU_STAT__":
                section = "cpu"
                continue
            if line == "__TOP_PROCESSES_BEGIN__":
                section = "top_processes"
                continue
            if line == "__TOP_PROCESSES_END__":
                section = ""
                continue
            if line.startswith("__PROCESS__|"):
                section = "process"
                current_process_name = line.split("|", 1)[1]
                parsed["processes"][current_process_name] = []
                continue
            if line == "__PROCESS_END__":
                section = ""
                current_process_name = ""
                continue

            if section == "meminfo" and ":" in line:
                key, value = line.split(":", 1)
                parsed["meminfo"][key.strip()] = value.strip()
            elif section == "loadavg":
                parsed["loadavg"] = line
            elif section == "uptime":
                parsed["uptime"] = line
            elif section == "cpu":
                parsed["cpu"] = line
            elif section == "top_processes":
                if line:
                    parsed["top_processes"].append(line)
            elif section == "process" and current_process_name:
                parsed["processes"][current_process_name].append(line)

        return parsed

    def _parse_process_artifacts_output(
        self,
        output: str,
        process_index: dict[int, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        artifacts: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        section = ""

        for raw_line in output.splitlines():
            line = raw_line.rstrip("\n")
            if line.startswith("__ARTIFACT__|"):
                pid = self._safe_int(line.split("|", 1)[1])
                base = process_index.get(pid or -1, {})
                current = {
                    "pid": pid,
                    "name": base.get("name", f"pid_{pid}"),
                    "command": base.get("command", ""),
                    "args": base.get("args", ""),
                    "status_text": "",
                    "maps_text": "",
                    "smaps_rollup_text": "",
                    "error": "",
                }
                section = ""
                continue
            if line == "__ARTIFACT_END__":
                if current is not None:
                    artifacts.append(current)
                current = None
                section = ""
                continue
            if current is None:
                continue
            if line == "__STATUS_BEGIN__":
                section = "status"
                continue
            if line == "__STATUS_END__":
                section = ""
                continue
            if line == "__MAPS_BEGIN__":
                section = "maps"
                continue
            if line == "__MAPS_END__":
                section = ""
                continue
            if line == "__SMAPS_ROLLUP_BEGIN__":
                section = "smaps_rollup"
                continue
            if line == "__SMAPS_ROLLUP_END__":
                section = ""
                continue
            if line.startswith("__ERROR__|"):
                current["error"] = line.split("|", 1)[1]
                continue

            if section == "status":
                current["status_text"] += f"{line}\n"
            elif section == "maps":
                current["maps_text"] += f"{line}\n"
            elif section == "smaps_rollup":
                current["smaps_rollup_text"] += f"{line}\n"

        return artifacts

    def _parse_process_sections(self, process_sections: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
        parsed_processes: dict[str, dict[str, Any]] = {}
        for process_name, lines in process_sections.items():
            metrics: dict[str, Any] = {
                "pid": None,
                "name": process_name,
                "rss_kb": None,
                "vms_kb": None,
                "vmpeak_kb": None,
                "vmdata_kb": None,
                "pss_kb": None,
                "thread_count": None,
                "fd_count": None,
                "maps_count": None,
                "malloc_arena": "",
                "cpu_percent": None,
                "mem_percent": None,
                "elapsed": "",
                "command": "",
                "cpu_jiffies": None,
                "state": "not-found",
            }
            for line in lines:
                if line.startswith("PID="):
                    metrics["pid"] = self._safe_int(line.split("=", 1)[1])
                    continue
                if line.startswith("VmRSS:"):
                    metrics["rss_kb"] = self._parse_status_kb(line)
                    continue
                if line.startswith("VmSize:"):
                    metrics["vms_kb"] = self._parse_status_kb(line)
                    continue
                if line.startswith("VmPeak:"):
                    metrics["vmpeak_kb"] = self._parse_status_kb(line)
                    continue
                if line.startswith("VmData:"):
                    metrics["vmdata_kb"] = self._parse_status_kb(line)
                    continue
                if line.startswith("Pss:"):
                    metrics["pss_kb"] = self._parse_status_kb(line)
                    continue
                if line.startswith("Threads:"):
                    metrics["thread_count"] = self._safe_int(line.split(":", 1)[1].strip())
                    continue
                if line.startswith("FDCount="):
                    metrics["fd_count"] = self._safe_int(line.split("=", 1)[1])
                    continue
                if line.startswith("MapsCount="):
                    metrics["maps_count"] = self._safe_int(line.split("=", 1)[1])
                    continue
                if line.startswith("MallocArena="):
                    metrics["malloc_arena"] = line.split("=", 1)[1].strip()
                    continue
                if line.startswith("ProcJiffies="):
                    metrics["cpu_jiffies"] = self._safe_int(line.split("=", 1)[1])
                    continue
                if line.startswith("State:"):
                    metrics["state"] = line.split(":", 1)[1].strip()
                    continue
                if line.startswith("Cmdline="):
                    metrics["command"] = line.split("=", 1)[1].strip()
                    continue

            if metrics["pid"] is not None:
                metrics["state"] = metrics["state"] or "running"
            parsed_processes[process_name] = metrics
        return parsed_processes

    def _parse_top_processes(self, lines: list[str], memory_total_kb: int | None) -> list[dict[str, Any]]:
        top_processes: list[dict[str, Any]] = []
        for line in lines:
            parts = line.split("|", 4)
            if len(parts) < 5:
                continue
            rss_kb = self._safe_int(parts[2])
            top_processes.append(
                {
                    "pid": self._safe_int(parts[0]),
                    "command": parts[1],
                    "rss_kb": rss_kb,
                    "vsz_kb": self._safe_int(parts[3]),
                    "cpu_percent": None,
                    "mem_percent": round((rss_kb / memory_total_kb) * 100, 2) if rss_kb is not None and memory_total_kb else None,
                    "args": parts[4],
                }
            )
        return sorted(top_processes, key=lambda item: item.get("rss_kb") or 0, reverse=True)[:12]

    def _parse_available_processes(self, lines: list[str]) -> list[dict[str, Any]]:
        available_processes: list[dict[str, Any]] = []
        for line in lines:
            parts = line.split("|", 4)
            if len(parts) < 5:
                continue
            process_name = parts[1].strip()
            args = parts[4].strip()
            if process_name.startswith("[") and process_name.endswith("]"):
                continue
            available_processes.append(
                {
                    "pid": self._safe_int(parts[0]),
                    "command": process_name,
                    "rss_kb": self._safe_int(parts[2]),
                    "vsz_kb": self._safe_int(parts[3]),
                    "args": args,
                }
            )
        return sorted(
            available_processes,
            key=lambda item: ((item.get("rss_kb") or 0) * -1, item.get("command") or ""),
        )

    def update_process_targets(self, token: str, process_targets: list[dict[str, str]]) -> None:
        with self._lock:
            worker = self._workers.get(token)
            if not worker:
                return
            worker["config"]["process_targets"] = process_targets
        self._store.update_status(token, process_targets=process_targets)

    def _parse_loadavg(self, line: str) -> dict[str, float | None]:
        parts = line.split()
        return {
            "load_1": self._safe_float(parts[0]) if len(parts) > 0 else None,
            "load_5": self._safe_float(parts[1]) if len(parts) > 1 else None,
            "load_15": self._safe_float(parts[2]) if len(parts) > 2 else None,
        }

    def _parse_uptime_seconds(self, line: str) -> float | None:
        parts = line.split()
        return self._safe_float(parts[0]) if parts else None

    def _parse_cpu_sample(self, line: str) -> tuple[int, int] | None:
        parts = line.split()
        if len(parts) < 5 or parts[0] != "cpu":
            return None
        values = [int(part) for part in parts[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(values)
        return total, idle

    def _compute_cpu_percent(
        self,
        previous_cpu_sample: tuple[int, int] | None,
        current_cpu_sample: tuple[int, int] | None,
    ) -> float | None:
        if not previous_cpu_sample or not current_cpu_sample:
            return None
        total_delta = current_cpu_sample[0] - previous_cpu_sample[0]
        idle_delta = current_cpu_sample[1] - previous_cpu_sample[1]
        if total_delta <= 0:
            return None
        busy_delta = max(total_delta - idle_delta, 0)
        return round((busy_delta / total_delta) * 100, 2)

    def _populate_process_cpu(
        self,
        processes: dict[str, dict[str, Any]],
        previous_cpu_sample: tuple[int, int] | None,
        current_cpu_sample: tuple[int, int] | None,
        previous_process_cpu: dict[str, tuple[int, int]],
    ) -> None:
        if not previous_cpu_sample or not current_cpu_sample:
            return
        total_delta = current_cpu_sample[0] - previous_cpu_sample[0]
        if total_delta <= 0:
            return

        for process_name, metrics in processes.items():
            current_pid = metrics.get("pid")
            current_jiffies = metrics.get("cpu_jiffies")
            previous_state = previous_process_cpu.get(process_name)
            if (
                current_pid is None
                or current_jiffies is None
                or not previous_state
                or previous_state[0] != current_pid
            ):
                continue
            process_delta = current_jiffies - previous_state[1]
            if process_delta < 0:
                continue
            metrics["cpu_percent"] = round((process_delta / total_delta) * 100, 2)

    def _parse_status_kb(self, line: str) -> int | None:
        parts = line.split()
        if len(parts) < 2:
            return None
        return self._safe_int(parts[1])

    def _meminfo_value(self, meminfo: dict[str, str], key: str) -> int | None:
        value = meminfo.get(key)
        if not value:
            return None
        parts = value.split()
        if not parts:
            return None
        return self._safe_int(parts[0])

    def _client_is_active(self, client: paramiko.SSHClient | None) -> bool:
        if client is None:
            return False
        transport = client.get_transport()
        return bool(transport and transport.is_active())

    def _safe_int(self, value: Any) -> int | None:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    def _safe_float(self, value: Any) -> float | None:
        try:
            return float(str(value).strip())
        except (TypeError, ValueError):
            return None

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")