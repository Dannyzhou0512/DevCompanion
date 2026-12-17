# -*- coding: utf-8 -*-
"""轻量 CLI 客户端入口：python -m client.cli run -- <子命令及参数>"""

import os
import subprocess
import sys
import threading
import time

import httpx

from client import watcher
from client.config import ClientConfig, load_config

HEARTBEAT_INTERVAL_SEC = 20
POLL_INTERVAL_SEC = 2
POLL_TIMEOUT_SEC = 600


def _headers(cfg: ClientConfig) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.api_token}"}


def _print_error(prefix: str, resp: httpx.Response) -> None:
    detail = ""
    try:
        detail = resp.json().get("detail", "")
    except Exception:  # noqa: BLE001
        detail = resp.text[:200]
    print(f"[client] {prefix}（HTTP {resp.status_code}）：{detail}", flush=True)


def _derive_task_name(cmd: list[str]) -> str:
    first = os.path.basename(cmd[0])
    if first.lower().startswith("python") and len(cmd) > 1:
        second = cmd[1]
        if second and not second.startswith("-"):
            return os.path.basename(second)[:255]
    return first[:255]


def _get_git_commit() -> str:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except Exception:  # noqa: BLE001
        return "unknown"
    commit = (completed.stdout or "").strip()
    if completed.returncode == 0 and commit:
        return commit[:64]
    return "unknown"


def _start_heartbeat(cfg: ClientConfig, agent_id: str) -> threading.Thread:
    headers = _headers(cfg)
    url = f"{cfg.server_url}/api/v1/agents/{agent_id}/heartbeat"

    def loop() -> None:
        while True:
            time.sleep(HEARTBEAT_INTERVAL_SEC)
            try:
                httpx.post(url, headers=headers, timeout=10.0)
            except Exception:  # noqa: BLE001
                pass

    thread = threading.Thread(target=loop, daemon=True, name="dc-heartbeat")
    thread.start()
    return thread


def _report_action_result(
    http: httpx.Client,
    cfg: ClientConfig,
    task_id: str,
    action: str,
    status: str,
    detail: str,
) -> None:
    try:
        resp = http.post(
            f"{cfg.server_url}/api/v1/tasks/{task_id}/action_result",
            headers=_headers(cfg),
            json={"action": action, "status": status, "detail": detail},
        )
        if resp.status_code >= 400:
            _print_error("上报处置结果失败", resp)
            return
        print(f"[client] 处置结果已上报：{resp.json().get('status')}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[client] 上报处置结果异常：{type(exc).__name__}", flush=True)


def _poll_for_commands(http: httpx.Client, cfg: ClientConfig, agent_id: str, task_id: str) -> int:
    print(
        "[client] 任务失败，等待手机端飞书卡片指令（最多 10 分钟，Ctrl+C 可退出）...",
        flush=True,
    )
    deadline = time.monotonic() + POLL_TIMEOUT_SEC
    headers = _headers(cfg)

    while time.monotonic() < deadline:
        try:
            resp = http.get(
                f"{cfg.server_url}/api/v1/agents/{agent_id}/commands",
                headers=headers,
            )
            if resp.status_code >= 400:
                _print_error("拉取指令失败", resp)
                time.sleep(POLL_INTERVAL_SEC)
                continue
            command = resp.json().get("command")
        except Exception as exc:  # noqa: BLE001
            print(f"[client] 拉取指令异常：{type(exc).__name__}", flush=True)
            time.sleep(POLL_INTERVAL_SEC)
            continue

        if not command:
            time.sleep(POLL_INTERVAL_SEC)
            continue

        action = command.get("action")
        cmd_task_id = command.get("task_id") or task_id
        if action == "restart_lower_bs":
            print(
                "收到手机指令，准备执行模拟降参重启动作（本轮仅做回执验证）",
                flush=True,
            )
            _report_action_result(
                http,
                cfg,
                cmd_task_id,
                "restart_lower_bs",
                "action_received",
                "模拟降参重启回执（本轮未实际重启）",
            )
            return 0
        if action == "ignore":
            print("任务已按手机指令忽略", flush=True)
            _report_action_result(
                http,
                cfg,
                cmd_task_id,
                "ignore",
                "ignored",
                "用户选择忽略任务",
            )
            return 0
        print(f"[client] 收到未知指令：{action}", flush=True)

    print("[client] 等待手机指令超时，退出。", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")

    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print("用法：python -m client.cli run -- <子命令及参数>", flush=True)
        return 0
    if args[0] != "run":
        print("用法：python -m client.cli run -- <子命令及参数>", flush=True)
        return 2

    cmd = args[1:]
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("用法：python -m client.cli run -- <子命令及参数>", flush=True)
        return 2

    cfg = load_config()
    headers = _headers(cfg)

    with httpx.Client(timeout=15.0) as http:
        try:
            resp = http.post(
                f"{cfg.server_url}/api/v1/agents/register",
                headers=headers,
                json={"agent_name": cfg.agent_name, "hostname": cfg.hostname},
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[client] 无法连接服务端（{cfg.server_url}）：{type(exc).__name__}", flush=True)
            return 1
        if resp.status_code >= 400:
            _print_error("注册 Agent 失败", resp)
            return 1
        agent_id = resp.json().get("agent_id")
        if not agent_id:
            print("[client] 注册返回缺少 agent_id", flush=True)
            return 1
        print(f"[client] Agent 已注册：{agent_id}", flush=True)

        _start_heartbeat(cfg, agent_id)
        git_commit = _get_git_commit()

        try:
            resp = http.post(
                f"{cfg.server_url}/api/v1/tasks/start",
                headers=headers,
                json={
                    "agent_id": agent_id,
                    "task_name": _derive_task_name(cmd),
                    "command": cmd[0],
                    "args": " ".join(cmd[1:]),
                    "git_commit": git_commit,
                },
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[client] 上报任务开始失败：{type(exc).__name__}", flush=True)
            return 1
        if resp.status_code >= 400:
            _print_error("上报任务开始失败", resp)
            return 1
        task_id = resp.json().get("task_id")
        if not task_id:
            print("[client] 任务开始响应缺少 task_id", flush=True)
            return 1
        print(f"[client] 任务已登记：{task_id}（Git: {git_commit}）", flush=True)

        try:
            result = watcher.run_command(cmd)
        except KeyboardInterrupt:
            print("[client] 已被用户中断。", flush=True)
            return 130

        try:
            resp = http.post(
                f"{cfg.server_url}/api/v1/tasks/{task_id}/finish",
                headers=headers,
                json={
                    "exit_code": result["exit_code"],
                    "tail_logs": result["tail_logs"],
                    "duration_sec": result["duration_sec"],
                    "git_commit": git_commit,
                },
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[client] 上报任务结束失败：{type(exc).__name__}", flush=True)
            return 1
        if resp.status_code >= 400:
            _print_error("上报任务结束失败", resp)
            return 1

        try:
            finish_data = resp.json()
        except Exception:  # noqa: BLE001
            finish_data = {}
        print(
            f"[client] 任务结束已上报：status={finish_data.get('status')} "
            f"notify={finish_data.get('notify_status', 'n/a')} "
            f"awaiting_command={finish_data.get('awaiting_command')}",
            flush=True,
        )

        if finish_data.get("awaiting_command"):
            try:
                return _poll_for_commands(http, cfg, agent_id, task_id)
            except KeyboardInterrupt:
                print("[client] 已中断指令轮询。", flush=True)
                return 0

        exit_code = result["exit_code"]
        if exit_code == 0:
            return 0
        return exit_code if 1 <= exit_code <= 255 else 1


if __name__ == "__main__":
    sys.exit(main())
