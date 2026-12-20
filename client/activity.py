"""Bounded process-tree CPU and NVIDIA per-PID compute sampling."""
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Activity:
    cpu: float | None = None
    gpu: float | None = None
    gpu_attribution: str = "sampling_unavailable"

    def state(self, threshold: float, cpu_only: bool = False) -> str:
        if any(value is not None and value >= threshold for value in (self.cpu, self.gpu)):
            return "active"
        if self.cpu is not None and (self.gpu is not None or cpu_only):
            return "idle"
        return "sampling_unavailable"


def _tool(args):
    return subprocess.run(
        args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=4, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _linux_processes():
    unit = os.sysconf("SC_CLK_TCK")
    rows = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            rows[int(entry.name)] = (
                int(fields[1]), int(fields[2]), fields[19],
                (int(fields[11]) + int(fields[12])) / unit,
            )
        except (OSError, IndexError, ValueError):
            continue
    return rows


def _windows_processes():
    output = _tool([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,"
        "CreationDate,KernelModeTime,UserModeTime | ConvertTo-Json -Compress",
    ])
    rows = json.loads(output)
    return {
        row["ProcessId"]: (
            row["ParentProcessId"], None, str(row["CreationDate"]),
            (int(row["KernelModeTime"]) + int(row["UserModeTime"])) / 1e7,
        )
        for row in (rows if isinstance(rows, list) else [rows])
        if row["CreationDate"] is not None
        and row["KernelModeTime"] is not None and row["UserModeTime"] is not None
    }


def _gpu_activity(pids):
    if not pids:
        return None, "sampling_unavailable"
    try:
        output = _tool(["nvidia-smi", "pmon", "-s", "u", "-c", "1"])
        own_values = []
        unknown = False
        parsed_devices = False
        for line in output.splitlines():
            row = line.split()
            if len(row) < 4 or not row[0].isdigit():
                continue
            parsed_devices = True
            if row[1].isdigit() and int(row[1]) in pids:
                if row[3].isdigit():
                    own_values.append(int(row[3]))
                else:
                    unknown = True
            elif row[1] != "-":
                # Other PIDs may be in a different namespace. Never use their load.
                unknown = True
        if own_values and (not unknown or max(own_values) > 0):
            return float(max(own_values)), "per_pid"
        if unknown or not parsed_devices:
            return None, "shared_unknown" if unknown else "sampling_unavailable"
        # An empty pmon sample can also mean unsupported per-process metrics.
        # Cross-check for compute contexts before treating it as idle.
        contexts = _tool(["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"])
        if contexts.strip():
            return None, "shared_unknown"
        return 0.0, "per_pid"
    except (OSError, subprocess.SubprocessError):
        return None, "sampling_unavailable"


class ProcessActivity:
    def __init__(self, pid):
        self.pid = pid
        self.previous = {}
        self.previous_time = None
        self.identity = None

    def __call__(self):
        try:
            if sys.platform.startswith("linux"):
                rows = _linux_processes()
            elif os.name == "nt":
                rows = _windows_processes()
            else:
                return Activity()
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
            return Activity()
        if self.pid not in rows:
            return Activity()
        identity = rows[self.pid][2]
        if self.identity is not None and identity != self.identity:
            return Activity()
        self.identity = identity
        pids = {self.pid}
        children = {}
        for pid, (parent, group, _, _) in rows.items():
            children.setdefault(parent, []).append(pid)
            if group == self.pid:
                pids.add(pid)
        pending = list(pids)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in pids:
                    pids.add(child)
                    pending.append(child)
        now = time.monotonic()
        current = {(pid, rows[pid][2]): rows[pid][3] for pid in pids}
        cpu = None
        if self.previous_time is not None and now > self.previous_time:
            # New children alone are not evidence of an idle window.
            common = current.keys() & self.previous.keys()
            delta = sum(max(0, current[key] - self.previous[key]) for key in common)
            if delta > 0 or current.keys() == self.previous.keys():
                cpu = 100 * delta / (now - self.previous_time)
        self.previous, self.previous_time = current, now
        gpu, attribution = _gpu_activity(pids)
        return Activity(cpu, gpu, attribution)
