# -*- coding: utf-8 -*-
"""飞书多维表格写入：成功直写，失败登记 bitable_outbox，绝不影响主请求。"""

import logging
from datetime import datetime, timezone

import lark_oapi as lark
from lark_oapi.api.bitable.v1 import AppTableRecord, CreateAppTableRecordRequest
from sqlalchemy.orm import Session

from server.config import (
    BITABLE_APP_TOKEN,
    BITABLE_TABLE_ID,
    FEISHU_APP_ID,
    FEISHU_APP_SECRET,
)
from server.models import Agent, BitableOutbox, Task, User, utcnow

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    "succeeded": "成功",
    "failed": "失败",
    "ignored": "已忽略",
    "restarting": "重启中",
    "action_received": "已处置",
    "running": "运行中",
}

DEFAULT_ACTIONS = {
    "succeeded": "自动归档",
    "failed": "待人工确认",
    "ignored": "已忽略",
    "restarting": "待客户端执行降参重启",
    "action_received": "客户端已回执",
}


def _is_configured(value: str) -> bool:
    return bool(value) and "请填写" not in value


def _build_client() -> lark.Client:
    if not _is_configured(FEISHU_APP_ID) or not _is_configured(FEISHU_APP_SECRET):
        raise RuntimeError("飞书应用凭证未配置或仍为占位符")
    if not _is_configured(BITABLE_APP_TOKEN) or not _is_configured(BITABLE_TABLE_ID):
        raise RuntimeError("多维表格 Token/Table ID 未配置或仍为占位符")
    return (
        lark.Client.builder()
        .app_id(FEISHU_APP_ID)
        .app_secret(FEISHU_APP_SECRET)
        .log_level(lark.LogLevel.ERROR)
        .build()
    )


def _build_fields(
    task: Task,
    user: User | None,
    agent: Agent | None,
    *,
    status_label: str | None = None,
    action_text: str | None = None,
    reason: str | None = None,
) -> dict[str, str]:
    username = user.username if user else "unknown"
    agent_name = agent.agent_name if agent else "unknown"
    hostname = agent.hostname if agent else ""

    base_reason = reason
    if not base_reason:
        if task.summary:
            base_reason = task.summary
        elif task.tail_logs:
            lines = [line.strip() for line in task.tail_logs.splitlines() if line.strip()]
            base_reason = lines[-1] if lines else ""
        if not base_reason:
            base_reason = f"exit_code={task.exit_code}" if task.exit_code is not None else ""
    if len(base_reason) > 800:
        base_reason = base_reason[-800:]

    label = status_label or STATUS_LABELS.get(task.status, task.status)
    action = action_text or DEFAULT_ACTIONS.get(task.status, "待处理")

    return {
        "时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "任务名": task.task_name or task.id,
        "结局状态": label,
        "启动参数": (task.args or task.command or "")[:500],
        "Git版本": task.git_commit or "unknown",
        "核心指标与原因": f"{username} / {agent_name} | {base_reason}"[:1000],
        "处置动作": action[:500],
    }


def sync_task_to_bitable(
    db: Session,
    task: Task,
    *,
    status_label: str | None = None,
    action_text: str | None = None,
    reason: str | None = None,
) -> bool:
    """写入一条多维表格记录；任何异常均被捕获并登记到 bitable_outbox。"""
    task_id = task.id

    try:
        user = db.get(User, task.user_id)
        agent = db.get(Agent, task.agent_id)
        fields = _build_fields(
            task,
            user,
            agent,
            status_label=status_label,
            action_text=action_text,
            reason=reason,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("构建多维表格字段失败 task=%s err=%s", task_id, type(exc).__name__)
        return False

    try:
        client = _build_client()
        record = AppTableRecord.builder().fields(fields).build()
        request = (
            CreateAppTableRecordRequest.builder()
            .app_token(BITABLE_APP_TOKEN)
            .table_id(BITABLE_TABLE_ID)
            .request_body(record)
            .build()
        )
        response = client.bitable.v1.app_table_record.create(request)
        if not response.success():
            raise RuntimeError(
                f"code={response.code}, msg={response.msg}, log_id={response.get_log_id()}"
            )

        db.add(
            BitableOutbox(
                task_id=task_id,
                fields_json=fields,
                status="sent",
                attempts=1,
                sent_at=utcnow(),
            )
        )
        db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        error_text = f"{type(exc).__name__}: {exc}"[:2000]
        logger.warning("多维表格写入失败 task=%s err=%s", task_id, error_text)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            db.add(
                BitableOutbox(
                    task_id=task_id,
                    fields_json=fields,
                    status="pending",
                    attempts=1,
                    last_error=error_text,
                )
            )
            db.commit()
        except Exception as outbox_exc:  # noqa: BLE001
            logger.warning(
                "登记 bitable_outbox 失败 task=%s err=%s", task_id, type(outbox_exc).__name__
            )
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        return False


def utcnow_utc() -> datetime:
    return datetime.now(timezone.utc)
