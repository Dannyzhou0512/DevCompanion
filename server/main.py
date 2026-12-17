# -*- coding: utf-8 -*-
"""FastAPI 中心网关：健康检查、Agent/任务 API、智能诊断与飞书告警联动。"""

import re
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from server import config as server_config
from server.auth import get_current_user
from server.bitable_sync import sync_task_to_bitable
from server.db import engine, get_db
from server.diagnoser import diagnose_failure
from server.feishu_bot import send_failure_card
from server.models import Agent, Task, TaskEvent, User, utcnow
from server.redis_client import redis_client

app = FastAPI(title="DevCompanion Server", version="0.4.0")

_SANITIZE_RULES: list[tuple[re.Pattern[str], Any]] = [
    (
        re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss|amqp)://[^\s'\"<>]+", re.I),
        lambda m: m.group(0).split("://", 1)[0] + "://[REDACTED]",
    ),
    (
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}"),
        lambda m: "Bearer [REDACTED]",
    ),
    (
        re.compile(r"(?i)\bAuthorization\s*[:=]\s*[^\r\n]+"),
        lambda m: "Authorization: [REDACTED]",
    ),
    (
        re.compile(
            r"(?i)(\b(?:api[_-]?key|apikey|secret|app[_-]?secret|password|passwd|token|access[_-]?key)\b\s*[:=]\s*)"
            r"([^\s,;\"']+)"
        ),
        lambda m: m.group(1) + "[REDACTED]",
    ),
    (
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        lambda m: "AKIA***REDACTED***",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{12,}"),
        lambda m: m.group(0)[:3] + "***REDACTED***",
    ),
    (
        re.compile(
            r"\b(?:(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
            r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?::\d{2,5})?\b"
        ),
        lambda m: "[REDACTED]",
    ),
]


def _light_sanitize(value: str | None) -> str:
    """服务端兜底脱敏，防止旧版/异常客户端绕过本地脱敏。"""
    result = value or ""
    for pattern, repl in _SANITIZE_RULES:
        result = pattern.sub(repl, result)
    return result


class AgentRegisterIn(BaseModel):
    agent_name: str = Field(min_length=1, max_length=128)
    hostname: str = Field(default="", max_length=255)


class TaskStartIn(BaseModel):
    agent_id: str
    task_name: str = Field(default="", max_length=255)
    command: str = ""
    args: str = ""
    git_commit: str = Field(default="", max_length=64)
    failure_type: str | None = None
    retry_count: int = 0
    root_task_id: str | None = None
    parent_task_id: str | None = None


class TaskFinishIn(BaseModel):
    exit_code: int
    tail_logs: str = ""
    duration_sec: float | None = None
    git_commit: str | None = None
    failure_type: str | None = None
    retry_count: int | None = None
    root_task_id: str | None = None
    parent_task_id: str | None = None


class ActionResultIn(BaseModel):
    action: str
    status: str | None = None
    detail: str | None = None
    requested_at: str | None = None


def _get_owned_agent(db: Session, agent_id: str, user: User) -> Agent:
    agent = db.get(Agent, agent_id)
    if agent is None or agent.user_id != user.id:
        raise HTTPException(status_code=404, detail="agent 不存在或无权访问")
    return agent


def _get_owned_task(db: Session, task_id: str, user: User) -> Task:
    task = db.get(Task, task_id)
    if task is None or task.user_id != user.id:
        raise HTTPException(status_code=404, detail="任务不存在或无权访问")
    return task


def _resolve_root_task_id(db: Session, task: Task, provided: str | None = None) -> str:
    if provided:
        return provided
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
        root = event.payload.get("root_task_id")
        if root:
            return str(root)
    return task.id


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


@app.get("/health")
def health():
    postgres_status = "ok"
    redis_status = "ok"

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        postgres_status = f"error: {type(exc).__name__}"

    try:
        if not redis_client.client.ping():
            redis_status = "error: no pong"
    except Exception as exc:  # noqa: BLE001
        redis_status = f"error: {type(exc).__name__}"

    ok = postgres_status == "ok" and redis_status == "ok"
    return JSONResponse(
        status_code=200 if ok else 503,
        content={
            "status": "ok" if ok else "degraded",
            "postgres": postgres_status,
            "redis": redis_status,
        },
    )


@app.post("/api/v1/agents/register")
def register_agent(
    body: AgentRegisterIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    hostname = body.hostname or ""
    agent = db.scalar(
        select(Agent).where(
            Agent.user_id == current_user.id,
            Agent.agent_name == body.agent_name,
            Agent.hostname == hostname,
        )
    )
    now = utcnow()
    if agent is None:
        agent = Agent(
            user_id=current_user.id,
            agent_name=body.agent_name,
            hostname=hostname,
            last_seen_at=now,
        )
        db.add(agent)
    else:
        agent.last_seen_at = now
    db.commit()
    db.refresh(agent)

    redis_client.touch_agent_heartbeat(agent.id)
    return {
        "agent_id": agent.id,
        "agent_name": agent.agent_name,
        "hostname": agent.hostname,
    }


@app.post("/api/v1/agents/{agent_id}/heartbeat")
def agent_heartbeat(
    agent_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    agent = _get_owned_agent(db, agent_id, current_user)
    agent.last_seen_at = utcnow()
    db.commit()
    redis_client.touch_agent_heartbeat(agent.id)
    return {"status": "ok", "agent_id": agent.id}


@app.post("/api/v1/tasks/start")
def start_task(
    body: TaskStartIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    agent = _get_owned_agent(db, body.agent_id, current_user)
    args_clean = _light_sanitize(body.args)
    command_clean = _light_sanitize(body.command)
    task_name_clean = _light_sanitize(body.task_name)[:255]
    retry_count = max(0, int(body.retry_count or 0))

    task = Task(
        user_id=current_user.id,
        agent_id=agent.id,
        task_name=task_name_clean,
        command=command_clean,
        args=args_clean,
        git_commit=(body.git_commit or "")[:64],
        status="running",
        retry_count=retry_count,
        started_at=utcnow(),
    )
    db.add(task)
    db.flush()
    root_task_id = body.root_task_id or task.id
    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="task_started",
            actor="client",
            payload={
                "command": command_clean,
                "args": args_clean,
                "git_commit": body.git_commit,
                "failure_type": body.failure_type,
                "retry_count": retry_count,
                "root_task_id": root_task_id,
                "parent_task_id": body.parent_task_id,
            },
        )
    )
    db.commit()
    db.refresh(task)
    return {
        "task_id": task.id,
        "status": task.status,
        "root_task_id": root_task_id,
        "retry_count": retry_count,
    }


@app.post("/api/v1/tasks/{task_id}/finish")
def finish_task(
    task_id: str,
    body: TaskFinishIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _get_owned_task(db, task_id, current_user)
    finished_at = utcnow()
    if body.duration_sec is not None:
        duration_sec: float | None = body.duration_sec
    elif task.started_at is not None:
        duration_sec = max(0.0, (finished_at - task.started_at).total_seconds())
    else:
        duration_sec = None

    tail_clean = _light_sanitize(body.tail_logs or "")
    failure_type = _light_sanitize(body.failure_type) if body.failure_type else None
    if body.retry_count is not None:
        task.retry_count = max(0, int(body.retry_count))

    task.exit_code = body.exit_code
    task.tail_logs = tail_clean
    task.finished_at = finished_at
    if body.git_commit:
        task.git_commit = _light_sanitize(body.git_commit)[:64]

    root_task_id = _resolve_root_task_id(db, task, body.root_task_id)
    event_payload: dict[str, Any] = {
        "exit_code": body.exit_code,
        "duration_sec": duration_sec,
        "failure_type": failure_type,
        "retry_count": task.retry_count,
        "root_task_id": root_task_id,
    }

    if body.exit_code == 0:
        task.status = "succeeded"
        task.summary = f"exit_code=0 | 总重试次数={task.retry_count}"
        db.add(
            TaskEvent(
                task_id=task.id,
                event_type="task_finished",
                actor="client",
                payload=event_payload,
            )
        )
        db.commit()

        redis_client.reset_retry_count(root_task_id)
        reason = f"最终参数: {(task.args or '')[:300]} | 总重试次数: {task.retry_count}"
        action_text = (
            f"自动归档（总重试 {task.retry_count} 次）" if task.retry_count else "自动归档"
        )
        sync_task_to_bitable(
            db,
            task,
            status_label="成功",
            action_text=action_text,
            reason=reason,
        )
        return {
            "status": "succeeded",
            "awaiting_command": False,
            "retry_count": task.retry_count,
        }

    diagnosis = diagnose_failure(
        tail_logs=tail_clean,
        exit_code=body.exit_code,
        failure_type=failure_type,
        args=task.args or "",
    )
    task.status = "failed"
    task.summary = f"[{diagnosis.get('error_type')}] {diagnosis.get('root_cause')}"[:2000]

    event_payload["diagnosis"] = diagnosis
    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="task_failed",
            actor="client",
            payload=event_payload,
        )
    )
    db.commit()

    if failure_type == "hang" or diagnosis.get("error_type") == "PROCESS_HANG":
        sync_task_to_bitable(
            db,
            task,
            status_label="假死终止",
            action_text="假死终止（已强杀进程树）",
            reason=task.summary,
            diagnosis=diagnosis,
        )

    user = current_user
    if not user.feishu_open_id:
        return {
            "status": "failed",
            "awaiting_command": False,
            "notify_status": "user_not_bound",
            "error_type": diagnosis.get("error_type"),
        }

    agent = db.get(Agent, task.agent_id)
    notify_error = ""
    try:
        sent = send_failure_card(
            user.feishu_open_id,
            task,
            user,
            agent,
            diagnosis=diagnosis,
            retry_count=task.retry_count,
            max_retries=server_config.MAX_AUTO_RETRIES,
        )
        if not sent:
            notify_error = "send_failed"
    except Exception as exc:  # noqa: BLE001
        sent = False
        notify_error = type(exc).__name__

    if not sent:
        db.add(
            TaskEvent(
                task_id=task.id,
                event_type="card_notify_failed",
                actor="server",
                payload={"error": notify_error},
            )
        )
        db.commit()
        return {
            "status": "failed",
            "awaiting_command": False,
            "notify_status": "send_failed",
            "error_type": diagnosis.get("error_type"),
        }

    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="card_notified",
            actor="server",
            payload={
                "task_id": task.id,
                "error_type": diagnosis.get("error_type"),
                "source": diagnosis.get("source"),
            },
        )
    )
    db.commit()
    return {
        "status": "failed",
        "awaiting_command": True,
        "notify_status": "sent",
        "error_type": diagnosis.get("error_type"),
    }


@app.get("/api/v1/agents/{agent_id}/commands")
def get_agent_commands(
    agent_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _get_owned_agent(db, agent_id, current_user)
    command = redis_client.pop_command(agent_id)
    return {"command": command}


@app.post("/api/v1/tasks/{task_id}/action_result")
def report_action_result(
    task_id: str,
    body: ActionResultIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _get_owned_task(db, task_id, current_user)
    detail_clean = _light_sanitize(body.detail or "")

    if body.action == "abort" or body.status == "circuit_broken":
        # 熔断已由卡片回调归档并置状态，这里只记录客户端回执，避免重复写多维表格
        if task.status != "circuit_broken":
            task.status = "circuit_broken"
        db.add(
            TaskEvent(
                task_id=task.id,
                event_type="action_result",
                actor="client",
                payload={
                    "action": body.action,
                    "status": task.status,
                    "detail": detail_clean,
                    "requested_at": body.requested_at or "",
                },
            )
        )
        db.commit()
        return {"task_id": task.id, "status": task.status}

    if body.status in ("action_received", "ignored", "cannot_downscale"):
        new_status = body.status
    elif body.action == "ignore":
        new_status = "ignored"
    else:
        new_status = "action_received"

    task.status = new_status
    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="action_result",
            actor="client",
            payload={
                "action": body.action,
                "status": new_status,
                "detail": detail_clean,
                "requested_at": body.requested_at or "",
            },
        )
    )
    db.commit()

    diagnosis = _latest_diagnosis(db, task.id)
    hang_task = (task.summary or "").startswith("[PROCESS_HANG]")

    if new_status == "ignored":
        if hang_task:
            status_label = "假死终止"
            action_text = "假死终止-人工已阅"
        else:
            status_label = "已忽略"
            action_text = "已忽略"
    elif new_status == "cannot_downscale":
        status_label = "无法降参"
        action_text = (
            f"无法降参（{detail_clean}）" if detail_clean else "无法降参-需人工介入"
        )
    elif body.action == "restart_lower_bs":
        status_label = "已处置"
        match = re.search(r"(\d+)\s*->\s*(\d+)", detail_clean)
        if match:
            action_text = f"降参重启({match.group(1)}->{match.group(2)})"
        else:
            action_text = f"降参重启（{detail_clean}）" if detail_clean else "降参重启"
    else:
        status_label = "已处置"
        action_text = f"{body.action} -> {new_status}"
        if detail_clean:
            action_text += f"（{detail_clean}）"

    reason = f"处置结果: {new_status}"
    if detail_clean:
        reason += f" | {detail_clean}"
    sync_task_to_bitable(
        db,
        task,
        status_label=status_label,
        action_text=action_text,
        reason=reason,
        diagnosis=diagnosis,
    )
    return {"task_id": task.id, "status": new_status}
