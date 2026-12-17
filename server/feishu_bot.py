# -*- coding: utf-8 -*-
"""飞书机器人能力：发消息/发卡片、消息事件处理、卡片回调处理。"""

import hashlib
import json
import logging
import threading
import uuid
from datetime import datetime, timezone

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

from server.bitable_sync import sync_task_to_bitable
from server.config import FEISHU_APP_ID, FEISHU_APP_SECRET
from server.db import SessionLocal
from server.models import Agent, Task, TaskEvent, User
from server.redis_client import redis_client

logger = logging.getLogger(__name__)

ACTIONS = ("restart_lower_bs", "ignore")
MAX_TAIL_LOG_CHARS = 1200


def _is_configured(value: str) -> bool:
    return bool(value) and "请填写" not in value


def _build_client() -> lark.Client:
    if not _is_configured(FEISHU_APP_ID) or not _is_configured(FEISHU_APP_SECRET):
        raise RuntimeError("飞书应用凭证未配置或仍为占位符")
    return (
        lark.Client.builder()
        .app_id(FEISHU_APP_ID)
        .app_secret(FEISHU_APP_SECRET)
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


def build_failure_card(task: Task, user: User, agent: Agent | None) -> dict:
    username = user.username if user else "unknown"
    agent_label = agent.agent_name if agent else "unknown"
    hostname = agent.hostname if agent else ""
    exit_code = task.exit_code if task.exit_code is not None else "unknown"

    lines = (task.tail_logs or "").splitlines()[-15:]
    log_text = "\n".join(lines).strip() or "(无日志输出)"
    if len(log_text) > MAX_TAIL_LOG_CHARS:
        log_text = "..." + log_text[-MAX_TAIL_LOG_CHARS:]

    body = (
        f"**任务名**：{task.task_name or task.id}\n"
        f"**用户/机器**：{username} / {agent_label}"
        + (f" ({hostname})" if hostname else "")
        + "\n"
        f"**退出码**：{exit_code}\n"
        f"**最近 15 行日志摘要**：\n```\n{log_text}\n```"
    )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "red",
            "title": {"tag": "plain_text", "content": "任务失败告警"},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": body}},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "模拟降参重启"},
                        "type": "primary",
                        "value": {
                            "task_id": task.id,
                            "agent_id": task.agent_id,
                            "action": "restart_lower_bs",
                        },
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "忽略"},
                        "type": "default",
                        "value": {
                            "task_id": task.id,
                            "agent_id": task.agent_id,
                            "action": "ignore",
                        },
                    },
                ],
            },
        ],
    }


def send_failure_card(open_id: str, task: Task, user: User, agent: Agent | None) -> bool:
    """向单聊用户发送失败告警交互卡片。"""
    try:
        card = build_failure_card(task, user, agent)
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


def _toast_response(content: str, toast_type: str = "info") -> P2CardActionTriggerResponse:
    return P2CardActionTriggerResponse({"toast": {"type": toast_type, "content": content}})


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


def _archive_task_async(task_id: str, action_text: str, status_label: str) -> None:
    def worker() -> None:
        db = SessionLocal()
        try:
            task = db.get(Task, task_id)
            if task is not None:
                sync_task_to_bitable(
                    db,
                    task,
                    action_text=action_text,
                    status_label=status_label,
                    reason=task.summary or None,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("异步归档任务失败 task=%s err=%s", task_id, type(exc).__name__)
        finally:
            db.close()

    threading.Thread(target=worker, daemon=True, name=f"archive-{task_id[:8]}").start()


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

    archive_args: tuple[str, str] | None = None
    target_agent_id = ""
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        if task is None:
            return _toast_response("任务不存在或已失效", "error")

        user = db.get(User, task.user_id)
        if user is None or not user.feishu_open_id or user.feishu_open_id != open_id:
            return _toast_response("无权操作他人任务", "error")

        if payload_agent_id and payload_agent_id != task.agent_id:
            return _toast_response("任务信息不匹配，已拒绝操作", "error")

        target_agent_id = task.agent_id
        requested_at = datetime.now(timezone.utc).isoformat()
        redis_client.push_command(
            target_agent_id,
            {"task_id": task.id, "action": action, "requested_at": requested_at},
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

        if action == "ignore":
            task.status = "ignored"
            archive_args = (task.id, "已忽略")
            toast_text = "已忽略该任务"
        else:
            task.status = "restarting"
            toast_text = "已下发降参重启指令，等待客户端执行"

        db.commit()

    if archive_args is not None:
        _archive_task_async(archive_args[0], "已忽略（飞书指令）", archive_args[1])

    return _toast_response(toast_text)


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
