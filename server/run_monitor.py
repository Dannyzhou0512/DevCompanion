"""Durable monitoring transitions under the caller's task row lock."""
import logging
import time
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from server.bitable_sync import enqueue_task_archive
from server.feishu_bot import send_monitor_card
from server.models import TaskEvent
from server.redis_client import redis_client
from server.task_state import active_incident, latest_payload


logger = logging.getLogger(__name__)


class MonitorEventIn(BaseModel):
    event: Literal["suspected", "close", "process_started", "recovered", "recovery_stalled"]
    incident_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    wait_sec: int = Field(default=120, ge=1, le=600)
    gpu_attribution: Literal["per_pid", "shared_unknown", "sampling_unavailable"] | None = None
    reason: Literal["progress", "wait_expired", "process_exited", "interrupted"] | None = None


_BYPASS_MUTE_EVENTS = frozenset({"fast_crash", "budget_exhausted", "cleanup_failed", "recovery_stalled"})


def notify(user, task, event, incident=None):
    if not user.feishu_open_id:
        return "user_not_bound"
    if event not in _BYPASS_MUTE_EVENTS:
        user_id = getattr(user, "id", None)
        if user_id is not None:
            try:
                if redis_client.is_user_muted(user_id):
                    return "muted"
            except RedisError:
                pass
    try:
        if send_monitor_card(user.feishu_open_id, task, event, incident):
            return "sent"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Monitor card notification failed: %s", type(exc).__name__)
    return "send_failed"


def add_event(db, task, event_type, payload):
    db.add(TaskEvent(task_id=task.id, event_type=event_type, actor="client", payload=payload))


def record(db, task, user, body):
    started = latest_payload(db, task.id, "task_started")
    if task.status != "running" or started.get("monitor_protocol") != 1:
        raise HTTPException(409, "任务未启用运行监控或已结束")
    incident = None
    if body.event in ("suspected", "close"):
        if not body.incident_id:
            raise HTTPException(422, "缺少等待窗口标识")
        previous = latest_payload(db, task.id, "monitor_incident", "monitor_incident_closed")
        if body.event == "close":
            if previous.get("incident_id") == body.incident_id and previous.get("expires_at"):
                add_event(db, task, "monitor_incident_closed", {
                    "incident_id": body.incident_id, "reason": body.reason,
                })
                db.commit()
            return {"status": "recorded"}
        if previous.get("incident_id") == body.incident_id:
            return {"status": "recorded"}
        if previous.get("expires_at", 0) > time.time():
            raise HTTPException(409, "已有等待窗口")
        if started.get("parent_task_id") and latest_payload(
            db, task.id, "monitor_health"
        ).get("phase") != "recovered":
            raise HTTPException(409, "任务仍在恢复观察或已转人工")
        incident = {
            "incident_id": body.incident_id,
            "expires_at": time.time() + body.wait_sec,
            "gpu_attribution": body.gpu_attribution,
            "data_observation": started.get("task_type", "train") != "train",
        }
        add_event(db, task, "monitor_incident", incident)
    else:
        if not started.get("parent_task_id"):
            raise HTTPException(409, "任务不在重跑链路")
        previous = latest_payload(db, task.id, "monitor_health").get("phase")
        if previous == body.event:
            return {"status": "recorded"}
        if previous and (previous != "process_started" or body.event == "process_started"):
            raise HTTPException(409, "恢复阶段不可回退")
        add_event(db, task, "monitor_health", {"phase": body.event})
    db.commit()
    actionable = incident if incident and not incident.get("data_observation") else None
    return {"status": "recorded", "notify_status": notify(user, task, body.event, actionable)}


def acknowledge(db, task, user, body, command):
    expected = {"continue_wait": "waiting", "force_restart": "action_received", "abort": "circuit_broken"}
    if (body.action not in expected or expected[body.action] != body.status
            or body.action != command["action"] or body.command_id != command["command_id"]
            or command["expires_at"] <= time.time()
            or active_incident(db, task).get("incident_id") != command["incident_id"]):
        raise HTTPException(409, "运行中处置指令已失效或与本次等待不匹配")
    add_event(db, task, "action_result", {
        "action": body.action, "status": body.status, "command_id": command["command_id"],
        "incident_id": command["incident_id"],
    })
    if body.action == "continue_wait":
        add_event(db, task, "monitor_incident_closed", {
            "incident_id": command["incident_id"], "reason": "continue_wait",
        })
    db.commit()
    if body.action == "force_restart":
        notify(user, task, "action_received")
    return {"task_id": task.id, "status": body.status}


def finish_failure(db, task, user, payload, root_task_id, outcome):
    if outcome == "force_restart":
        task.status = "restarting"
        task.retry_count += 1
        event_type = "monitor_restart_ready"
        label = "假死重启"
        detail = "进程树已清理，准备原参数重跑"
    elif outcome in ("recovery_stalled", "cleanup_failed"):
        task.status = "failed"
        event_type = "monitor_manual_failure"
        label = "恢复未进展" if outcome == "recovery_stalled" else "进程树清理未确认"
        detail = f"{label}，等待人工处置"
    else:
        task.status = "circuit_broken"
        event_type = "circuit_breaker_triggered"
        label = "已熔断"
        detail = "快速连崩熔断" if outcome == "fast_crash" else "累计重试预算熔断"
    task.summary = detail
    add_event(db, task, event_type, {**payload, "reason": outcome})
    enqueue_task_archive(db, task, status_label=label, action_text=detail, reason=detail)
    db.commit()
    if outcome == "force_restart":
        try:
            redis_client.set_retry_count(root_task_id, task.retry_count)
        except RedisError:
            logger.warning("Redis monitor retry counter update failed")
    elif outcome != "recovery_stalled":
        notify(user, task, outcome)
    return {"status": task.status, "awaiting_command": False, "retry_count": task.retry_count}
