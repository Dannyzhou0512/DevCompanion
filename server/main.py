# -*- coding: utf-8 -*-
"""FastAPI 中心网关：健康检查、Agent/任务 API 与飞书告警联动。"""

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from server.auth import get_current_user
from server.bitable_sync import sync_task_to_bitable
from server.db import engine, get_db
from server.feishu_bot import send_failure_card
from server.models import Agent, Task, TaskEvent, User, utcnow
from server.redis_client import redis_client

app = FastAPI(title="DevCompanion Server", version="0.3.0")


class AgentRegisterIn(BaseModel):
    agent_name: str = Field(min_length=1, max_length=128)
    hostname: str = Field(default="", max_length=255)


class TaskStartIn(BaseModel):
    agent_id: str
    task_name: str = Field(default="", max_length=255)
    command: str = ""
    args: str = ""
    git_commit: str = Field(default="", max_length=64)


class TaskFinishIn(BaseModel):
    exit_code: int
    tail_logs: str = ""
    duration_sec: float | None = None
    git_commit: str | None = None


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
    task = Task(
        user_id=current_user.id,
        agent_id=agent.id,
        task_name=body.task_name,
        command=body.command,
        args=body.args,
        git_commit=body.git_commit,
        status="running",
        started_at=utcnow(),
    )
    db.add(task)
    db.flush()
    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="task_started",
            actor="client",
            payload={
                "command": body.command,
                "args": body.args,
                "git_commit": body.git_commit,
            },
        )
    )
    db.commit()
    db.refresh(task)
    return {"task_id": task.id, "status": task.status}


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

    task.exit_code = body.exit_code
    task.tail_logs = body.tail_logs or ""
    task.finished_at = finished_at
    if body.git_commit:
        task.git_commit = body.git_commit[:64]

    event_payload = {"exit_code": body.exit_code, "duration_sec": duration_sec}

    if body.exit_code == 0:
        task.status = "succeeded"
        task.summary = "exit_code=0"
        db.add(
            TaskEvent(
                task_id=task.id,
                event_type="task_finished",
                actor="client",
                payload=event_payload,
            )
        )
        db.commit()
        sync_task_to_bitable(db, task, action_text="自动归档", status_label="成功")
        return {"status": "succeeded", "awaiting_command": False}

    task.status = "failed"
    task.summary = f"exit_code={body.exit_code}"
    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="task_failed",
            actor="client",
            payload=event_payload,
        )
    )
    db.commit()

    user = current_user
    if not user.feishu_open_id:
        return {
            "status": "failed",
            "awaiting_command": False,
            "notify_status": "user_not_bound",
        }

    agent = db.get(Agent, task.agent_id)
    notify_error = ""
    try:
        sent = send_failure_card(user.feishu_open_id, task, user, agent)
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
        }

    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="card_notified",
            actor="server",
            payload={"task_id": task.id},
        )
    )
    db.commit()
    return {"status": "failed", "awaiting_command": True, "notify_status": "sent"}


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

    if body.status in ("action_received", "ignored"):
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
                "detail": body.detail or "",
                "requested_at": body.requested_at or "",
            },
        )
    )
    db.commit()

    action_text = f"{body.action} -> {new_status}"
    if body.detail:
        action_text = f"{action_text} ({body.detail})"
    label = "已忽略" if new_status == "ignored" else "已处置"
    sync_task_to_bitable(db, task, action_text=action_text, status_label=label)
    return {"task_id": task.id, "status": new_status}
