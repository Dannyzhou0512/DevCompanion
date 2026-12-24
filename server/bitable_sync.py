# -*- coding: utf-8 -*-
"""飞书多维表格归档及 Outbox 投递。"""

import logging
import threading
from datetime import datetime
from typing import Any

import lark_oapi as lark
from lark_oapi.api.bitable.v1 import AppTableRecord, CreateAppTableRecordRequest
from sqlalchemy.orm import Session

from server import config as server_config
from server.config import (
    BITABLE_APP_TOKEN,
    BITABLE_EXPERIMENT_COLUMNS,
    BITABLE_TABLE_ID,
    FEISHU_APP_ID,
    FEISHU_APP_SECRET,
)
from server.experiment_results import HYPERPARAMETERS, METRICS
from server.models import Agent, BitableOutbox, Task, User
from server.sanitizer import sanitize_text

BITABLE_REQUEST_TIMEOUT_SEC = 10.0

logger = logging.getLogger(__name__)

_CLIENT_LOCK = threading.Lock()
_CACHED_CLIENT_KEY: tuple[str, str] | None = None
_CACHED_CLIENT: lark.Client | None = None

STATUS_LABELS = {
    "succeeded": "成功",
    "failed": "失败",
    "ignored": "已忽略",
    "restarting": "重启中",
    "action_received": "已处置",
    "cannot_downscale": "无法降参",
    "circuit_broken": "已熔断",
    "hang": "假死终止",
    "running": "运行中",
}

DEFAULT_ACTIONS = {
    "succeeded": "自动归档",
    "failed": "待人工确认",
    "ignored": "已忽略",
    "restarting": "待客户端执行降参重启",
    "action_received": "客户端已回执",
    "cannot_downscale": "无法降参-需人工介入",
    "circuit_broken": "熔断-需人工介入",
    "running": "运行中",
}


def _is_configured(value: str) -> bool:
    return bool(value) and "请填写" not in value


def _build_client() -> lark.Client:
    global _CACHED_CLIENT, _CACHED_CLIENT_KEY
    app_id = server_config.FEISHU_APP_ID or FEISHU_APP_ID
    app_secret = server_config.FEISHU_APP_SECRET or FEISHU_APP_SECRET
    app_token = server_config.BITABLE_APP_TOKEN or BITABLE_APP_TOKEN
    table_id = server_config.BITABLE_TABLE_ID or BITABLE_TABLE_ID
    if not _is_configured(app_id) or not _is_configured(app_secret):
        raise RuntimeError("飞书应用凭证未配置或仍为占位符")
    if not _is_configured(app_token) or not _is_configured(table_id):
        raise RuntimeError("多维表格 Token/Table ID 未配置或仍为占位符")
    key = (app_id, app_secret)
    with _CLIENT_LOCK:
        if _CACHED_CLIENT is not None and _CACHED_CLIENT_KEY == key:
            return _CACHED_CLIENT
        client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .timeout(BITABLE_REQUEST_TIMEOUT_SEC)
            .log_level(lark.LogLevel.ERROR)
            .build()
        )
        _CACHED_CLIENT = client
        _CACHED_CLIENT_KEY = key
        return client


def _build_reason(
    task: Task,
    *,
    reason: str | None,
    diagnosis: dict[str, Any] | None,
) -> str:
    parts: list[str] = []
    if diagnosis:
        error_type = diagnosis.get("error_type") or "UNKNOWN"
        root_cause = diagnosis.get("root_cause") or ""
        source = diagnosis.get("source") or "rule_fallback"
        parts.append(f"诊断={error_type}")
        if root_cause:
            parts.append(f"根因={root_cause}")
        parts.append(f"source={source}")

    extra = reason or task.summary
    if extra:
        parts.append(extra)
    elif task.tail_logs:
        lines = [line.strip() for line in task.tail_logs.splitlines() if line.strip()]
        if lines:
            parts.append(lines[-1])
    if not parts and task.exit_code is not None:
        parts.append(f"exit_code={task.exit_code}")

    text = sanitize_text(" | ".join(parts))
    if len(text) > 800:
        text = text[-800:]
    return text


def _build_fields(
    task: Task,
    user: User | None,
    agent: Agent | None,
    *,
    status_label: str | None = None,
    action_text: str | None = None,
    reason: str | None = None,
    diagnosis: dict[str, Any] | None = None,
) -> dict[str, Any]:
    username = user.username if user else "unknown"
    agent_name = agent.agent_name if agent else "unknown"

    base_reason = _build_reason(task, reason=reason, diagnosis=diagnosis)
    label = status_label or STATUS_LABELS.get(task.status, task.status)
    action = action_text or DEFAULT_ACTIONS.get(task.status, "待处理")

    return {
        "时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "任务名": task.task_name or task.id,
        "结局状态": label,
        "启动参数": sanitize_text(task.args or task.command or "")[:500],
        "Git版本": task.git_commit or "unknown",
        "核心指标与原因": f"{username} / {agent_name} | {base_reason}"[:1000],
        "处置动作": sanitize_text(action)[:500],
    }


EXPERIMENT_COLUMNS = {
    "final_metrics": {key: f"final_{key}" for key in (*METRICS, "epoch")},
    "best_metrics": {key: f"best_{key}" if key != "best_epoch" else key
                     for key in (*METRICS, "best_epoch")},
    "hyperparameters": {key: key for key in HYPERPARAMETERS},
}
EXPERIMENT_FIELD_NAMES = {name for columns in EXPERIMENT_COLUMNS.values() for name in columns.values()}


def push_fields_to_bitable(fields: dict[str, Any], *, client_token: str) -> tuple[bool, str | None]:
    """使用稳定的幂等令牌发送 Outbox 归档。

    返回 (是否成功, 失败原因)。任何异常均被捕获为失败原因，不向调用方抛出。
    """
    try:
        if not isinstance(fields, dict) or not fields:
            return False, "fields_json 为空或格式非法"
        client = _build_client()
        safe_fields = {key: sanitize_text(value) if isinstance(value, str) else value
                       for key, value in fields.items()
                       if BITABLE_EXPERIMENT_COLUMNS or key not in EXPERIMENT_FIELD_NAMES}
        record = AppTableRecord.builder().fields(safe_fields).build()
        request = (
            CreateAppTableRecordRequest.builder()
            .app_token(BITABLE_APP_TOKEN)
            .table_id(BITABLE_TABLE_ID)
            .client_token(client_token)
            .request_body(record)
            .build()
        )
        response = client.bitable.v1.app_table_record.create(request)
        if not response.success():
            return (
                False,
                sanitize_text(f"code={response.code}, msg={response.msg}, log_id={response.get_log_id()}"),
            )
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, sanitize_text(str(exc)[:4096])[:2000]


def enqueue_task_archive(
    db: Session,
    task: Task,
    *,
    status_label: str | None = None,
    action_text: str | None = None,
    reason: str | None = None,
    diagnosis: dict[str, Any] | None = None,
    experiment: dict | None = None,
) -> None:
    """Stage the archive in the same transaction as the task event."""
    fields = _build_fields(
        task,
        db.get(User, task.user_id),
        db.get(Agent, task.agent_id),
        status_label=status_label,
        action_text=action_text,
        reason=reason,
        diagnosis=diagnosis,
    )
    if BITABLE_EXPERIMENT_COLUMNS and experiment:
        for section, columns in EXPERIMENT_COLUMNS.items():
            values = experiment.get(section, {})
            fields.update({column: values[key] for key, column in columns.items() if key in values})
    db.add(BitableOutbox(
        task_id=task.id,
        fields_json={key: sanitize_text(value) if isinstance(value, str) else value
                     for key, value in fields.items()},
        status="pending",
        attempts=0,
    ))
