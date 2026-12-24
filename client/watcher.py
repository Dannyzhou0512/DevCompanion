# -*- coding: utf-8 -*-
"""子进程执行器：实时透传（脱敏显示）、非阻塞假死检测、末尾 50 行日志缓存。"""

import os
import signal
import subprocess
import threading
import time
from collections import deque

from .activity import ProcessActivity
from .metrics import MetricTracker
from .monitor import MonitorSettings, RunMonitor
from .sanitizer import sanitize_text

TAIL_MAX_LINES = 50
MAX_LOG_LINE_CHARS = 2048


def _kill_process_tree(proc: subprocess.Popen) -> bool:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                return False
            time.sleep(0.1)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return True
    if os.name == "nt":
        try:
            completed = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if completed.returncode == 0:
                return True
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.terminate()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=3)
        return False
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass
    return False


def run_command(cmd: list[str], hang_timeout: float | None = None, *, monitor=None,
                sampler_factory=ProcessActivity, log_observer=None, progress_ref=None) -> dict:
    if not cmd:
        return {
            "exit_code": 2,
            "duration_sec": 0.0,
            "tail_logs": "空命令",
            "timed_out": False,
            "failure_type": None,
        }

    if monitor is None and hang_timeout is not None and hang_timeout > 0:
        monitor = RunMonitor(MonitorSettings.from_env(hang_timeout, 60))

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    tail: deque[str] = deque(maxlen=TAIL_MAX_LINES)
    tracker = MetricTracker()
    metrics_lock = threading.Lock()
    start = time.monotonic()
    last_output_time = [start]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            start_new_session=os.name == "posix",
        )
    except OSError as exc:
        msg = f"[client] 无法启动命令：{type(exc).__name__}"
        print(msg, flush=True)
        return {
            "recovery_result": monitor.on_exit(time.monotonic(), 127) if monitor else None,
            "exit_code": 127,
            "duration_sec": 0.0,
            "tail_logs": msg,
            "timed_out": False,
            "failure_type": None,
        }

    spawned_at = time.monotonic()
    assert proc.stdout is not None

    if isinstance(progress_ref, dict):
        def _snapshot() -> dict:
            with metrics_lock:
                summary = tracker.summary()
            return {
                "elapsed_sec": round(time.monotonic() - start, 1),
                **summary,
            }

        progress_ref["snapshot"] = _snapshot

    def _reader() -> None:
        try:
            discarding = False
            while line := proc.stdout.readline(MAX_LOG_LINE_CHARS + 1):
                last_output_time[0] = time.monotonic()
                if discarding or len(line) > MAX_LOG_LINE_CHARS:
                    if not discarding:
                        tail.append("[oversized log line omitted]")
                    discarding = not line.endswith("\n")
                    continue
                clean_line = line.rstrip("\r\n")
                tail.append(clean_line)
                # 本地终端也仅显示脱敏后的内容
                if log_observer is not None:
                    log_observer(clean_line)
                    continue
                safe_line = sanitize_text(clean_line)
                with metrics_lock:
                    tracker.observe(safe_line)
                print(safe_line, flush=True)
        except Exception:  # noqa: BLE001
            pass

    reader_thread = threading.Thread(target=_reader, daemon=True, name="dc-stdout-reader")
    reader_thread.start()

    samples = deque(maxlen=1)
    stop_sampling = threading.Event()
    exit_times = deque(maxlen=1)
    if monitor:
        def record_exit():
            proc.wait()
            exit_times.append(time.monotonic())

        threading.Thread(target=record_exit, daemon=True, name="dc-process-exit").start()

        def sample_tree():
            sample = sampler_factory(proc.pid)
            while not stop_sampling.is_set() and proc.poll() is None:
                samples.append(sample())
                stop_sampling.wait(monitor.settings.sample_interval)

        threading.Thread(target=sample_tree, daemon=True, name="dc-activity").start()
        monitor.on_spawn(spawned_at)

    timed_out = False
    disposition = None
    cleanup_failed = False
    try:
        while True:
            if proc.poll() is not None:
                break
            now = time.monotonic()
            if monitor:
                try:
                    sample = samples.popleft()
                except IndexError:
                    sample = None
                disposition = monitor.tick(now, last_output_time[0], sample)
            if disposition:
                if proc.poll() is not None:
                    # Natural completion wins if a reply arrives after process exit.
                    monitor.action = None
                    disposition = None
                    break
                timed_out = disposition == "terminate"
                cleaned = _kill_process_tree(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                cleanup_failed = bool(disposition and (not cleaned or proc.poll() is None))
                break
            time.sleep(0.1)
    except KeyboardInterrupt:
        _kill_process_tree(proc)
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        if monitor:
            monitor.close("interrupted")
        raise
    finally:
        stop_sampling.set()
        if isinstance(progress_ref, dict):
            progress_ref.pop("snapshot", None)

    exited_at = exit_times[-1] if exit_times else time.monotonic()
    reader_thread.join(timeout=2.0)
    duration = round(time.monotonic() - start, 3)

    with metrics_lock:
        metrics = tracker.summary()
    if monitor and last_output_time[0] > monitor.last_output:
        monitor.health_progress = True
    return {
        **metrics,
        "monitor_action": monitor.action if monitor and disposition else None,
        "cleanup_failed": cleanup_failed,
        "recovery_result": monitor.on_exit(exited_at, proc.returncode) if monitor else None,
        "exit_code": -1 if timed_out or proc.returncode is None else proc.returncode,
        "duration_sec": duration,
        "tail_logs": "\n".join(tail.copy()),
        "timed_out": timed_out,
        "failure_type": "hang" if timed_out else None,
    }
