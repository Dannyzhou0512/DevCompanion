"""Bounded process-tree CPU and NVIDIA per-PID compute sampling."""
import ctypes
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


def _parse_ps_time(raw: str) -> float:
    """Parse POSIX/macOS ps TIME values: [D-]HH:MM:SS[.cc] or MM:SS[.cc]."""
    text = raw.strip()
    if not text:
        raise ValueError("empty ps time")
    days = 0
    if "-" in text:
        day_part, text = text.split("-", 1)
        days = int(day_part)
    parts = text.split(":")
    if len(parts) == 2:
        hours, minutes, seconds = 0, int(parts[0]), float(parts[1])
    elif len(parts) == 3:
        hours, minutes, seconds = int(parts[0]), int(parts[1]), float(parts[2])
    else:
        raise ValueError(f"unsupported ps time: {raw}")
    return days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds


def _parse_darwin_ps(output: str):
    rows = {}
    for line in output.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = int(parts[2])
            cpu_sec = _parse_ps_time(parts[3])
            lstart = parts[4].strip()
        except ValueError:
            continue
        if lstart:
            rows[pid] = (ppid, pgid, lstart, cpu_sec)
    return rows


def _darwin_processes():
    output = _tool(["ps", "-axo", "pid=,ppid=,pgid=,time=,lstart="])
    return _parse_darwin_ps(output)


def _windows_processes_ctypes():
    from ctypes import wintypes

    th32cs_snapprocess = 0x00000002
    process_query_limited_information = 0x1000
    invalid_handle_value = ctypes.c_void_p(-1).value

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    class _FileTime(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    def _ft_to_int(ft: _FileTime) -> int:
        return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    if not snapshot or snapshot == invalid_handle_value:
        raise OSError(f"CreateToolhelp32Snapshot failed: {ctypes.get_last_error()}")

    rows = {}
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        has_entry = bool(kernel32.Process32FirstW(snapshot, ctypes.byref(entry)))
        while has_entry:
            pid = int(entry.th32ProcessID)
            ppid = int(entry.th32ParentProcessID)
            if pid > 0:
                proc_handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
                if proc_handle:
                    try:
                        creation = _FileTime()
                        exit_ft = _FileTime()
                        kernel = _FileTime()
                        user = _FileTime()
                        if kernel32.GetProcessTimes(
                            proc_handle,
                            ctypes.byref(creation),
                            ctypes.byref(exit_ft),
                            ctypes.byref(kernel),
                            ctypes.byref(user),
                        ):
                            cpu_sec = (_ft_to_int(kernel) + _ft_to_int(user)) / 1e7
                            rows[pid] = (ppid, None, str(_ft_to_int(creation)), cpu_sec)
                    finally:
                        kernel32.CloseHandle(proc_handle)
            has_entry = bool(kernel32.Process32NextW(snapshot, ctypes.byref(entry)))
    finally:
        kernel32.CloseHandle(snapshot)
    return rows


def _windows_processes_cim():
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


def _windows_processes():
    try:
        return _windows_processes_ctypes()
    except (OSError, AttributeError, ValueError):
        return _windows_processes_cim()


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
            elif sys.platform == "darwin":
                rows = _darwin_processes()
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
