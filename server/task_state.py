"""Persisted task lineage and action events."""
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from server.models import Task, TaskEvent


def latest_payload(db: Session, task_id: str, *event_types: str) -> dict:
    event = db.scalar(
        select(TaskEvent)
        .where(TaskEvent.task_id == task_id, TaskEvent.event_type.in_(event_types))
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    return event.payload if event and isinstance(event.payload, dict) else {}


def root_for_task(db: Session, task: Task) -> str:
    first = latest_payload(db, task.id, "task_started")
    root_id = first.get("root_task_id") or task.id
    visited = {task.id}
    child, payload = task, first
    while child.id != root_id:
        parent_id = payload.get("parent_task_id")
        if not isinstance(parent_id, str) or parent_id in visited:
            raise ValueError("invalid task ancestry")
        parent = db.get(Task, parent_id)
        if parent is None or parent.user_id != task.user_id or parent.agent_id != task.agent_id:
            raise ValueError("invalid task root")
        visited.add(parent_id)
        child = parent
        payload = latest_payload(db, parent_id, "task_started")
        if (payload.get("root_task_id") or parent_id) != root_id:
            raise ValueError("inconsistent task root")
    if payload.get("parent_task_id"):
        raise ValueError("task root must be the first attempt")
    return child.id


def active_incident(db: Session, task: Task) -> dict:
    if task.status != "running":
        return {}
    incident = latest_payload(db, task.id, "monitor_incident", "monitor_incident_closed")
    return incident if incident.get("expires_at", 0) > time.time() else {}


def task_command(db: Session, task_id: str) -> dict:
    return latest_payload(
        db, task_id, "feishu_card_action", "circuit_breaker_triggered"
    ).get("command") or {}
