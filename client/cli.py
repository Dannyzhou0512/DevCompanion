# -*- coding: utf-8 -*-
"""轻量 CLI 客户端入口：python -m client.cli run [--hang-timeout 秒] -- <子命令及参数>"""

from dataclasses import replace
from pathlib import Path

import getpass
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
from .config import (
    ClientConfig,
    SOURCE_LABELS,
    delete_user_config,
    load_config,
    normalize_server_url,
    resolve_config,
    save_user_config,
    validate_token,
)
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


BATCH_SIZE_FLAGS = (
    "--batch-size",
    "--batch_size",
    "--per-device-train-batch-size",
    "--per_device_train_batch_size",
    "--micro-batch-size",
    "--micro_batch_size",
)
_BATCH_SIZE_FLAG_SET = frozenset(BATCH_SIZE_FLAGS)


def rewrite_batch_size(
    cmd_list: list[str],
    target_batch_size: int | None = None,
) -> tuple[list[str], int | None, int | None]:
    """按白名单重写命令中的批大小参数，保持原参数名不变，返回 (新命令, 旧值, 新值)。"""
    new_cmd = list(cmd_list)
    old_value: int | None = None
    index = -1
    style = ""
    matched_flag = ""

    for i, arg in enumerate(new_cmd):
        if arg in _BATCH_SIZE_FLAG_SET:
            if i + 1 >= len(new_cmd):
                return new_cmd, None, None
            try:
                old_value = int(new_cmd[i + 1])
            except (TypeError, ValueError):
                return new_cmd, None, None
            index = i
            style = "space"
            matched_flag = arg
            break
        if "=" in arg:
            flag, raw_val = arg.split("=", 1)
            if flag in _BATCH_SIZE_FLAG_SET:
                try:
                    old_value = int(raw_val)
                except (TypeError, ValueError):
                    return new_cmd, None, None
                index = i
                style = "eq"
                matched_flag = flag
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
        new_cmd[index] = f"{matched_flag}={new_value}"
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


def _client_kwargs(timeout: float, trust_env: bool) -> dict:
    return {"timeout": timeout} if trust_env else {"timeout": timeout, "trust_env": False}


def _has_proxy_env() -> bool:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        if os.getenv(name, "").strip():
            return True
    return False


def _probe_direct_health(server_url: str) -> bool:
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as direct_http:
            resp = direct_http.get(f"{server_url}/health")
            return resp.status_code == 200 and resp.json().get("status") == "ok"
    except Exception:  # noqa: BLE001
        return False


def _start_heartbeat(cfg: ClientConfig, agent_id: str, progress_getter=None) -> threading.Thread:
    headers = _headers(cfg)
    url = f"{cfg.server_url}/api/v1/agents/{agent_id}/heartbeat"
    trust_env = getattr(cfg, "trust_env", True)

    def loop() -> None:
        while True:
            time.sleep(HEARTBEAT_INTERVAL_SEC)
            payload = None
            if callable(progress_getter):
                try:
                    payload = progress_getter()
                except Exception:  # noqa: BLE001
                    payload = None
            try:
                kwargs = {"headers": headers, **_client_kwargs(10.0, trust_env)}
                if isinstance(payload, dict) and payload.get("task_id"):
                    kwargs["json"] = payload
                httpx.post(url, **kwargs)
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


def _parse_login_args(args: list[str]) -> tuple[str | None, str | None, bool]:
    server_url: str | None = None
    agent_name: str | None = None
    direct = False
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--server-url":
            if i + 1 >= len(args):
                raise ValueError("--server-url 缺少参数值")
            server_url = args[i + 1]
            i += 2
            continue
        if token.startswith("--server-url="):
            server_url = token.split("=", 1)[1]
            i += 1
            continue
        if token == "--agent-name":
            if i + 1 >= len(args):
                raise ValueError("--agent-name 缺少参数值")
            agent_name = args[i + 1]
            i += 2
            continue
        if token.startswith("--agent-name="):
            agent_name = token.split("=", 1)[1]
            i += 1
            continue
        if token == "--direct":
            direct = True
            i += 1
            continue
        raise ValueError(f"不支持的参数：{token}")
    return server_url, agent_name, direct


def _cmd_login(args: list[str]) -> int:
    login_usage = (
        "用法：devcompanion login [--server-url 地址] [--agent-name 名称] [--direct]（别名：dc login）\n"
        "交互式输入网关地址和 API Token，校验通过后保存到本机用户配置。加 --direct 可忽略系统代理直连网关。"
    )
    if any(flag in ("-h", "--help") for flag in args):
        print(login_usage, flush=True)
        return 0
    try:
        server_url_arg, agent_name_arg, direct = _parse_login_args(args)
    except ValueError as exc:
        print(f"[client] 参数错误：{exc}\n{login_usage}", flush=True)
        return 2

    existing = resolve_config(require_token=False)
    default_url = existing.config.server_url

    if server_url_arg is not None:
        server_url = normalize_server_url(server_url_arg)
    else:
        try:
            entered_url = input(f"网关地址 [{default_url}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[client] 已取消登录。", flush=True)
            return 1
        server_url = normalize_server_url(entered_url or default_url)

    try:
        token = getpass.getpass("API Token（输入已隐藏）: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n[client] 已取消登录。", flush=True)
        return 1

    if not validate_token(token):
        print(
            "[错误] DC_API_TOKEN 格式无效。请检查是否混入非 ASCII 字符、空白或控制字符，"
            "并确认只复制了 Token 本身。",
            flush=True,
        )
        return 1

    trust_env = False if direct else getattr(existing.config, "trust_env", True)
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(**_client_kwargs(10.0, trust_env)) as http:
        try:
            health_resp = http.get(f"{server_url}/health")
        except Exception as exc:  # noqa: BLE001
            print(
                f"[client] 无法连接网关（{server_url}）：{type(exc).__name__}。"
                "请确认服务端已启动且当前机器可访问该地址。",
                flush=True,
            )
            if trust_env and _has_proxy_env() and _probe_direct_health(server_url):
                print(
                    "[client] 提示：检测到系统代理环境变量，但直连网关正常。"
                    "请改用 `devcompanion login --direct` 或设置 `DC_TRUST_ENV=0`。",
                    flush=True,
                )
            return 1
        try:
            health_data = health_resp.json()
        except Exception:  # noqa: BLE001
            health_data = {}
        if health_resp.status_code != 200 or health_data.get("status") != "ok":
            print(
                f"[client] 网关健康检查未通过（HTTP {health_resp.status_code}）。"
                "请联系管理员检查服务端 PostgreSQL 与 Redis 状态。",
                flush=True,
            )
            return 1

        try:
            whoami_resp = http.get(f"{server_url}/api/v1/auth/whoami", headers=headers)
        except Exception as exc:  # noqa: BLE001
            print(f"[client] 校验 API Token 失败：{type(exc).__name__}", flush=True)
            return 1
        if whoami_resp.status_code in (401, 403):
            print(
                "[client] API Token 无效或账号已停用。请向管理员核对 Token 后重试。",
                flush=True,
            )
            return 1
        if whoami_resp.status_code >= 400:
            _print_error("校验身份失败", whoami_resp)
            return 1
        try:
            whoami = whoami_resp.json()
        except Exception:  # noqa: BLE001
            whoami = {}

    agent_name = (
        agent_name_arg.strip()
        if agent_name_arg is not None
        else (existing.config.agent_name if existing.agent_name_source == "user_config" else "")
    )
    saved_path = save_user_config(
        server_url,
        token,
        agent_name=agent_name,
        trust_env=False if direct else None,
    )
    username = sanitize_text(str(whoami.get("username") or "unknown"))
    print(f"[client] 登录成功！当前账号：{username}", flush=True)
    if direct:
        print("[client] 已启用直连模式（忽略系统代理变量）。", flush=True)
    print(f"[client] 配置已保存到：{saved_path}", flush=True)
    if not whoami.get("feishu_bound"):
        print(
            "[client] 下一步：请打开飞书私聊团队机器人，发送 `bind <你的API Token>`"
            "（替换为本人的 Token，去掉尖括号），完成后运行 `devcompanion doctor` 确认。",
            flush=True,
        )
    else:
        print("[client] 飞书账号已绑定，运行 `devcompanion doctor` 或直接开始训练即可。", flush=True)
    return 0


def _cmd_logout(args: list[str]) -> int:
    logout_usage = (
        "用法：devcompanion logout（别名：dc logout）\n"
        "清除本机用户级登录配置。"
    )
    if any(flag in ("-h", "--help") for flag in args):
        print(logout_usage, flush=True)
        return 0
    if args:
        print(f"[client] 参数错误：不支持的参数 {args[0]}\n{logout_usage}", flush=True)
        return 2
    deleted, path = delete_user_config()
    if deleted:
        print(f"[client] 已清除本地登录配置：{path}", flush=True)
    else:
        print(f"[client] 未找到本地登录配置（{path}），无需清理。", flush=True)
    return 0


def _cmd_doctor(args: list[str]) -> int:
    doctor_usage = (
        "用法：devcompanion doctor [--test-card]（别名：dc doctor）\n"
        "检查本地配置、网关连通性、Token 鉴权和飞书绑定状态；加 --test-card 发送测试通知。"
    )
    if any(flag in ("-h", "--help") for flag in args):
        print(doctor_usage, flush=True)
        return 0
    test_card = False
    for token in args:
        if token == "--test-card":
            test_card = True
        else:
            print(f"[client] 参数错误：不支持的参数 {token}\n{doctor_usage}", flush=True)
            return 2

    resolved = resolve_config(require_token=False)
    cfg = resolved.config
    server_src = SOURCE_LABELS.get(resolved.server_url_source, resolved.server_url_source)
    token_src = SOURCE_LABELS.get(resolved.token_source, resolved.token_source)

    if not cfg.api_token:
        print(
            f"[FAIL] 本地配置：未找到 DC_API_TOKEN（网关 {cfg.server_url}，来源：{server_src}）。\n"
            "       修复：运行 `devcompanion login` 完成登录。",
            flush=True,
        )
        return 1
    if not resolved.token_valid:
        print(
            f"[FAIL] 本地配置：DC_API_TOKEN 格式无效（来源：{token_src}，仅允许可见 ASCII 字符且不含空白）。\n"
            "       修复：重新运行 `devcompanion login`，确认只粘贴 Token 本身。",
            flush=True,
        )
        return 1
    trust_env = getattr(cfg, "trust_env", True)
    mode_note = "，直连模式（已忽略系统代理）" if not trust_env else ""
    print(
        f"[OK]   本地配置：Token 已设置（已脱敏，来源：{token_src}），网关 {cfg.server_url}（来源：{server_src}{mode_note}）",
        flush=True,
    )

    headers = _headers(cfg)
    with httpx.Client(**_client_kwargs(10.0, trust_env)) as http:
        try:
            health_resp = http.get(f"{cfg.server_url}/health")
        except Exception as exc:  # noqa: BLE001
            print(
                f"[FAIL] 网关连通性：无法连接 {cfg.server_url}（{type(exc).__name__}）。\n"
                "       修复：确认服务端已启动且当前训练机可访问该网关地址。",
                flush=True,
            )
            if trust_env and _has_proxy_env() and _probe_direct_health(cfg.server_url):
                print(
                    "[HINT] 代理诊断：检测到本机设置了系统代理环境变量，但直连网关正常！\n"
                    "       修复：运行 `devcompanion login --direct`，或在环境中设置 `DC_TRUST_ENV=0`（或将网关域名加入 NO_PROXY）。",
                    flush=True,
                )
            return 1
        try:
            health_data = health_resp.json()
        except Exception:  # noqa: BLE001
            health_data = {}
        if health_resp.status_code != 200 or health_data.get("status") != "ok":
            print(
                f"[FAIL] 网关连通性：服务状态异常（HTTP {health_resp.status_code}）。\n"
                "       修复：联系管理员检查服务端 PostgreSQL 与 Redis 状态。",
                flush=True,
            )
            return 1
        print(f"[OK]   网关连通性：正常（{cfg.server_url}）", flush=True)

        try:
            whoami_resp = http.get(f"{cfg.server_url}/api/v1/auth/whoami", headers=headers)
        except Exception as exc:  # noqa: BLE001
            print(
                f"[FAIL] 身份鉴权：请求失败（{type(exc).__name__}）。\n"
                "       修复：检查网络连接后重试。",
                flush=True,
            )
            return 1
        if whoami_resp.status_code in (401, 403):
            print(
                "[FAIL] 身份鉴权：Token 无效或账号已停用。\n"
                "       修复：联系管理员核对 Token，再运行 `devcompanion login`。",
                flush=True,
            )
            return 1
        if whoami_resp.status_code >= 400:
            print(
                f"[FAIL] 身份鉴权：服务端返回 HTTP {whoami_resp.status_code}。\n"
                "       修复：确认服务端已升级到支持 `/api/v1/auth/whoami` 的版本。",
                flush=True,
            )
            return 1
        try:
            whoami = whoami_resp.json()
        except Exception:  # noqa: BLE001
            whoami = {}
        username = sanitize_text(str(whoami.get("username") or "unknown"))
        version = sanitize_text(str(whoami.get("server_version") or "unknown"))
        print(f"[OK]   身份鉴权：账号 {username}（服务端版本 {version}）", flush=True)

        feishu_bound = bool(whoami.get("feishu_bound"))
        if feishu_bound:
            print("[OK]   飞书绑定：已绑定飞书账号", flush=True)
        else:
            print(
                "[WARN] 飞书绑定：尚未绑定飞书账号。\n"
                "       修复：在飞书私聊团队机器人发送 `bind <你的API Token>`，完成后重跑 `devcompanion doctor`。",
                flush=True,
            )

        if whoami.get("bitable_configured") is False:
            print("[WARN] 多维表格：服务端暂未配置多维表格归档（不影响飞书告警）。", flush=True)

        if test_card:
            try:
                card_resp = http.post(f"{cfg.server_url}/api/v1/auth/test_card", headers=headers)
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[FAIL] 测试通知：请求失败（{type(exc).__name__}）。\n"
                    "       修复：检查网关网络连接后重试。",
                    flush=True,
                )
                return 1
            if card_resp.status_code >= 400:
                print(
                    f"[FAIL] 测试通知：服务端返回 HTTP {card_resp.status_code}。\n"
                    "       修复：确认服务端版本支持 `/api/v1/auth/test_card`。",
                    flush=True,
                )
                return 1
            try:
                card_data = card_resp.json()
            except Exception:  # noqa: BLE001
                card_data = {}
            msg = sanitize_text(str(card_data.get("message") or ""))
            if card_data.get("sent"):
                print(f"[OK]   测试通知：{msg or '已发送测试消息，请查收飞书。'}", flush=True)
            else:
                print(
                    f"[FAIL] 测试通知：{msg or '发送失败。'}\n"
                    "       修复：确认已完成飞书 `bind` 且服务端飞书应用凭据有效。",
                    flush=True,
                )
                return 1

    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")

    args = list(sys.argv[1:] if argv is None else argv)
    usage = ("用法：devcompanion run [--task-type {train,download,preprocess}] [--data-path 路径] "
             "[--hang-timeout 秒] [--health-window 秒] -- <子命令及参数>\n"
             "      devcompanion login [--server-url 地址] [--agent-name 名称]\n"
             "      devcompanion logout\n"
             "      devcompanion doctor [--test-card]\n"
             "      devcompanion data-status <任务 ID>\n"
             "别名：dc run、dc login、dc logout、dc doctor、dc data-status")
    if not args or args[0] in ("-h", "--help") or args[:2] in (["run", "-h"], ["run", "--help"]):
        print(usage, flush=True)
        return 0
    if args[0] == "login":
        return _cmd_login(args[1:])
    if args[0] == "logout":
        return _cmd_logout(args[1:])
    if args[0] == "doctor":
        return _cmd_doctor(args[1:])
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

    with httpx.Client(**_client_kwargs(15.0, getattr(cfg, "trust_env", True))) as http:
        try:
            resp = http.post(
                f"{cfg.server_url}/api/v1/agents/register",
                headers=headers,
                json={"agent_name": cfg.agent_name, "hostname": cfg.hostname},
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[client] 无法连接服务端（{cfg.server_url}）：{type(exc).__name__}", flush=True)
            if getattr(cfg, "trust_env", True) and _has_proxy_env() and _probe_direct_health(cfg.server_url):
                print(
                    "[client] 提示：检测到系统代理环境变量，直连网关正常。可设置 `DC_TRUST_ENV=0` 或运行 `devcompanion login --direct`。",
                    flush=True,
                )
            return 1
        if resp.status_code >= 400:
            _print_error("注册 Agent 失败", resp)
            return 1
        agent_id = resp.json().get("agent_id")
        if not agent_id:
            print("[client] 注册返回缺少 agent_id", flush=True)
            return 1
        print(f"[client] Agent 已注册：{agent_id}", flush=True)

        live_state: dict = {}

        def _live_progress() -> dict | None:
            active_task_id = live_state.get("task_id")
            snap_fn = live_state.get("snapshot")
            if not active_task_id or not callable(snap_fn):
                return None
            data = snap_fn()
            return {"task_id": active_task_id, **data}

        try:
            _start_heartbeat(cfg, agent_id, progress_getter=_live_progress)
        except TypeError:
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
                    live_state["task_id"] = task_id
                    try:
                        result = watcher.run_command(
                            current_cmd,
                            hang_timeout=hang_timeout,
                            monitor=monitor,
                            progress_ref=live_state,
                        )
                    finally:
                        live_state.clear()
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
