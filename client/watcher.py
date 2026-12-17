# -*- coding: utf-8 -*-
"""子进程执行器：实时透传输出、缓存末尾 50 行日志并返回退出码与耗时。"""

import os
import subprocess
import sys
import time
from collections import deque

TAIL_MAX_LINES = 50


def run_command(cmd: list[str]) -> dict:
    if not cmd:
        return {"exit_code": 2, "duration_sec": 0.0, "tail_logs": "空命令"}

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    tail: deque[str] = deque(maxlen=TAIL_MAX_LINES)
    start = time.monotonic()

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
        return {"exit_code": 127, "duration_sec": 0.0, "tail_logs": msg}

    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            clean_line = line.rstrip("\r\n")
            tail.append(clean_line)
            print(clean_line, flush=True)
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise

    duration = round(time.monotonic() - start, 3)
    return {
        "exit_code": proc.returncode,
        "duration_sec": duration,
        "tail_logs": "\n".join(tail),
    }
