# -*- coding: utf-8 -*-
"""飞书机器人能力：发消息/发卡片、消息事件处理、卡片回调、原地刷新与重试熔断。"""

import hashlib
import html
import json
import logging
import re
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)
from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
from sqlalchemy import select
from sqlalchemy.orm import Session

from server import config as server_config
from server.bitable_sync import sync_task_to_bitable
from server.db import SessionLocal
from server.models import Agent, Task, TaskEvent, User
from server.redis_client import redis_client

logger = logging.getLogger(__name__)

ACTIONS = ("restart_lower_bs", "ignore")
BLOCKED_STATUSES = {"ignored", "circuit_broken", "succeeded", "action_received", "restarting"}
MAX_TAIL_LOG_CHARS = 1200

_BATCH_SIZE_EQ_RE = re.compile(r"--batch-size=(\d+)")
_BATCH_SIZE_SPACE_RE = re.compile(r"--batch-size\s+(\d+)")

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
    if not _is_configured(server_config.FEISHU_APP_ID) or not _is_configured(
        server_config.FEISHU_APP_SECRET
    ):
        raise RuntimeError("飞书应用凭证未配置或仍为占位符")
    return (
        lark.Client.builder()
        .app_id(server_config.FEISHU_APP_ID)
        .app_secret(server_config.FEISHU_APP_SECRET)
        .log_level(lark.LogLevel.ERROR)
        .build()
    )


def send_text_message(open_id: str, text: str) -> bool:
    """向单聊用户发送纯文本消息。"""
    try:
        client = _build_client()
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
        response = client.im.v1.message.create(request)
        if not response.success():
            logger.warning(
                "发送文本消息失败 code=%s msg=%s log_id=%s",
                response.code,
                response.msg,
                response.get_log_id(),
            )
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("发送文本消息异常: %s", type(exc).__name__)
        return False


def _parse_batch_size(args_text: str) -> int | None:
    if not args_text:
        return None
    match = _BATCH_SIZE_EQ_RE.search(args_text) or _BATCH_SIZE_SPACE_RE.search(args_text)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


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
        log_text = "..." + log_text[-MAX_TAIL_LOG_CHARS:]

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
    logs_md = f"**最近 15 行日志摘要**：\n```\n{_escape_md(ctx['log_text'])}\n```"
    return [
        {"tag": "markdown", "content": info_md},
        {"tag": "markdown", "content": logs_md},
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
            note = "命令中未检测到 --batch-size，无法自动降参，请人工排查。"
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
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": header_template,
            "title": {"tag": "plain_text", "content": header_title},
        },
        "elements": elements,
    }


def send_failure_card(
    open_id: str,
    task: Task,
    user: User,
    agent: Agent | None,
    diagnosis: dict[str, Any] | None = None,
    retry_count: int | None = None,
    max_retries: int | None = None,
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
        content = json.dumps(card, ensure_ascii=False)
        client = _build_client()
        request = (
            CreateMessageRequest.builder()
            .receive_id_type("open_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(open_id)
                .msg_type("interactive")
                .content(content)
                .build()
            )
            .build()
        )
        response = client.im.v1.message.create(request)
        if not response.success():
            logger.warning(
                "发送失败卡片失败 code=%s msg=%s log_id=%s",
                response.code,
                response.msg,
                response.get_log_id(),
            )
            return False
        return True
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

        user.feishu_open_id = open_id
        try:
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            logger.warning("bind commit failed: %s", type(exc).__name__)
            return "绑定失败：该飞书账号可能已被其他用户绑定，请稍后重试。"
        return f"绑定成功：{user.username}，后续任务告警将推送到此飞书账号。"


def _query_bound_username(open_id: str) -> str | None:
    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(
                User.feishu_open_id == open_id,
                User.is_active.is_(True),
            )
        )
        return user.username if user else None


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

    reply: str
    parts = text.split(maxsplit=1)
    command = parts[0].lower()
    if command == "bind":
        token = parts[1].strip() if len(parts) > 1 else ""
        if not token:
            reply = "请发送：bind <你的Token>"
        else:
            reply = _bind_user(open_id, token)
    elif command == "ping":
        username = _query_bound_username(open_id)
        if username:
            reply = f"当前绑定用户：{username}"
        else:
            reply = "尚未绑定，请先发送：bind <你的Token>"
    else:
        reply = "未知指令。发送 ping 查看绑定状态，或发送 bind <你的Token> 绑定飞书账号。"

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


def _resolve_chain_key(db: Session, task: Task) -> str:
    event = db.scalar(
        select(TaskEvent)
        .where(
            TaskEvent.task_id == task.id,
            TaskEvent.event_type == "task_started",
        )
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    if event and isinstance(event.payload, dict):
        root_task_id = event.payload.get("root_task_id")
        if root_task_id:
            return str(root_task_id)
    return task.id


def _archive_task_async(
    task_id: str,
    action_text: str,
    status_label: str,
    diagnosis: dict[str, Any] | None = None,
) -> None:
    def worker() -> None:
        db = SessionLocal()
        try:
            task = db.get(Task, task_id)
            if task is not None:
                diag = diagnosis if diagnosis is not None else _latest_diagnosis(db, task_id)
                sync_task_to_bitable(
                    db,
                    task,
                    action_text=action_text,
                    status_label=status_label,
                    reason=task.summary or None,
                    diagnosis=diag,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("异步归档任务失败 task=%s err=%s", task_id, type(exc).__name__)
        finally:
            db.close()

    threading.Thread(target=worker, daemon=True, name=f"archive-{task_id[:8]}").start()


def check_restart_budget(chain_key: str, max_retries: int | None = None) -> tuple[bool, int]:
    """递增重试计数并判断是否仍在预算内：返回 (是否允许重启, 递增后的计数)。"""
    limit = server_config.MAX_AUTO_RETRIES if max_retries is None else max_retries
    count = redis_client.incr_retry_count(chain_key)
    return count <= limit, count


def _handle_card_action(event: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    header = event.header
    payload = event.event
    event_id = getattr(header, "event_id", None) or getattr(event, "token", None) or uuid.uuid4().hex

    if not redis_client.try_mark_event_processed(event_id):
        return _toast_response("已处理，请勿重复点击")

    operator = payload.operator if payload else None
    open_id = getattr(operator, "open_id", None) if operator else None
    action_obj = payload.action if payload else None
    value = (action_obj.value if action_obj else None) or {}
    if not isinstance(value, dict):
        value = {}

    task_id = str(value.get("task_id") or "")
    action = str(value.get("action") or "")
    payload_agent_id = str(value.get("agent_id") or "")

    if action not in ACTIONS:
        return _toast_response("未知操作，已忽略", "warning")
    if not task_id:
        return _toast_response("任务信息缺失", "error")

    archive_args: tuple[str, str, str, dict[str, Any] | None] | None = None
    toast_text = ""
    toast_type = "info"
    response_card: dict[str, Any] | None = None

    with SessionLocal() as db:
        # 行锁串行化同一任务的并发点击，避免新 event_id 绕过幂等造成重复推送
        task = db.get(Task, task_id, with_for_update=True)
        if task is None:
            return _toast_response("任务不存在或已失效", "error")

        user = db.get(User, task.user_id)
        if user is None or not user.feishu_open_id or user.feishu_open_id != open_id:
            return _toast_response("无权操作他人任务", "error")

        if payload_agent_id and payload_agent_id != task.agent_id:
            return _toast_response("任务信息不匹配，已拒绝操作", "error")

        if task.status in BLOCKED_STATUSES:
            return _toast_response("该任务已处理，请勿重复操作")

        chain_key = _resolve_chain_key(db, task)
        diagnosis = _latest_diagnosis(db, task.id)
        agent = db.get(Agent, task.agent_id)
        requested_at = datetime.now(timezone.utc).isoformat()
        limit = server_config.MAX_AUTO_RETRIES

        if action == "ignore":
            hang_task = (task.summary or "").startswith("[PROCESS_HANG]")
            task.status = "ignored"
            # 立即通知客户端停止等待并上报 action_result 后退出
            redis_client.push_command(
                task.agent_id,
                {
                    "task_id": task.id,
                    "action": "ignore",
                    "requested_at": requested_at,
                },
            )
            db.add(
                TaskEvent(
                    task_id=task.id,
                    event_type="feishu_card_action",
                    actor="feishu_user",
                    payload={
                        "action": action,
                        "operator_open_id": open_id,
                        "requested_at": requested_at,
                    },
                )
            )
            db.commit()
            response_card = _build_processed_card(
                task,
                user,
                agent,
                diagnosis,
                mode="ignore",
                retry_count=task.retry_count,
                max_retries=limit,
            )
            if hang_task:
                archive_args = (
                    task.id,
                    "已忽略（假死任务人工已阅）",
                    "假死终止",
                    diagnosis,
                )
            else:
                archive_args = (
                    task.id,
                    "已忽略（飞书指令）",
                    "已忽略",
                    diagnosis,
                )
            toast_text = "已忽略该任务"
        else:
            target_batch_size = _infer_target_batch_size(task.args or "", value.get("target_batch_size"))
            if target_batch_size is None:
                return _toast_response("未检测到可降低的 --batch-size，无法自动降参，请人工排查", "warning")

            allowed, new_count = check_restart_budget(chain_key, limit)
            if not allowed:
                task.status = "circuit_broken"
                # 熔断后主动通知客户端终止等待并退出
                redis_client.push_command(
                    task.agent_id,
                    {
                        "task_id": task.id,
                        "action": "abort",
                        "reason": "circuit_broken",
                        "requested_at": requested_at,
                    },
                )
                db.add(
                    TaskEvent(
                        task_id=task.id,
                        event_type="circuit_breaker_triggered",
                        actor="feishu_user",
                        payload={
                            "action": action,
                            "retry_count": new_count,
                            "max_retries": limit,
                            "operator_open_id": open_id,
                            "requested_at": requested_at,
                        },
                    )
                )
                db.commit()
                response_card = _build_processed_card(
                    task,
                    user,
                    agent,
                    diagnosis,
                    mode="circuit",
                    retry_count=task.retry_count,
                    max_retries=limit,
                    target_batch_size=target_batch_size,
                    new_count=new_count,
                )
                archive_args = (
                    task.id,
                    "已熔断-人工介入",
                    "已熔断",
                    diagnosis,
                )
                toast_text = f"已达最大自动重试次数（{limit}次），已触发熔断请人工排查"
                toast_type = "warning"
            else:
                redis_client.push_command(
                    task.agent_id,
                    {
                        "task_id": task.id,
                        "action": "restart_lower_bs",
                        "target_batch_size": target_batch_size,
                        "retry_count": new_count,
                        "requested_at": requested_at,
                    },
                )
                db.add(
                    TaskEvent(
                        task_id=task.id,
                        event_type="feishu_card_action",
                        actor="feishu_user",
                        payload={
                            "action": action,
                            "target_batch_size": target_batch_size,
                            "retry_count": new_count,
                            "max_retries": limit,
                            "operator_open_id": open_id,
                            "requested_at": requested_at,
                        },
                    )
                )
                task.status = "restarting"
                task.retry_count = new_count
                db.commit()
                response_card = _build_processed_card(
                    task,
                    user,
                    agent,
                    diagnosis,
                    mode="restart",
                    retry_count=new_count,
                    max_retries=limit,
                    target_batch_size=target_batch_size,
                    new_count=new_count,
                )
                toast_text = f"正在下发降参重启指令（BS -> {target_batch_size}，重试 {new_count}/{limit}）"

    if archive_args is not None:
        _archive_task_async(archive_args[0], archive_args[1], archive_args[2], archive_args[3])

    return _toast_response(toast_text, toast_type, card_data=response_card)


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
