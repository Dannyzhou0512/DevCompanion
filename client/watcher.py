# -*- coding: utf-8 -*-
"""子进程执行器：实时透传（脱敏显示）、非阻塞假死检测、末尾 50 行日志缓存。"""

import os
import subprocess
import threading
import time
from collections import deque

from client.sanitizer import sanitize_text

TAIL_MAX_LINES = 50


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        try:
            completed = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if completed.returncode == 0:
                return
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.terminate()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=3)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def run_command(cmd: list[str], hang_timeout: float | None = None) -> dict:
    if not cmd:
        return {
            "exit_code": 2,
            "duration_sec": 0.0,
            "tail_logs": "空命令",
            "timed_out": False,
            "failure_type": None,
        }

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    tail: deque[str] = deque(maxlen=TAIL_MAX_LINES)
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
        )
    except OSError as exc:
        msg = f"[client] 无法启动命令：{type(exc).__name__}: {exc}"
        print(msg, flush=True)
        return {
            "exit_code": 127,
            "duration_sec": 0.0,
            "tail_logs": msg,
            "timed_out": False,
            "failure_type": None,
        }

    assert proc.stdout is not None

    def _reader() -> None:
        try:
            for line in proc.stdout:
                clean_line = line.rstrip("\r\n")
                tail.append(clean_line)
                last_output_time[0] = time.monotonic()
                # 本地终端也仅显示脱敏后的内容
                print(sanitize_text(clean_line), flush=True)
        except Exception:  # noqa: BLE001
            pass

    reader_thread = threading.Thread(target=_reader, daemon=True, name="dc-stdout-reader")
    reader_thread.start()

    timed_out = False
    try:
        while True:
            if proc.poll() is not None:
                break
            if (
                hang_timeout is not None
                and hang_timeout > 0
                and (time.monotonic() - last_output_time[0]) >= hang_timeout
            ):
                timed_out = True
                _kill_process_tree(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                break
            time.sleep(0.1)
    except KeyboardInterrupt:
        _kill_process_tree(proc)
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        raise

    reader_thread.join(timeout=2.0)
    duration = round(time.monotonic() - start, 3)

    return {
        "exit_code": -1 if timed_out else proc.returncode,
        "duration_sec": duration,
        "tail_logs": "\n".join(tail),
        "timed_out": timed_out,
        "failure_type": "hang" if timed_out else None,
    }
