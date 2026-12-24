# -*- coding: utf-8 -*-
"""飞书机器人能力：发消息/发卡片、消息事件处理、卡片回调、原地刷新与重试熔断。"""

import hashlib
import html
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    PatchMessageRequest,
    PatchMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)
from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
from sqlalchemy import select
from sqlalchemy.orm import Session

from server import config as server_config, data_tasks
from redis.exceptions import RedisError
from server.bitable_sync import enqueue_task_archive
from server.diagnoser import extract_batch_size
from server.task_state import active_incident, latest_payload, root_for_task, task_command
from server.db import SessionLocal
from server.models import Agent, Task, TaskEvent, User
from server.redis_client import redis_client

logger = logging.getLogger(__name__)

HANG_ACTIONS = ("continue_wait", "force_restart")
ACTIONS = ("restart_lower_bs", "ignore", *HANG_ACTIONS, *data_tasks.DATA_ACTIONS)
COMMAND_TTL_SEC = 600
MAX_TAIL_LOG_CHARS = 1200
SEND_MAX_RETRIES = 2
SEND_RETRY_BACKOFF_SEC = (0.3, 0.8)
RETRYABLE_FEISHU_CODES = frozenset({99991400, 99991429, 99991663, 429, 500, 502, 503, 504})

_CLIENT_LOCK = threading.Lock()
_CACHED_CLIENT_KEY: tuple[str, str] | None = None
_CACHED_CLIENT: lark.Client | None = None

_STATUS_NOTE = {
    "circuit_broken": "已达到最大自动重试次数，系统已熔断，请人工排查。",
    "PROCESS_HANG": "检测到假死，已终止进程树；不建议盲目降参，请人工确认阻塞原因。",
}


def _is_configured(value: str) -> bool:
    return bool(value) and "请填写" not in value


def _escape_md(value: Any) -> str:
    """飞书 markdown 安全转义，避免 <module> 等尖括号内容被当作标签吞掉。"""
    return html.escape(str(value), quote=False)


def _build_client() -> lark.Client:
    global _CACHED_CLIENT, _CACHED_CLIENT_KEY
    app_id = server_config.FEISHU_APP_ID
    app_secret = server_config.FEISHU_APP_SECRET
    if not _is_configured(app_id) or not _is_configured(app_secret):
        raise RuntimeError("飞书应用凭证未配置或仍为占位符")
    key = (app_id, app_secret)
    with _CLIENT_LOCK:
        if _CACHED_CLIENT is not None and _CACHED_CLIENT_KEY == key:
            return _CACHED_CLIENT
        client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.ERROR)
            .build()
        )
        _CACHED_CLIENT = client
        _CACHED_CLIENT_KEY = key
        return client


def _is_retryable_response(response: Any) -> bool:
    code = getattr(response, "code", None)
    try:
        if code is not None and int(code) in RETRYABLE_FEISHU_CODES:
            return True
    except (TypeError, ValueError):
        pass
    raw = getattr(response, "raw", None)
    status = getattr(raw, "status_code", None)
    return isinstance(status, int) and (status == 429 or status >= 500)


def _send_message_with_retry(
    request: CreateMessageRequest,
    *,
    label: str,
    out_meta: dict[str, Any] | None = None,
) -> bool:
    try:
        client = _build_client()
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s失败（客户端初始化异常）: %s", label, type(exc).__name__)
        return False

    for attempt in range(SEND_MAX_RETRIES + 1):
        try:
            response = client.im.v1.message.create(request)
        except (RuntimeError, ValueError) as exc:
            logger.warning("%s异常: %s", label, type(exc).__name__)
            return False
        except Exception as exc:  # noqa: BLE001
            if attempt < SEND_MAX_RETRIES:
                backoff = SEND_RETRY_BACKOFF_SEC[min(attempt, len(SEND_RETRY_BACKOFF_SEC) - 1)]
                time.sleep(backoff)
                continue
            logger.warning("%s异常（已重试 %d 次）: %s", label, attempt, type(exc).__name__)
            return False

        if response.success():
            if isinstance(out_meta, dict):
                msg_id = getattr(getattr(response, "data", None), "message_id", None)
                if isinstance(msg_id, str) and msg_id:
                    out_meta["message_id"] = msg_id
            return True
        if attempt < SEND_MAX_RETRIES and _is_retryable_response(response):
            backoff = SEND_RETRY_BACKOFF_SEC[min(attempt, len(SEND_RETRY_BACKOFF_SEC) - 1)]
            time.sleep(backoff)
            continue
        logger.warning(
            "%s失败 code=%s msg=%s log_id=%s",
            label,
            getattr(response, "code", None),
            getattr(response, "msg", None),
            response.get_log_id() if hasattr(response, "get_log_id") else None,
        )
        return False
    return False


def patch_interactive_card(message_id: str, card: dict) -> bool:
    """使用飞书 im.v1.message.patch 原地更新既有卡片（如回写客户端回执状态）。"""
    if not message_id:
        return False
    try:
        client = _build_client()
        request = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("构造更新卡片请求异常: %s", type(exc).__name__)
        return False

    for attempt in range(SEND_MAX_RETRIES + 1):
        try:
            response = client.im.v1.message.patch(request)
        except (RuntimeError, ValueError) as exc:
            logger.warning("更新交互卡片异常: %s", type(exc).__name__)
            return False
        except Exception as exc:  # noqa: BLE001
            if attempt < SEND_MAX_RETRIES:
                backoff = SEND_RETRY_BACKOFF_SEC[min(attempt, len(SEND_RETRY_BACKOFF_SEC) - 1)]
                time.sleep(backoff)
                continue
            logger.warning("更新交互卡片异常（已重试 %d 次）: %s", attempt, type(exc).__name__)
            return False

        if response.success():
            return True
        if attempt < SEND_MAX_RETRIES and _is_retryable_response(response):
            backoff = SEND_RETRY_BACKOFF_SEC[min(attempt, len(SEND_RETRY_BACKOFF_SEC) - 1)]
            time.sleep(backoff)
            continue
        logger.warning(
            "更新交互卡片失败 code=%s msg=%s",
            getattr(response, "code", None),
            getattr(response, "msg", None),
        )
        return False
    return False


def send_text_message(open_id: str, text: str) -> bool:
    """向单聊用户发送纯文本消息。"""
    content = json.dumps({"text": text}, ensure_ascii=False)
    request = (
        CreateMessageRequest.builder()
        .receive_id_type("open_id")
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(open_id)
            .msg_type("text")
            .content(content)
            .build()
        )
        .build()
    )
    return _send_message_with_retry(request, label="发送文本消息")


def _parse_batch_size(args_text: str) -> int | None:
    return extract_batch_size(args_text)


def _infer_target_batch_size(args_text: str, requested: Any = None) -> int | None:
    try:
        if requested is not None and str(requested).strip() != "":
            value = int(requested)
            if value >= 1:
                return value
    except (TypeError, ValueError):
        pass
    current = _parse_batch_size(args_text)
    if current is None or current <= 1:
        return None
    return max(1, current // 2)


def _normalize_diagnosis(diagnosis: dict[str, Any] | None, task: Task) -> dict[str, Any]:
    if diagnosis:
        return diagnosis
    return {
        "error_type": "UNKNOWN",
        "root_cause": task.summary or "未知错误，请查看日志。",
        "suggestion": "请查看日志并人工排查。",
        "recommended_action": "manual_check",
        "recommended_batch_size": None,
        "source": "rule_fallback",
    }


def _card_context(
    task: Task,
    user: User,
    agent: Agent | None,
    diagnosis: dict[str, Any] | None = None,
    retry_count: int | None = None,
    max_retries: int | None = None,
) -> dict[str, Any]:
    diag = _normalize_diagnosis(diagnosis, task)
    retries = int(retry_count if retry_count is not None else (task.retry_count or 0))
    limit = int(max_retries if max_retries is not None else server_config.MAX_AUTO_RETRIES)

    username = user.username if user else "unknown"
    agent_label = agent.agent_name if agent else "unknown"
    hostname = agent.hostname if agent else ""
    exit_code = task.exit_code if task.exit_code is not None else "unknown"

    error_type = str(diag.get("error_type") or "UNKNOWN")
    source = str(diag.get("source") or "rule_fallback")
    source_label = "LLM" if source == "llm" else "规则引擎"
    root_cause = str(diag.get("root_cause") or "")
    suggestion = str(diag.get("suggestion") or "")
    recommended_action = str(diag.get("recommended_action") or "manual_check")

    lines = (task.tail_logs or "").splitlines()[-15:]
    log_text = "\n".join(lines).strip() or "(无日志输出)"
    if len(log_text) > MAX_TAIL_LOG_CHARS:
        log_text = "...\n" + log_text[-(MAX_TAIL_LOG_CHARS - 4):]

    current_bs = _parse_batch_size(task.args or "")
    target = _infer_target_batch_size(task.args or "", diag.get("recommended_batch_size"))
    if current_bs is not None and target is not None and target >= current_bs:
        target = max(1, current_bs // 2) if current_bs > 1 else None

    is_circuit = task.status == "circuit_broken"
    can_restart = (
        not is_circuit
        and recommended_action == "restart_lower_bs"
        and current_bs is not None
        and current_bs > 1
        and target is not None
        and target >= 1
    )

    return {
        "diag": diag,
        "task_name": task.task_name or task.id,
        "username": username,
        "agent_label": agent_label,
        "hostname": hostname,
        "exit_code": exit_code,
        "error_type": error_type,
        "source_label": source_label,
        "root_cause": root_cause,
        "suggestion": suggestion,
        "recommended_action": recommended_action,
        "log_text": log_text,
        "retries": retries,
        "limit": limit,
        "current_bs": current_bs,
        "target": target,
        "is_circuit": is_circuit,
        "can_restart": can_restart,
    }


def _dashboard_link_button(label: str = "打开网页任务看板") -> dict[str, Any] | None:
    base = (getattr(server_config, "DC_PUBLIC_URL", "") or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return None
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": "default",
        "url": f"{base}/tasks",
    }


def _summary_elements(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    user_machine = f"{_escape_md(ctx['username'])} / {_escape_md(ctx['agent_label'])}"
    if ctx["hostname"]:
        user_machine += f" ({_escape_md(ctx['hostname'])})"

    info_md = (
        f"**任务名**：{_escape_md(ctx['task_name'])}\n"
        f"**用户/机器**：{user_machine}\n"
        f"**异常类型**：{_escape_md(ctx['error_type'])}\n"
        f"**诊断来源**：{_escape_md(ctx['source_label'])}\n"
        f"**根因分析**：{_escape_md(ctx['root_cause'])}\n"
        f"**修复建议**：{_escape_md(ctx['suggestion'])}\n"
        f"**退出码**：{_escape_md(ctx['exit_code'])}\n"
        f"**当前重试计数**：{ctx['retries']}/{ctx['limit']}"
    )
    return [
        {"tag": "markdown", "content": info_md},
        {"tag": "div", "text": {"tag": "plain_text",
                               "content": f"最近 15 行日志摘要\n{ctx['log_text']}"}},
    ]


def build_failure_card(
    task: Task,
    user: User,
    agent: Agent | None,
    diagnosis: dict[str, Any] | None = None,
    retry_count: int | None = None,
    max_retries: int | None = None,
) -> dict:
    ctx = _card_context(task, user, agent, diagnosis, retry_count, max_retries)
    elements = _summary_elements(ctx)

    if ctx["is_circuit"]:
        elements.append(
            {
                "tag": "markdown",
                "content": _escape_md(_STATUS_NOTE["circuit_broken"]),
            }
        )
    elif ctx["error_type"] == "PROCESS_HANG":
        elements.append(
            {
                "tag": "markdown",
                "content": _escape_md(_STATUS_NOTE["PROCESS_HANG"]),
            }
        )
    elif not ctx["can_restart"]:
        current_bs = ctx["current_bs"]
        if current_bs is None:
            note = "命令中未检测到受支持的批大小参数（如 --batch-size / --batch_size / --per_device_train_batch_size），无法自动降参，请人工排查。"
        elif current_bs <= 1:
            note = "batch-size 已为 1，无法继续降低，请人工排查。"
        else:
            note = "当前错误不建议自动降参，请人工排查。"
        elements.append({"tag": "markdown", "content": _escape_md(note)})

    actions: list[dict[str, Any]] = []
    if ctx["can_restart"]:
        actions.append(
            {
                "tag": "button",
                "text": {
                    "tag": "plain_text",
                    "content": f"降参重启（BS {ctx['current_bs']} -> {ctx['target']}）",
                },
                "type": "primary",
                "value": {
                    "task_id": task.id,
                    "agent_id": task.agent_id,
                    "action": "restart_lower_bs",
                    "target_batch_size": ctx["target"],
                },
            }
        )
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "忽略"},
                "type": "default",
                "value": {
                    "task_id": task.id,
                    "agent_id": task.agent_id,
                    "action": "ignore",
                },
            }
        )
    else:
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "人工排查/已阅"},
                "type": "primary",
                "value": {
                    "task_id": task.id,
                    "agent_id": task.agent_id,
                    "action": "ignore",
                },
            }
        )

    web_btn = _dashboard_link_button("网页详情")
    if web_btn is not None:
        actions.append(web_btn)
    elements.append({"tag": "action", "actions": actions})

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "red",
            "title": {"tag": "plain_text", "content": "任务失败告警"},
        },
        "elements": elements,
    }


def _build_processed_card(
    task: Task,
    user: User,
    agent: Agent | None,
    diagnosis: dict[str, Any] | None,
    *,
    mode: str,
    retry_count: int | None = None,
    max_retries: int | None = None,
    target_batch_size: int | None = None,
    new_count: int | None = None,
) -> dict:
    """生成点击处理后的原地刷新卡片（与发卡同版本字典结构，不再包含按钮）。"""
    ctx = _card_context(task, user, agent, diagnosis, retry_count, max_retries)
    elements = _summary_elements(ctx)
    limit = ctx["limit"]

    if mode == "restart":
        header_template = "blue"
        header_title = "任务已下发重启"
        footer = (
            f"✅ 已下发降参重启指令（BS -> {target_batch_size}），"
            f"重试 {new_count}/{limit}"
        )
    elif mode == "ignore":
        header_template = "grey"
        header_title = "任务已处理/已忽略"
        footer = "✅ 已确认人工排查/已忽略"
    else:
        header_template = "orange"
        header_title = "任务已熔断（需人工介入）"
        footer = f"⚠️ 已达最大自动重试次数（{limit} 次），已触发熔断，请人工排查。"

    elements.append({"tag": "markdown", "content": footer})
    web_btn = _dashboard_link_button("查看网页任务看板")
    if web_btn is not None:
        elements.append({"tag": "action", "actions": [web_btn]})
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": header_template,
            "title": {"tag": "plain_text", "content": header_title},
        },
        "elements": elements,
    }


def patch_failure_card_receipt(
    message_id: str,
    task: Task,
    user: User,
    agent: Agent | None,
    diagnosis: dict[str, Any] | None,
    *,
    action: str,
    status: str,
    detail: str = "",
) -> bool:
    """客户端回执后二次刷新既有飞书卡片，展示最终执行结果。"""
    if not message_id:
        return False
    ctx = _card_context(task, user, agent, diagnosis)
    elements = _summary_elements(ctx)
    detail_note = f"（{detail[:200]}）" if detail else ""
    if status == "action_received" and action == "restart_lower_bs":
        template, title = "blue", "客户端已确认重启"
        footer = f"✅ 客户端已收到降参重启指令并开始重跑{detail_note}"
    elif status == "cannot_downscale":
        template, title = "orange", "无法自动降参（需人工介入）"
        footer = f"⚠️ 客户端回报无法继续降低 batch-size{detail_note}，请人工排查。"
    elif status == "circuit_broken":
        template, title = "orange", "客户端已中止等待（已熔断）"
        footer = f"⚠️ 客户端已确认收到熔断指令并安全退出{detail_note}。"
    elif status == "ignored":
        template, title = "grey", "客户端已忽略该任务"
        footer = "✅ 客户端已确认忽略告警并退出等待。"
    else:
        return False
    elements.append({"tag": "div", "text": {"tag": "plain_text", "content": footer}})
    web_btn = _dashboard_link_button("查看网页任务看板")
    if web_btn is not None:
        elements.append({"tag": "action", "actions": [web_btn]})
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }
    return patch_interactive_card(message_id, card)


def build_success_card(task: Task, duration_sec: float | None, experiment: dict) -> dict:
    """Render the experiment summary as plain text, including literal angle brackets."""
    duration = f"{duration_sec:.1f} s" if duration_sec is not None else "未知"
    lines = [
        f"任务 {task.task_name or task.id}",
        f"任务 ID {task.id}",
        f"运行耗时 {duration}",
        f"Git {(task.git_commit or 'unknown')[:12]}",
    ]
    for key, label in (
        ("hyperparameters", "关键超参"),
        ("best_metrics", "最佳指标"),
        ("final_metrics", "最终指标"),
    ):
        values = experiment.get(key, {})
        if values:
            lines.append(f"{label} " + " · ".join(f"{name}={value}" for name, value in values.items()))
    if not (experiment.get("best_metrics") or experiment.get("final_metrics")):
        lines.append("任务已成功完成，日志中未识别到训练指标。")
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}}
    ]
    web_btn = _dashboard_link_button("查看网页任务看板")
    if web_btn is not None:
        elements.append({"tag": "action", "actions": [web_btn]})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "green", "title": {"tag": "plain_text", "content": "实验成功喜报"}},
        "elements": elements,
    }


def send_success_card(open_id: str, task: Task, duration_sec: float | None, experiment: dict) -> bool:
    try:
        card = build_success_card(task, duration_sec, experiment)
        return _send_interactive_card(open_id, card)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Success card delivery failed: %s", type(exc).__name__)
        return False


def _send_interactive_card(
    open_id: str,
    card: dict,
    *,
    out_meta: dict[str, Any] | None = None,
) -> bool:
    request = (
        CreateMessageRequest.builder()
        .receive_id_type("open_id")
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(open_id)
            .msg_type("interactive")
            .content(json.dumps(card, ensure_ascii=False))
            .build()
        )
        .build()
    )
    if out_meta is not None:
        return _send_message_with_retry(request, label="发送交互卡片", out_meta=out_meta)
    return _send_message_with_retry(request, label="发送交互卡片")


_MONITOR_MESSAGES = {
    "suspected": ("疑似假死", "任务持续静默且活跃度低，进程仍在运行。", "orange"),
    "action_received": ("指令已收到", "客户端已确认重启指令，正在准备启动重跑进程。", "blue"),
    "process_started": ("重跑进程已启动", "正在观察日志或进程活跃度。", "blue"),
    "recovered": ("恢复成功", "任务通过健康观察或已正常完成。", "green"),
    "recovery_stalled": ("恢复未进展", "观察窗内无日志或可确认的活动，已转人工。", "orange"),
    "fast_crash": ("快速连崩熔断", "重跑进程在健康窗内再次崩溃，已停止自动重试。", "red"),
    "cleanup_failed": ("进程树清理未确认", "已停止自动重跑，请人工检查残余子进程。", "red"),
    "budget_exhausted": ("累计重试预算熔断", "进程已停止，需人工排查。", "red"),
}


def send_monitor_card(open_id: str, task: Task, event: str, incident=None) -> bool:
    title, message, color = _MONITOR_MESSAGES[event]
    elements = [{
        "tag": "div", "text": {"tag": "plain_text",
                               "content": f"{task.task_name or '任务'} ({task.id})\n{message}"},
    }]
    if incident:
        elements.append({"tag": "action", "actions": [
            {
                "tag": "button", "text": {"tag": "plain_text", "content": label},
                "type": style, "value": {
                    "action": action, "task_id": task.id, "agent_id": task.agent_id,
                    "incident_id": incident["incident_id"],
                },
            }
            for action, label, style in (
                ("continue_wait", "继续等待", "default"), ("force_restart", "强行重启", "danger")
            )
        ]})
    return _send_interactive_card(open_id, {
        "config": {"wide_screen_mode": True},
        "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    })


_DATA_ACTION_LABELS = {
    "resume_download": "继续续传", "rerun_task": "重跑", "ignore": "忽略",
}


def build_data_card(task, outcome):
    title, reason = outcome["title"], outcome["reason"]
    message = f"任务 {task.id}\n{data_tasks.describe(outcome)}"
    if outcome["actions"]:
        message += "\n请在 10 分钟内处理，并保持原终端运行。"
    elements = [{"tag": "div", "text": {"tag": "plain_text", "content": message}}]
    if outcome["actions"]:
        elements.append({"tag": "action", "actions": [
            {
                "tag": "button", "text": {"tag": "plain_text", "content": _DATA_ACTION_LABELS[action]},
                "type": "default", "value": {"action": action, "task_id": task.id, "agent_id": task.agent_id},
            }
            for action in outcome["actions"]
        ]})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "green" if reason == "ready" else "orange",
                   "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


def send_data_card(open_id, task, outcome):
    try:
        return _send_interactive_card(open_id, build_data_card(task, outcome))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Feishu data card delivery failed: %s", type(exc).__name__)
        return False


def send_failure_card(
    open_id: str,
    task: Task,
    user: User,
    agent: Agent | None,
    diagnosis: dict[str, Any] | None = None,
    retry_count: int | None = None,
    max_retries: int | None = None,
    *,
    out_meta: dict[str, Any] | None = None,
) -> bool:
    """向单聊用户发送失败告警交互卡片。"""
    try:
        card = build_failure_card(
            task,
            user,
            agent,
            diagnosis=diagnosis,
            retry_count=retry_count,
            max_retries=max_retries,
        )
        if out_meta is not None:
            return _send_interactive_card(open_id, card, out_meta=out_meta)
        return _send_interactive_card(open_id, card)
    except Exception as exc:  # noqa: BLE001
        logger.warning("发送失败卡片异常: %s", type(exc).__name__)
        return False


def _toast_response(
    content: str,
    toast_type: str = "info",
    card_data: dict | None = None,
) -> P2CardActionTriggerResponse:
    body: dict[str, Any] = {"toast": {"type": toast_type, "content": content}}
    if card_data is not None:
        body["card"] = {"type": "raw", "data": card_data}
    return P2CardActionTriggerResponse(body)


def _extract_message_text(event: P2ImMessageReceiveV1) -> str:
    message = event.event.message
    if message is None or message.message_type != "text":
        return ""
    try:
        data = json.loads(message.content or "{}")
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("text") or "").strip()


def _bind_user(open_id: str, token: str) -> str:
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(
                User.api_token_hash == token_hash,
                User.is_active.is_(True),
            )
        )
        if user is None:
            logger.warning("bind failed: invalid token")
            return "绑定失败：Token 无效或账号已停用。"

        other = db.scalar(
            select(User).where(
                User.feishu_open_id == open_id,
                User.id != user.id,
            )
        )
        if other is not None:
            return "绑定失败：该飞书账号已绑定其他用户，请先联系管理员解绑。"

        if user.feishu_open_id == open_id:
            return f"绑定成功：当前账号已经是 {user.username}，无需重复绑定。"

        if user.feishu_open_id and user.feishu_open_id != open_id:
            return (
                f"绑定失败：账号 {user.username} 已绑定其他飞书账号，已拒绝覆盖。"
                "如需换绑，请由原飞书发送 unbind 或联系管理员解绑后再绑定。"
            )

        user.feishu_open_id = open_id
        try:
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            logger.warning("bind commit failed: %s", type(exc).__name__)
            return "绑定失败：该飞书账号可能已被其他用户绑定，请稍后重试。"
        return f"绑定成功：{user.username}，后续任务告警将推送到此飞书账号。"


def _unbind_user(open_id: str) -> str:
    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(
                User.feishu_open_id == open_id,
                User.is_active.is_(True),
            )
        )
        if user is None:
            return "当前飞书尚未绑定任何启用中的账号，无需解绑。"
        username = user.username
        user.feishu_open_id = None
        db.commit()
    return f"已解除账号 {username} 与当前飞书的绑定。如需重新绑定，请发送：bind <你的Token>"


_MUTE_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|hr)?$", re.I)
DEFAULT_MUTE_SEC = 7200
MAX_MUTE_SEC = 86400


def _parse_mute_duration(raw: str) -> int | None:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return DEFAULT_MUTE_SEC
    match = _MUTE_DURATION_RE.fullmatch(cleaned)
    if not match:
        return None
    amount = float(match.group(1))
    unit = match.group(2) or "m"
    if unit.startswith("h"):
        seconds = int(amount * 3600)
    elif unit.startswith("m"):
        seconds = int(amount * 60)
    else:
        seconds = int(amount)
    if seconds < 60 or seconds > MAX_MUTE_SEC:
        return None
    return seconds


def _mute_user(open_id: str, duration_arg: str) -> str:
    seconds = _parse_mute_duration(duration_arg)
    if seconds is None:
        return "时长格式无效，示例：mute 30m、mute 2h（支持 1 分钟至 24 小时，默认 2h）。"
    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(
                User.feishu_open_id == open_id,
                User.is_active.is_(True),
            )
        )
        if user is None:
            return "尚未绑定，请先发送：bind <你的Token>"
        user_id = user.id
    try:
        redis_client.set_user_mute(user_id, seconds)
    except RedisError:
        return "设置免打扰失败（Redis 暂不可用），请稍后重试。"
    return (
        f"已开启免打扰（{_format_duration(seconds)}）。期间任务仍会正常归档到多维表格与网页看板，"
        "常规卡片推送将暂停（严重熔断告警仍会通知），发送 unmute 可随时恢复。"
    )


def _unmute_user(open_id: str) -> str:
    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(
                User.feishu_open_id == open_id,
                User.is_active.is_(True),
            )
        )
        if user is None:
            return "尚未绑定，请先发送：bind <你的Token>"
        user_id = user.id
    try:
        redis_client.clear_user_mute(user_id)
    except RedisError:
        return "关闭免打扰失败（Redis 暂不可用），请稍后重试。"
    return "已关闭免打扰，飞书任务通知已恢复正常推送。"


def _help_text() -> str:
    return (
        "DevCompanion 飞书私聊指令：\n"
        "• status — 查看运行中任务实时进度、失联提醒与最近实验\n"
        "• ping — 查看当前绑定的账号名\n"
        "• bind <Token> — 绑定个人 API Token（仅限私聊）\n"
        "• unbind — 解除当前飞书绑定\n"
        "• mute [时长] — 开启免打扰，如 mute 2h / mute 30m（默认 2h）\n"
        "• unmute — 关闭免打扰，恢复推送\n"
        "• help — 显示本帮助信息"
    )


def _query_bound_username(open_id: str) -> str | None:
    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(
                User.feishu_open_id == open_id,
                User.is_active.is_(True),
            )
        )
        return user.username if user else None


def _format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "未知"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _format_metrics_inline(progress: dict[str, Any] | None) -> str:
    if not isinstance(progress, dict):
        return ""
    parts: list[str] = []
    final_m = progress.get("final_metrics")
    if isinstance(final_m, dict) and final_m:
        parts.append(" · ".join(f"{k}={v}" for k, v in list(final_m.items())[:5]))
    best_m = progress.get("best_metrics")
    if isinstance(best_m, dict) and best_m:
        best_items = {k: v for k, v in best_m.items() if k != "best_epoch"}
        if best_items:
            parts.append("最佳 " + " · ".join(f"{k}={v}" for k, v in list(best_items.items())[:3]))
    return " | ".join(parts)


_TASK_STATUS_ZH = {
    "running": "运行中",
    "succeeded": "成功",
    "failed": "失败",
    "ignored": "已忽略",
    "restarting": "重启中",
    "action_received": "已处置",
    "cannot_downscale": "无法降参",
    "circuit_broken": "已熔断",
}


STALE_HEARTBEAT_GRACE_SEC = 90.0


def _query_user_status_data(open_id: str) -> dict[str, Any] | None:
    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(
                User.feishu_open_id == open_id,
                User.is_active.is_(True),
            )
        )
        if user is None:
            return None

        recent_tasks = list(
            db.scalars(
                select(Task)
                .where(Task.user_id == user.id)
                .order_by(Task.started_at.desc())
                .limit(12)
            )
        )
        agents = {
            agent.id: agent.agent_name
            for agent in db.scalars(select(Agent).where(Agent.user_id == user.id))
        }
        username = user.username
        user_id = user.id

    mute_ttl = 0
    try:
        mute_ttl = redis_client.get_user_mute_ttl(user_id)
    except RedisError:
        mute_ttl = 0

    now = datetime.now(timezone.utc)
    active_running: list[dict[str, Any]] = []
    stale_running: list[dict[str, Any]] = []
    finished: list[dict[str, Any]] = []

    for task in recent_tasks:
        machine = agents.get(task.agent_id, "unknown")
        if task.status == "running":
            progress = None
            agent_alive = False
            try:
                progress = redis_client.get_task_progress(task.id)
                agent_alive = redis_client.is_agent_alive(task.agent_id)
            except RedisError:
                progress = None
                agent_alive = True  # Redis unavailable -> avoid false stale warning

            elapsed = None
            if isinstance(progress, dict) and isinstance(progress.get("elapsed_sec"), (int, float)):
                elapsed = float(progress["elapsed_sec"])
            elif task.started_at is not None:
                started = task.started_at
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                elapsed = max(0.0, (now - started).total_seconds())

            is_stale = (
                progress is None
                and not agent_alive
                and elapsed is not None
                and elapsed >= STALE_HEARTBEAT_GRACE_SEC
            )
            item = {
                "task_name": task.task_name or task.id[:8],
                "machine": machine,
                "elapsed": elapsed,
                "metrics": _format_metrics_inline(progress),
            }
            if is_stale:
                if len(stale_running) < 3:
                    stale_running.append(item)
            elif len(active_running) < 5:
                active_running.append(item)
        elif len(finished) < 3:
            finished.append(
                {
                    "task_name": task.task_name or task.id[:8],
                    "label": _TASK_STATUS_ZH.get(task.status, task.status),
                    "summary": (task.summary or "").strip()[:60],
                }
            )

    return {
        "username": username,
        "mute_ttl": mute_ttl,
        "running": active_running,
        "stale": stale_running,
        "finished": finished,
    }


def _query_user_status_text(open_id: str) -> str:
    data = _query_user_status_data(open_id)
    if data is None:
        return "尚未绑定，请先发送：bind <你的Token>"

    lines = [f"账号：{data['username']}"]
    if data["mute_ttl"] > 0:
        lines.append(f"免打扰：已开启（剩余约 {_format_duration(data['mute_ttl'])}）")

    if data["running"]:
        lines.append(f"\n【运行中任务（{len(data['running'])}）】")
        for item in data["running"]:
            header = f"• {item['task_name']}（{item['machine']}，已运行 {_format_duration(item['elapsed'])}）"
            if item["metrics"]:
                header += f"\n  进度：{item['metrics']}"
            lines.append(header)
    else:
        lines.append("\n当前无活跃运行中任务。")

    if data["stale"]:
        lines.append(f"\n【疑似心跳失联（{len(data['stale'])}，终端可能已异常退出）】")
        for item in data["stale"]:
            lines.append(
                f"• {item['task_name']}（{item['machine']}，距启动 {_format_duration(item['elapsed'])}）"
            )

    if data["finished"]:
        lines.append("\n【最近结束任务】")
        for item in data["finished"]:
            detail = f" · {item['summary']}" if item["summary"] else ""
            lines.append(f"• [{item['label']}] {item['task_name']}{detail}")
    elif not data["running"] and not data["stale"]:
        lines.append("暂无历史任务记录。")

    return "\n".join(lines)


def build_status_card(open_id: str) -> dict | None:
    data = _query_user_status_data(open_id)
    if data is None:
        return None
    md_parts = [f"**当前账号**：{_escape_md(data['username'])}"]
    if data["mute_ttl"] > 0:
        md_parts.append(f"**免打扰**：已开启（剩余约 {_format_duration(data['mute_ttl'])}）")

    if data["running"]:
        running_lines = [f"**运行中任务（{len(data['running'])}）**"]
        for item in data["running"]:
            line = f"• **{_escape_md(item['task_name'])}**（{_escape_md(item['machine'])} · {_format_duration(item['elapsed'])}）"
            if item["metrics"]:
                line += f"\n  {_escape_md(item['metrics'])}"
            running_lines.append(line)
        md_parts.append("\n".join(running_lines))
    else:
        md_parts.append("**运行中任务**：当前无活跃任务")

    if data["stale"]:
        stale_lines = [f"**疑似心跳失联（{len(data['stale'])}）**"]
        for item in data["stale"]:
            stale_lines.append(
                f"• {_escape_md(item['task_name'])}（{_escape_md(item['machine'])} · 距启动 {_format_duration(item['elapsed'])}，终端可能已中断）"
            )
        md_parts.append("\n".join(stale_lines))

    if data["finished"]:
        fin_lines = ["**最近结束任务**"]
        for item in data["finished"]:
            detail = f" · {_escape_md(item['summary'])}" if item["summary"] else ""
            fin_lines.append(f"• [{_escape_md(item['label'])}] {_escape_md(item['task_name'])}{detail}")
        md_parts.append("\n".join(fin_lines))

    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": "\n\n".join(md_parts)}]
    web_btn = _dashboard_link_button("打开网页任务看板")
    if web_btn is not None:
        elements.append({"tag": "action", "actions": [web_btn]})
    color = "blue" if data["running"] else ("orange" if data["stale"] else "green")
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": color, "title": {"tag": "plain_text", "content": "DevCompanion 任务状态"}},
        "elements": elements,
    }


def _handle_message_event(event: P2ImMessageReceiveV1) -> None:
    header = event.header
    message = event.event.message
    sender = event.event.sender
    if sender is None or message is None:
        return
    if getattr(sender, "sender_type", "user") != "user":
        return

    event_id = getattr(header, "event_id", None) or getattr(message, "message_id", None) or uuid.uuid4().hex
    if not redis_client.try_mark_event_processed(event_id):
        return

    sender_id = getattr(sender, "sender_id", None)
    open_id = getattr(sender_id, "open_id", None) if sender_id else None
    if not open_id:
        return

    text = _extract_message_text(event)
    if not text:
        return

    parts = text.split(maxsplit=1)
    command = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    chat_type = (getattr(message, "chat_type", None) or "").strip().lower()
    if chat_type and chat_type != "p2p":
        if command == "bind":
            send_text_message(
                open_id,
                "安全提示：禁止在群聊中执行 bind 绑定指令。"
                "你的 API Token 可能已在群内暴露，请立即联系管理员轮换 Token，随后在机器人私聊中重新绑定。",
            )
        return

    if command == "bind":
        if not arg:
            reply = "请发送：bind <你的Token>"
        else:
            reply = _bind_user(open_id, arg)
    elif command == "unbind":
        reply = _unbind_user(open_id)
    elif command == "ping":
        username = _query_bound_username(open_id)
        if username:
            reply = f"当前绑定用户：{username}"
        else:
            reply = "尚未绑定，请先发送：bind <你的Token>"
    elif command == "status":
        card = build_status_card(open_id)
        if card is not None and _send_interactive_card(open_id, card):
            return
        reply = _query_user_status_text(open_id)
    elif command == "mute":
        reply = _mute_user(open_id, arg)
    elif command == "unmute":
        reply = _unmute_user(open_id)
    elif command in ("help", "帮助", "?", "？"):
        reply = _help_text()
    else:
        reply = "未知指令。发送 help 查看可用指令，或发送 status 查看当前任务进度。"

    send_text_message(open_id, reply)


def _latest_diagnosis(db: Session, task_id: str) -> dict[str, Any] | None:
    event = db.scalar(
        select(TaskEvent)
        .where(
            TaskEvent.task_id == task_id,
            TaskEvent.event_type == "task_failed",
        )
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    if event and isinstance(event.payload, dict):
        diagnosis = event.payload.get("diagnosis")
        if isinstance(diagnosis, dict):
            return diagnosis
    return None


def check_restart_budget(chain_key: str, max_retries: int | None = None) -> tuple[bool, int]:
    """递增重试计数并判断是否仍在预算内：返回 (是否允许重启, 递增后的计数)。"""
    limit = server_config.MAX_AUTO_RETRIES if max_retries is None else max_retries
    count = redis_client.incr_retry_count(chain_key)
    return count <= limit, count


def _build_processed_hang_card(task: Task, action: str, *, over_budget: bool) -> dict:
    if over_budget:
        title, color = "累计重试预算已用完", "red"
        note = "⚠️ 累计重试预算已用完，已请求客户端中止，请人工排查。"
    elif action == "continue_wait":
        title, color = "已选择继续等待", "grey"
        note = "✅ 已下发继续等待指令，客户端将重置静默计时。"
    else:
        title, color = "已下发强行重启", "blue"
        note = "✅ 已下发强行重启指令，等待客户端清理进程树并重跑。"
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
        "elements": [{
            "tag": "div",
            "text": {"tag": "plain_text", "content": f"{task.task_name or '任务'} ({task.id})\n{note}"},
        }],
    }


def _build_processed_data_card(task: Task, outcome: dict[str, Any], action: str) -> dict:
    if action == "ignore":
        title, color = f"{outcome['title']} · 已忽略", "grey"
        note = "✅ 已忽略本次数据阶段告警。"
    elif action == "resume_download":
        title, color = "已下发继续续传", "blue"
        note = "✅ 已下发继续续传指令，等待原终端校验源与分片并回执。"
    else:
        title, color = "已下发重跑指令", "blue"
        note = "✅ 已下发重跑指令，等待原终端回执。"
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
        "elements": [{
            "tag": "div",
            "text": {
                "tag": "plain_text",
                "content": f"任务 {task.id}\n{data_tasks.describe(outcome)}\n{note}",
            },
        }],
    }


def _handle_hang_action(db, task, incident_id, action):
    incident = active_incident(db, task)
    if not incident or incident.get("data_observation") or incident["incident_id"] != incident_id:
        return _toast_response("任务已离开本次等待窗口", "warning")
    if task_command(db, task.id).get("incident_id") == incident_id:
        return _toast_response("本次告警已处理，请勿重复操作")
    try:
        root_for_task(db, task)
    except ValueError:
        return _toast_response("任务链校验失败", "error")
    now = datetime.now(timezone.utc)
    over_budget = action == "force_restart" and task.retry_count >= server_config.MAX_AUTO_RETRIES
    command = {
        "task_id": task.id,
        "command_id": str(uuid.uuid4()),
        "requested_at": now.isoformat(),
        "expires_at": incident["expires_at"],
        "incident_id": incident_id,
        "action": "abort" if over_budget else action,
    }
    db.add(TaskEvent(
        task_id=task.id, event_type="feishu_card_action", actor="feishu_user",
        payload={"action": action, "command": command},
    ))
    db.commit()
    try:
        redis_client.push_command(task.agent_id, command)
    except RedisError:
        logger.warning("Redis monitor command dispatch failed; command remains in task events")
    card = _build_processed_hang_card(task, action, over_budget=over_budget)
    return _toast_response(
        "累计重试预算已用完，已请求客户端中止" if over_budget else "已发出指令，等待客户端回执",
        "warning" if over_budget else "info",
        card_data=card,
    )


def _handle_data_action(db, task, action, outcome):
    if action not in outcome.get("actions", ()) or outcome.get("waiting_until", 0) <= time.time():
        return _toast_response("此操作不可用或原终端已结束等待", "warning")
    try:
        chain_key = root_for_task(db, task)
    except ValueError:
        return _toast_response("任务链校验失败", "error")
    if action != "ignore" and task.retry_count >= server_config.MAX_AUTO_RETRIES:
        return _toast_response("重试预算已用完，请人工处理", "warning")
    command = {
        "task_id": task.id, "command_id": str(uuid.uuid4()), "action": action, "data_task": True,
        "requested_at": datetime.now(timezone.utc).isoformat(), "expires_at": outcome["waiting_until"],
    }
    if action == "ignore":
        task.status = "ignored"
        enqueue_task_archive(db, task, status_label=f"{outcome['task_type']} | 已忽略",
                             action_text="数据阶段告警已忽略", reason=data_tasks.describe(outcome))
    else:
        task.status = "restarting"
        task.retry_count += 1
        command["retry_count"] = task.retry_count
    db.add(TaskEvent(task_id=task.id, event_type="feishu_card_action", actor="feishu_user",
                     payload={"action": action, "command": command}))
    db.commit()
    try:
        redis_client.push_command(task.agent_id, command)
        if action != "ignore":
            redis_client.set_retry_count(chain_key, task.retry_count)
    except RedisError:
        logger.warning("Redis data command dispatch failed; command remains in task events")
    card = _build_processed_data_card(task, outcome, action)
    return _toast_response(
        "已忽略本次告警" if action == "ignore" else "已提交操作，等待原终端回执",
        card_data=card,
    )


def _handle_card_action(event: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    event_id = getattr(getattr(event, "header", None), "event_id", None)
    if isinstance(event_id, str) and event_id:
        try:
            if redis_client.is_card_event_processed(event_id):
                return _toast_response("该操作已处理，请勿重复操作")
        except RedisError:
            pass
    payload = event.event
    operator = payload.operator if payload else None
    open_id = getattr(operator, "open_id", None)
    action_obj = payload.action if payload else None
    value = action_obj.value if action_obj else None
    if not isinstance(value, dict) or not isinstance(value.get("action"), str) or value["action"] not in ACTIONS:
        return _toast_response("无法识别该卡片操作", "warning")
    task_id = value.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return _toast_response("缺少任务编号", "error")

    action = value["action"]
    with SessionLocal() as db:
        task = db.get(Task, task_id, with_for_update=True)
        if task is None:
            return _toast_response("任务不存在或已删除", "error")
        user = db.get(User, task.user_id)
        if user is None or not user.is_active or not open_id or user.feishu_open_id != open_id:
            return _toast_response("用户未绑定或已停用", "error")
        if value.get("agent_id") and value["agent_id"] != task.agent_id:
            return _toast_response("卡片与任务所属 Agent 不匹配", "error")
        if action in HANG_ACTIONS:
            resp = _handle_hang_action(db, task, value.get("incident_id"), action)
            if isinstance(event_id, str) and event_id and getattr(resp, "card", None) is not None:
                try:
                    redis_client.mark_card_event_processed(event_id)
                except RedisError:
                    pass
            return resp
        if task.status != "failed":
            return _toast_response("该任务已处理，请勿重复操作")
        data_outcome = latest_payload(db, task.id, "data_outcome")
        if data_outcome:
            resp = _handle_data_action(db, task, action, data_outcome)
            if isinstance(event_id, str) and event_id and getattr(resp, "card", None) is not None:
                try:
                    redis_client.mark_card_event_processed(event_id)
                except RedisError:
                    pass
            return resp
        if action in data_tasks.DATA_ACTIONS or latest_payload(
            db, task.id, "task_started"
        ).get("task_type", "train") != "train":
            return _toast_response("任务类型与卡片操作不匹配", "warning")
        if (task.summary or "").startswith(("恢复未进展", "进程树清理未确认")):
            return _toast_response("该任务已转人工，请勿重复操作")

        try:
            chain_key = root_for_task(db, task)
        except ValueError:
            return _toast_response("任务链校验失败", "error")
        diagnosis = _latest_diagnosis(db, task.id)
        agent = db.get(Agent, task.agent_id)
        now = datetime.now(timezone.utc)
        command = {
            "task_id": task.id,
            "command_id": str(uuid.uuid4()),
            "requested_at": now.isoformat(),
            "expires_at": now.timestamp() + COMMAND_TTL_SEC,
            "action": action,
        }
        limit = server_config.MAX_AUTO_RETRIES
        new_count = None
        target = None
        event_type = "feishu_card_action"
        toast_type = "info"

        if action == "ignore":
            task.status = "ignored"
            mode = "ignore"
            toast = "已忽略本次告警"
            is_hang = (task.summary or "").startswith("[PROCESS_HANG]")
            enqueue_task_archive(
                db, task, status_label="假死终止" if is_hang else "已忽略",
                action_text="用户忽略假死告警" if is_hang else "用户忽略告警",
                diagnosis=diagnosis,
            )
        else:
            current = _parse_batch_size(task.args or "")
            target = _infer_target_batch_size(task.args or "", value.get("target_batch_size"))
            if current is None or current <= 1 or target is None:
                return _toast_response("当前参数缺少有效的 --batch-size，无法自动降参重跑", "warning")
            if target >= current:
                target = max(1, current // 2)

            new_count = task.retry_count + 1
            if new_count > limit:
                task.status = "circuit_broken"
                event_type = "circuit_breaker_triggered"
                command.update(action="abort", reason="circuit_broken")
                mode = "circuit"
                toast = f"已达到重试上限（{limit} 次），已发送中止指令"
                toast_type = "warning"
                enqueue_task_archive(
                    db, task, status_label="已熔断", action_text="停止重试-转人工处理",
                    diagnosis=diagnosis,
                )
            else:
                task.status = "restarting"
                task.retry_count = new_count
                command.update(target_batch_size=target, retry_count=new_count)
                mode = "restart"
                toast = f"已下发降参重跑指令（BS -> {target}，第 {new_count}/{limit} 次）"

        db.add(TaskEvent(
            task_id=task.id,
            event_type=event_type,
            actor="feishu_user",
            payload={
                "action": action,
                "command": command,
                "operator_open_id": open_id,
                "requested_at": command["requested_at"],
                "retry_count": new_count,
                "max_retries": limit,
            },
        ))
        db.commit()
        if isinstance(event_id, str) and event_id:
            try:
                redis_client.mark_card_event_processed(event_id)
            except RedisError:
                pass
        try:
            redis_client.push_command(task.agent_id, command)
            if new_count is not None:
                redis_client.set_retry_count(chain_key, new_count)
        except RedisError:
            logger.warning("Redis command dispatch failed; command remains in task events")
        card = _build_processed_card(
            task, user, agent, diagnosis, mode=mode, retry_count=task.retry_count,
            max_retries=limit, target_batch_size=target, new_count=new_count,
        )
        return _toast_response(toast, toast_type, card_data=card)


def handle_message_event(event: P2ImMessageReceiveV1) -> None:
    try:
        _handle_message_event(event)
    except Exception as exc:  # noqa: BLE001
        logger.warning("处理飞书消息事件失败: %s", type(exc).__name__)


def handle_card_action(event: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    try:
        return _handle_card_action(event)
    except Exception as exc:  # noqa: BLE001
        logger.warning("处理飞书卡片回调失败: %s", type(exc).__name__)
        return _toast_response("处理失败，请稍后重试", "error")


def build_event_handler() -> EventDispatcherHandler:
    return (
        EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(handle_message_event)
        .register_p2_card_action_trigger(handle_card_action)
        .build()
    )
