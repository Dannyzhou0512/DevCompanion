# -*- coding: utf-8 -*-
"""轻量 CLI 客户端入口：python -m client.cli run [--hang-timeout 秒] -- <子命令及参数>"""

from dataclasses import replace
from pathlib import Path

import os
import math
import shlex
import subprocess
import sys
import threading
import time

import httpx

from . import data_sentinel, watcher
from .monitor import MonitorSettings, RunMonitor, positive
from .metrics import extract_hyperparameters
from .config import ClientConfig, load_config
from .sanitizer import (
    sanitize_args_with_count,
    sanitize_text,
    sanitize_text_with_count,
)

HEARTBEAT_INTERVAL_SEC = 20
POLL_INTERVAL_SEC = 2
POLL_TIMEOUT_SEC = 600
DEFAULT_HANG_TIMEOUT = 120.0
CIRCUIT_BROKEN_EXIT_CODE = 3


def _headers(cfg: ClientConfig) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.api_token}"}


def _print_error(prefix: str, resp: httpx.Response) -> None:
    detail = ""
    try:
        detail = resp.json().get("detail", "")
    except Exception:  # noqa: BLE001
        detail = resp.text
    print(f"[client] {prefix}（HTTP {resp.status_code}）：{sanitize_text(str(detail))[:200]}", flush=True)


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


def rewrite_batch_size(
    cmd_list: list[str],
    target_batch_size: int | None = None,
) -> tuple[list[str], int | None, int | None]:
    """重写命令中的 --batch-size，返回 (新命令, 旧值, 新值)。"""
    new_cmd = list(cmd_list)
    old_value: int | None = None
    index = -1
    style = ""

    for i, arg in enumerate(new_cmd):
        if arg == "--batch-size":
            if i + 1 >= len(new_cmd):
                return new_cmd, None, None
            try:
                old_value = int(new_cmd[i + 1])
            except (TypeError, ValueError):
                return new_cmd, None, None
            index = i
            style = "space"
            break
        if arg.startswith("--batch-size="):
            try:
                old_value = int(arg.split("=", 1)[1])
            except (TypeError, ValueError):
                return new_cmd, None, None
            index = i
            style = "eq"
            break

    if old_value is None or index < 0:
        return new_cmd, None, None
    if old_value <= 1:
        return new_cmd, old_value, old_value

    if target_batch_size is None:
        new_value = max(1, old_value // 2)
    else:
        try:
            new_value = max(1, int(target_batch_size))
        except (TypeError, ValueError):
            new_value = max(1, old_value // 2)
    if new_value >= old_value:
        new_value = max(1, old_value // 2)

    if style == "space":
        new_cmd[index + 1] = str(new_value)
    else:
        new_cmd[index] = f"--batch-size={new_value}"
    return new_cmd, old_value, new_value


def _parse_timeout_value(raw: str, option: str = 'hang-timeout') -> float:
    try:
        value = float(raw)
    except ValueError:
        value = 0
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{option} 必须是大于 0 的有限数字")
    return value


def _parse_run_args(args: list[str]):
    hang_timeout = None

    health_window = None
    task_type = "train"
    data_path = None
    cmd: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        if item == "--":
            cmd = args[index + 1:]
            break
        option, separator, raw = item.partition("=")
        if option in ("--task-type", "--data-path"):
            if not separator:
                index += 1
                if index >= len(args):
                    raise ValueError(f"{option} 缺少参数")
                raw = args[index]
            if option == "--task-type":
                if raw not in data_sentinel.TASK_TYPES:
                    raise ValueError("--task-type 仅支持 train、download 或 preprocess")
                task_type = raw
            else:
                if not raw or raw.startswith("--"):
                    raise ValueError("--data-path 必须指定本地路径")
                data_path = Path(raw)
            index += 1
            continue
        if item == "--health-window" or item.startswith("--health-window="):
            option, separator, raw = item.partition("=")
            if not separator:
                index += 1
                if index >= len(args):
                    raise ValueError(f"{option} 缺少参数")
                raw = args[index]
            health_window = _parse_timeout_value(raw, option)
            if health_window > 3600:
                raise ValueError("--health-window 必须小于或等于 3600 秒")
            index += 1
            continue
        if item == "--hang-timeout":
            if index + 1 >= len(args):
                raise ValueError("--hang-timeout 缺少参数")
            hang_timeout = _parse_timeout_value(args[index + 1])
            index += 2
            continue
        if item.startswith("--hang-timeout="):
            hang_timeout = _parse_timeout_value(item.split("=", 1)[1])
            index += 1
            continue
        cmd = args[index:]
        break
    return hang_timeout, health_window, task_type, data_path, cmd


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
    requested_at: str | None,
    command_id: str,
    *, timeout=None,
) -> bool:
    safe_detail, count = sanitize_text_with_count(detail)
    if count > 0:
        print(f"[client] 本地脱敏：处置说明中已替换 {count} 处敏感信息", flush=True)
    payload = {
        "action": action,
        "status": status,
        "detail": safe_detail,
        "requested_at": requested_at or "",
        "command_id": command_id,
    }
    try:
        resp = http.post(
            f"{cfg.server_url}/api/v1/tasks/{task_id}/action_result",
            headers=_headers(cfg),
            json=payload,
            **({"timeout": timeout} if timeout else {}),
        )
        if resp.status_code >= 400:
            _print_error("上报处置结果失败", resp)
            return False
        print(f"[client] 处置结果已上报：{resp.json().get('status')}", flush=True)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[client] 上报处置结果异常：{type(exc).__name__}", flush=True)
        return False


def _wait_for_command(
    http: httpx.Client,
    cfg: ClientConfig,
    agent_id: str,
    task_id: str,
    *, data_task=False,
) -> dict | None:
    actions = ('resume_download', 'rerun_task', 'ignore') if data_task else ('restart_lower_bs', 'ignore', 'abort')
    deadline = time.monotonic() + POLL_TIMEOUT_SEC
    headers = _headers(cfg)

    while time.monotonic() < deadline:
        try:
            resp = http.get(
                f"{cfg.server_url}/api/v1/agents/{agent_id}/commands",
                headers=headers,
                params={"task_id": task_id},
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

        if command:
            if not isinstance(command, dict) or command.get("task_id") != task_id:
                print("[client] 已丢弃不匹配当前任务的指令", flush=True)
                continue
            expires = command.get("expires_at")
            if (type(expires) not in (int, float) or not time.time() < expires < math.inf):
                print("[client] 已丢弃过期或无效的指令", flush=True)
                continue
            command_id = command.get("command_id")
            if not isinstance(command_id, str) or not command_id:
                print("[client] 已丢弃缺少有效标识的指令", flush=True)
                continue
            if command.get("action") not in actions:
                print("[client] 已丢弃未知指令", flush=True)
                time.sleep(POLL_INTERVAL_SEC)
                continue
            return command
        time.sleep(POLL_INTERVAL_SEC)
    return None


def _run_monitor(http, cfg, agent_id, task_id, settings, *, restarted, negotiated):
    def emit(event, **fields):
        try:
            response = http.post(
                f"{cfg.server_url}/api/v1/tasks/{task_id}/monitor",
                headers=_headers(cfg), json={"event": event, **fields}, timeout=4,
            )
            if response.is_success:
                status = response.json().get("notify_status")
                if status in ("user_not_bound", "send_failed"):
                    print(f"[client] 飞书监控通知未送达：{status}", flush=True)
                return True
        except (httpx.HTTPError, ValueError):
            pass
        print(f"[client] 监控事件暂未送达：{event}", flush=True)
        return False

    pending_receipt = None

    def fetch_command(incident_id):
        try:
            response = http.get(
                f"{cfg.server_url}/api/v1/agents/{agent_id}/commands", headers=_headers(cfg),
                params={"task_id": task_id, "incident_id": incident_id}, timeout=2,
            )
            if not response.is_success:
                return None
            command = response.json().get("command")
        except (httpx.HTTPError, ValueError):
            return None
        if not command:
            return None
        if (
            not isinstance(command, dict) or command.get("task_id") != task_id
            or command.get("incident_id") != incident_id
            or command.get("action") not in ("continue_wait", "force_restart", "abort")
            or not isinstance(command.get("command_id"), str) or not command["command_id"]
            or type(command.get("expires_at")) not in (int, float)
            or not time.time() < command["expires_at"] < math.inf
        ):
            print("[client] 已丢弃无效、过期或不匹配当前任务的监控指令", flush=True)
            return None
        return command

    def poll(incident_id):
        nonlocal pending_receipt
        command = pending_receipt
        if (not command or command["incident_id"] != incident_id
                or time.time() >= command["expires_at"]):
            command = fetch_command(incident_id)
        pending_receipt = command
        if not command:
            return None
        statuses = {"continue_wait": "waiting", "force_restart": "action_received", "abort": "circuit_broken"}
        action = command["action"]
        acknowledged = _report_action_result(
            http, cfg, task_id, action, statuses[action], "",
            command.get("requested_at"), command["command_id"], timeout=2,
        )
        if acknowledged:
            pending_receipt = None
            if time.time() < command["expires_at"]:
                return command
        return None

    return RunMonitor(
        settings, restarted=restarted,
        emit=emit if negotiated else None, poll=poll if negotiated else None,
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")

    args = list(sys.argv[1:] if argv is None else argv)
    usage = ("用法：devcompanion run [--task-type {train,download,preprocess}] [--data-path 路径] "
             "[--hang-timeout 秒] [--health-window 秒] -- <子命令及参数>\n"
             "      devcompanion data-status <任务 ID>\n"
             "别名：dc run、dc data-status")
    if not args or args[0] in ("-h", "--help") or args[:2] in (["run", "-h"], ["run", "--help"]):
        print(usage, flush=True)
        return 0
    if args[:2] in (["data-status", "-h"], ["data-status", "--help"]):
        print("用法：devcompanion data-status <任务 ID>（别名：dc data-status）\n"
              "只读查看本地下载状态。请在本机核验源文件和分片，再手动恢复。", flush=True)
        return 0
    if args[0] == "data-status" and len(args) == 2:
        code = data_sentinel.show_state(args[1])
        if code:
            print("[client] 找不到有效的本地下载状态")
        else:
            print("[client] 状态仅供人工检查。请验证源文件及本地分片，再用本地原命令和环境变量执行。")
        return code
    if args[0] != "run":
        print(usage, flush=True)
        return 2

    try:
        hang_timeout, health_window, task_type, data_path, cmd = _parse_run_args(args[1:])
    except ValueError as exc:
        print(f"[client] 参数错误：{exc}\n{usage}", flush=True)
        return 2
    if not cmd:
        print(usage, flush=True)
        return 2

    cfg = load_config()
    if health_window is None:
        health_window = positive(os.getenv("DC_HEALTH_WINDOW"), 60)
    if hang_timeout is None:
        hang_timeout = positive(os.getenv("DC_HANG_TIMEOUT"), DEFAULT_HANG_TIMEOUT, math.inf)
    settings = MonitorSettings.from_env(hang_timeout, health_window)
    data_task = task_type != 'train'
    download = data_sentinel.Download.prepare(cmd, data_path) if task_type == 'download' else None
    if data_task:
        settings = replace(settings, cpu_only=True, auto_terminate=False)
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

        current_cmd = list(cmd)
        retry_count = 0
        root_task_id: str | None = None
        parent_task_id: str | None = None

        while True:
            args_clean, args_count = sanitize_args_with_count(current_cmd[1:])
            command_clean, cmd_count = sanitize_text_with_count(current_cmd[0])
            if args_count + cmd_count > 0:
                print(
                    f"[client] 本地脱敏：启动参数中已替换 {args_count + cmd_count} 处敏感信息",
                    flush=True,
                )

            start_payload = {
                "agent_id": agent_id,
                "task_name": sanitize_text(_derive_task_name(current_cmd)),
                "command": command_clean,
                "args": shlex.join(args_clean),
                "argv": args_clean,
                "git_commit": git_commit,
                "retry_count": retry_count,
                "root_task_id": root_task_id,
                "parent_task_id": parent_task_id,
                "monitor_protocol": 1,
                "health_window_sec": health_window,
            }
            if data_task:
                # Data commands and logs may contain credentials in arbitrary tool-specific syntax.
                start_payload.update(task_type=task_type, task_name=task_type,
                                     command=download.tool if download else task_type, args="", argv=[])
            try:
                resp = http.post(
                    f"{cfg.server_url}/api/v1/tasks/start",
                    headers=headers,
                    json=start_payload,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[client] 上报任务开始失败：{type(exc).__name__}", flush=True)
                return 1
            if resp.status_code >= 400:
                _print_error("上报任务开始失败", resp)
                return 1
            start_data = resp.json()
            task_id = start_data.get("task_id")
            if not task_id:
                print("[client] 任务开始响应缺少 task_id", flush=True)
                return 1
            if data_task and start_data.get("task_type") != task_type:
                print("[client] 数据任务需要支持 task_type 的服务端。", flush=True)
                return 1
            if not root_task_id:
                root_task_id = start_data.get("root_task_id") or task_id
            retry_info = f"，重试 {retry_count} 次" if retry_count else ""
            print(
                f"[client] 任务已登记：{task_id}（Git: {git_commit}{retry_info}）",
                flush=True,
            )

            data_reason = None
            negotiated = start_data.get("monitor_protocol") == 1
            try:
                monitor = _run_monitor(
                    http, cfg, agent_id, task_id, settings,
                    restarted=parent_task_id is not None, negotiated=negotiated,
                )
                if data_task:
                    tool = download.tool if download else ""
                    reasons = set()

                    def observe(line):
                        reasons.add(data_sentinel.classify(task_type, tool, 0, sanitize_text(line)))

                    monitor.poll = None
                    staged = download and download.staged is not None
                    if staged and monitor.emit:
                        report = monitor.emit
                        # A zero exit is provisional until the staged file passes validation.
                        monitor.emit = lambda event, **fields: (
                            True if event == "recovered" else report(event, **fields)
                        )
                    if download and not staged:
                        download.capture_source()
                    try:
                        result = watcher.run_command(current_cmd, hang_timeout=hang_timeout,
                                                     monitor=monitor, log_observer=observe)
                        reasons.add(data_sentinel.classify(
                            task_type, tool, result["exit_code"], sanitize_text(result.get("tail_logs") or ""),
                        ))
                        priority = ("source_changed", "transfer_interrupted", "disk_full",
                                    "missing_file", "permission", "parse_error")
                        data_reason = next((reason for reason in priority if reason in reasons),
                                           "download_error" if download else "preprocess_error")
                        if staged and (data_reason == "source_changed" or
                                       (result["exit_code"] == 0 and not download.publish())):
                            result["exit_code"] = 1
                            data_reason = "source_changed"
                    finally:
                        if staged:
                            download.close()
                            current_cmd = list(cmd)
                else:
                    result = watcher.run_command(current_cmd, hang_timeout=hang_timeout, monitor=monitor)
            except KeyboardInterrupt:
                print("[client] 已被用户中断。", flush=True)
                return 130

            cleanup_failed = result.get("cleanup_failed", False)
            if cleanup_failed:
                print("[client] 进程树清理未确认，已停止自动重跑，请人工检查", flush=True)
            elif result.get("timed_out"):
                print(
                    f"[client] 检测到假死（日志静默超过 {hang_timeout:g} 秒），已终止进程树",
                    flush=True,
                )

            tail_clean, redacted_count = sanitize_text_with_count(
                "" if data_task else result.get("tail_logs") or "",
            )
            if redacted_count > 0:
                print(
                    f"[client] 本地脱敏：日志中已替换 {redacted_count} 处敏感信息",
                    flush=True,
                )

            finish_payload = {
                "exit_code": result["exit_code"],
                "tail_logs": tail_clean,
                "duration_sec": result["duration_sec"],
                "git_commit": git_commit,
                "failure_type": result.get("failure_type"),
                "retry_count": retry_count,
                "root_task_id": root_task_id,
            }
            disposition = result.get("monitor_action") or {}
            recovery = result.get("recovery_result")
            if data_task and data_reason == "source_changed" and result["exit_code"] != 0:
                recovery = None
            fast_crash = recovery == "fast_crash"
            if negotiated and recovery:
                finish_payload["recovery_result"] = recovery
            if negotiated and disposition:
                finish_payload["monitor_command_id"] = disposition["command_id"]
            if negotiated and cleanup_failed:
                finish_payload["monitor_cleanup_failed"] = True
            can_resume = False
            if data_task:
                resume_unavailable = None
                if download and result["exit_code"] != 0 and data_reason in ("source_changed", "transfer_interrupted"):
                    can_resume = download.assess(data_path, data_reason)
                    if (data_reason == "transfer_interrupted"
                            and data_sentinel.has_aria2_control(download.tool, data_path)):
                        can_resume = False
                        resume_unavailable = "aria2_control_file"
                        print("[client] 检测到或无法确认 .aria2 控制文件，无法验证已下载分块。"
                              "请保留分片和控制文件，核对源文件后在本机用原 aria2c 命令续传。",
                              flush=True)
                    saved = data_sentinel.save_state(task_id, download.tool, can_resume,
                                                     download.snapshot, download.source, data_reason)
                    can_resume = can_resume and saved
                    if saved:
                        print(f"[client] 本地下载状态：devcompanion data-status {task_id}", flush=True)
                    else:
                        print("[client] 无法保存本地下载状态。", flush=True)
                finish_payload["data_result"] = {
                    "reason": "ready" if result["exit_code"] == 0 else data_reason,
                    "can_resume": can_resume,
                    "resume_unavailable": resume_unavailable,
                    "summary": (data_sentinel.summarize(data_path) or None) if result["exit_code"] == 0 else None,
                }
            for key in ("final_metrics", "best_metrics"):
                if not data_task and result.get(key):
                    finish_payload[key] = result[key]
            if not data_task:
                hyperparameters = extract_hyperparameters(args_clean)
                if hyperparameters:
                    finish_payload["hyperparameters"] = hyperparameters
            try:
                resp = http.post(
                    f"{cfg.server_url}/api/v1/tasks/{task_id}/finish",
                    headers=headers,
                    json=finish_payload,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[client] 上报任务结束失败：{type(exc).__name__}", flush=True)
                return CIRCUIT_BROKEN_EXIT_CODE if fast_crash else 1
            if resp.status_code >= 400:
                _print_error("上报任务结束失败", resp)
                return CIRCUIT_BROKEN_EXIT_CODE if fast_crash else 1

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

            if fast_crash or (finish_data.get("status") == "circuit_broken"
                              and not finish_data.get("awaiting_command")):
                return CIRCUIT_BROKEN_EXIT_CODE
            if cleanup_failed:
                return 1
            if disposition.get("action") == "force_restart":
                if finish_data.get("status") != "restarting":
                    return 1
                parent_task_id = task_id
                retry_count = finish_data["retry_count"]
                continue

            if not finish_data.get("awaiting_command"):
                exit_code = result["exit_code"]
                if exit_code == 0:
                    return 0
                return exit_code if 1 <= exit_code <= 255 else 1

            print(
                "[client] 任务失败，等待手机端飞书卡片指令（最多 10 分钟，Ctrl+C 可退出）...",
                flush=True,
            )
            try:
                command = (_wait_for_command(http, cfg, agent_id, task_id, data_task=True)
                           if data_task else _wait_for_command(http, cfg, agent_id, task_id))
            except KeyboardInterrupt:
                print("[client] 已中断指令轮询。", flush=True)
                return 0

            if command is None:
                print("[client] 等待手机指令超时，退出。", flush=True)
                return 1 if data_task else 0

            action = command["action"]
            cmd_task_id = task_id
            requested_at = command.get("requested_at")

            if action == "ignore":
                print("任务已按手机指令忽略", flush=True)
                _report_action_result(
                    http,
                    cfg,
                    cmd_task_id,
                    "ignore",
                    "ignored",
                    "用户选择忽略任务",
                    requested_at,
                    command["command_id"],
                )
                return 0

            if data_task:
                replay_argv = list(cmd)
                if action == "resume_download" or (download and download.explicit):
                    replay_argv = download.stage(cmd) if download and can_resume else None
                if replay_argv is None:
                    print("[client] 续传验证失败，已保留原文件，请人工检查源与分片。", flush=True)
                    _report_action_result(http, cfg, task_id, action, "resume_blocked", "",
                                          requested_at, command["command_id"])
                    return 1
                if not _report_action_result(http, cfg, task_id, action, "action_received", "",
                                             requested_at, command["command_id"]):
                    if download:
                        download.close()
                    return 1
                current_cmd = replay_argv
                parent_task_id = task_id
                retry_count += 1
                continue

            if action == "abort":
                print("[client] 服务端已触发熔断，终止等待并退出", flush=True)
                _report_action_result(
                    http,
                    cfg,
                    cmd_task_id,
                    "abort",
                    "circuit_broken",
                    "服务端熔断，客户端终止等待",
                    requested_at,
                    command["command_id"],
                )
                return CIRCUIT_BROKEN_EXIT_CODE

            # action == restart_lower_bs
            target_bs = command.get("target_batch_size")
            new_cmd, old_bs, new_bs = rewrite_batch_size(current_cmd, target_bs)
            if old_bs is None or old_bs <= 1 or new_bs is None or new_bs == old_bs:
                print(
                    "[client] 当前命令无法降参（无 --batch-size 或已为 1），已上报 cannot_downscale。",
                    flush=True,
                )
                _report_action_result(
                    http,
                    cfg,
                    cmd_task_id,
                    "restart_lower_bs",
                    "cannot_downscale",
                    "无 --batch-size 或 batch-size 已为 1",
                    requested_at,
                    command["command_id"],
                )
                return 1

            print(f"[client] 已收到降参重跑指令：batch-size {old_bs} -> {new_bs}", flush=True)
            if not _report_action_result(
                http,
                cfg,
                cmd_task_id,
                "restart_lower_bs",
                "action_received",
                f"batch-size {old_bs} -> {new_bs}",
                requested_at,
                command["command_id"],
            ):
                return 1

            parent_task_id = task_id
            current_cmd = new_cmd
            server_retry = command.get("retry_count")
            try:
                retry_count = int(server_retry) if server_retry is not None else retry_count + 1
            except (TypeError, ValueError):
                retry_count += 1
            continue


if __name__ == "__main__":
    sys.exit(main())
