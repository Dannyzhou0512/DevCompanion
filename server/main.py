# -*- coding: utf-8 -*-
"""FastAPI 中心网关：健康检查、Agent/任务 API、智能诊断与飞书告警联动。"""

from collections import deque
from datetime import timezone
import logging
from hashlib import sha256
from html import escape
from pathlib import Path
import secrets
import shlex
import threading
import time
from typing import Any, Literal

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from server import __version__ as SERVER_VERSION, config as server_config, data_tasks, run_monitor
from server.auth import get_current_user
from server.bitable_sync import enqueue_task_archive
from server.db import engine, get_db
from server.diagnoser import diagnose_failure
from server.experiment_results import clean_results
from server.feishu_bot import (
    build_failure_card,
    build_success_card,
    patch_failure_card_receipt,
    send_data_card,
    send_failure_card,
    send_success_card,
    send_text_message,
)
from server.models import Agent, BitableOutbox, Task, TaskEvent, User, utcnow
from server.redis_client import redis_client
from server.sanitizer import sanitize_argv, sanitize_text
from server.task_state import active_incident, latest_payload, root_for_task, task_command
from server.user_service import (
    InvalidUsernameError,
    UserAlreadyExistsError,
    UserNotFoundError,
    create_user as service_create_user,
    list_users as service_list_users,
    rotate_user_token as service_rotate_user_token,
    set_user_active as service_set_user_active,
    unbind_user_feishu as service_unbind_user_feishu,
)

logger = logging.getLogger(__name__)

app = FastAPI(title="DevCompanion Server", version=SERVER_VERSION)

WEB_DIR = Path(__file__).resolve().parent / "web"
WEB_ASSETS = (
    "styles.css",
    "admin.css",
    "tasks.css",
    "setup.js",
    "admin.js",
    "tasks.js",
    "particle-background.js",
)
if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

MAX_REQUEST_BYTES = 512 * 1024


class LimitRequestBody:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                await JSONResponse({"detail": "请求体过大"}, status_code=413)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body"):
                break

        async def replay():
            nonlocal body
            if body is None:
                return await receive()
            message = {"type": "http.request", "body": bytes(body), "more_body": False}
            body = None
            return message

        await self.app(scope, replay, send)


app.add_middleware(LimitRequestBody)


@app.exception_handler(RequestValidationError)
async def invalid_request(_request, _exc):
    return JSONResponse({"detail": "请求格式无效"}, status_code=422)


class AgentRegisterIn(BaseModel):
    agent_name: str = Field(min_length=1, max_length=128)
    hostname: str = Field(default="", max_length=255)


class AgentHeartbeatIn(BaseModel):
    task_id: str | None = Field(default=None, max_length=64)
    elapsed_sec: float | None = Field(default=None, ge=0, le=86400 * 365)
    final_metrics: dict[str, Any] = Field(default_factory=dict, max_length=16)
    best_metrics: dict[str, Any] = Field(default_factory=dict, max_length=16)


class TaskStartIn(BaseModel):
    agent_id: str
    task_name: str = Field(default="", max_length=255)
    command: str = Field(default="", max_length=4096)
    args: str = Field(default="", max_length=131072)
    argv: list[str] | None = Field(default=None, max_length=1024)
    git_commit: str = Field(default="", max_length=64)
    failure_type: str | None = None
    retry_count: int = 0
    root_task_id: str | None = None
    parent_task_id: str | None = None
    monitor_protocol: Literal[1] | None = None
    health_window_sec: float = Field(default=60, gt=0, le=3600)
    task_type: data_tasks.DataTaskType = "train"


class TaskFinishIn(BaseModel):
    exit_code: int
    tail_logs: str = Field(default="", max_length=131072)
    duration_sec: float | None = None
    git_commit: str | None = None
    failure_type: str | None = None
    retry_count: int | None = None
    root_task_id: str | None = None
    parent_task_id: str | None = None
    final_metrics: dict[str, Any] = Field(default_factory=dict, max_length=16)
    best_metrics: dict[str, Any] = Field(default_factory=dict, max_length=16)
    hyperparameters: dict[str, Any] = Field(default_factory=dict, max_length=12)
    monitor_command_id: str | None = Field(default=None, max_length=64)
    monitor_cleanup_failed: bool = False
    data_result: data_tasks.DataResult | None = None
    recovery_result: Literal["recovered", "fast_crash", "recovery_stalled"] | None = None


class ActionResultIn(BaseModel):
    action: str
    status: str | None = None
    detail: str | None = Field(default=None, max_length=4096)
    requested_at: str | None = Field(default=None, max_length=64)
    command_id: str | None = Field(default=None, max_length=64)


class AdminCreateUserIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    server_url: str = Field(default="", max_length=512)


_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ADMIN_FAIL_WINDOW_SEC = 60.0
_ADMIN_FAIL_LIMIT = 15
_ADMIN_FAILURES: dict[str, deque[float]] = {}
_ADMIN_FAIL_LOCK = threading.Lock()


def _extract_hostname(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if not raw or "," in raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            return ""
        rest = raw[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return ""
        return raw[1:end]
    if ":" in raw:
        host_part, port_part = raw.rsplit(":", 1)
        if not port_part.isdigit():
            return ""
        return host_part
    return raw


def _is_local_host(host_header: str) -> bool:
    return _extract_hostname(host_header) in _LOCAL_HOSTS


def _is_local_admin_request(request: Request) -> bool:
    if not server_config.DC_ADMIN_LOCAL_HOST_ONLY:
        return True
    host_header = request.headers.get("host", "")
    forwarded_host = request.headers.get("x-forwarded-host", "").strip()
    return _is_local_host(host_header) and (not forwarded_host or _is_local_host(forwarded_host))


def _require_local_admin_host(request: Request) -> None:
    if not _is_local_admin_request(request):
        raise HTTPException(
            status_code=403,
            detail="管理控制台仅允许本机访问（请通过 http://127.0.0.1 或 http://localhost 打开，禁止通过公网隧道域名访问）。",
        )


def _client_rate_key(request: Request) -> str:
    client = getattr(request, "client", None)
    return getattr(client, "host", None) or "unknown"


def _check_admin_rate_limit(key: str) -> None:
    now = time.monotonic()
    with _ADMIN_FAIL_LOCK:
        bucket = _ADMIN_FAILURES.get(key)
        if not bucket:
            return
        while bucket and now - bucket[0] > _ADMIN_FAIL_WINDOW_SEC:
            bucket.popleft()
        if len(bucket) >= _ADMIN_FAIL_LIMIT:
            raise HTTPException(
                status_code=429,
                detail="管理员认证失败次数过多，请 1 分钟后再试。",
            )


def _record_admin_failure(key: str) -> None:
    now = time.monotonic()
    with _ADMIN_FAIL_LOCK:
        bucket = _ADMIN_FAILURES.setdefault(key, deque())
        while bucket and now - bucket[0] > _ADMIN_FAIL_WINDOW_SEC:
            bucket.popleft()
        bucket.append(now)


def _clear_admin_failures(key: str) -> None:
    with _ADMIN_FAIL_LOCK:
        _ADMIN_FAILURES.pop(key, None)


def _require_admin(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    _require_local_admin_host(request)
    expected = (server_config.DC_ADMIN_TOKEN or "").strip()
    if not expected or "请填写" in expected:
        raise HTTPException(
            status_code=503,
            detail="管理接口未启用：请先在服务端 .env 中配置 DC_ADMIN_TOKEN 并重启网关。",
        )
    rate_key = _client_rate_key(request)
    _check_admin_rate_limit(rate_key)
    candidate = ""
    if x_admin_token and x_admin_token.strip():
        candidate = x_admin_token.strip()
    elif authorization and authorization.strip():
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            candidate = parts[1].strip()
    if not candidate or not secrets.compare_digest(candidate, expected):
        _record_admin_failure(rate_key)
        raise HTTPException(
            status_code=401,
            detail="管理员 Token 无效或缺失。",
            headers={"WWW-Authenticate": "Bearer"},
        )
    _clear_admin_failures(rate_key)


def _asset_revision() -> str:
    revision = sha256()
    for asset in WEB_ASSETS:
        asset_path = WEB_DIR / asset
        if asset_path.is_file():
            revision.update(asset_path.read_bytes())
    return revision.hexdigest()[:16]


def _web_page(filename: str) -> HTMLResponse:
    path = WEB_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="页面资源不存在")
    footer = (WEB_DIR / "footer.html").read_text(encoding="utf-8")
    page = path.read_text(encoding="utf-8").replace("{{site_footer}}", footer)
    page = page.replace("{{asset_revision}}", _asset_revision())
    return HTMLResponse(
        page.replace("{{server_version}}", escape(app.version)),
        headers={"Cache-Control": "no-store"},
    )


def _admin_blocked_page() -> HTMLResponse:
    rev = _asset_revision()
    footer = (WEB_DIR / "footer.html").read_text(encoding="utf-8").replace(
        "{{server_version}}", escape(app.version)
    )
    html_body = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DevCompanion · 仅限网关本机访问</title>
  <link rel="stylesheet" href="/static/styles.css?v={rev}">
</head>
<body>
  <header class="site-header">
    <div class="shell site-header-inner">
      <a class="product-name" href="/setup">DevCompanion</a>
      <nav class="nav-links" aria-label="站点导航">
        <a href="/setup">成员接入向导</a>
        <a href="/tasks">我的任务</a>
      </nav>
    </div>
  </header>
  <main class="container">
    <section class="card" style="max-width:600px;margin:24px auto;">
      <h2>管理控制台仅限网关本机访问</h2>
      <p class="muted">出于安全保护，管理员控制台默认禁止通过公网隧道或外部域名打开。</p>
      <p>如果你是<strong>团队成员</strong>，请使用成员接入向导或查看个人任务进度；如果你是<strong>管理员</strong>，请在运行网关的电脑上打开 <code>http://127.0.0.1:8000/admin</code>。</p>
      <div class="actions">
        <a class="btn" href="/setup" style="text-decoration:none;">前往成员接入向导</a>
        <a class="btn btn-secondary" href="/tasks" style="text-decoration:none;">查看我的任务</a>
      </div>
    </section>
  </main>
{footer}
</body>
</html>"""
    return HTMLResponse(html_body, status_code=403, headers={"Cache-Control": "no-store"})


@app.get("/", include_in_schema=False)
@app.get("/setup", include_in_schema=False)
def setup_page():
    return _web_page("setup.html")


@app.get("/tasks", include_in_schema=False)
def tasks_page():
    return _web_page("tasks.html")


@app.get("/admin", include_in_schema=False)
def admin_page(request: Request):
    if not _is_local_admin_request(request):
        return _admin_blocked_page()
    return _web_page("admin.html")


@app.get("/api/v1/admin/status")
def admin_system_status(
    _admin: None = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    pg_ok = True
    outbox_pending = 0
    outbox_failed = 0
    try:
        outbox_pending = int(
            db.scalar(select(func.count(BitableOutbox.id)).where(BitableOutbox.status == "pending")) or 0
        )
        outbox_failed = int(
            db.scalar(select(func.count(BitableOutbox.id)).where(BitableOutbox.status == "failed")) or 0
        )
    except Exception:  # noqa: BLE001
        pg_ok = False
    redis_ok = True
    try:
        redis_ok = bool(redis_client.client.ping())
    except Exception:  # noqa: BLE001
        redis_ok = False
    return {
        "postgres": "ok" if pg_ok else "error",
        "redis": "ok" if redis_ok else "error",
        "outbox_pending": outbox_pending,
        "outbox_failed": outbox_failed,
        "public_url": server_config.DC_PUBLIC_URL,
        "server_version": app.version,
    }


@app.get("/api/v1/admin/users")
def admin_list_users(
    _admin: None = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    return {"users": service_list_users(db)}


@app.post("/api/v1/admin/users")
def admin_create_user(
    body: AdminCreateUserIn,
    _admin: None = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    try:
        user, token = service_create_user(db, body.username.strip())
    except InvalidUsernameError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UserAlreadyExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "user": user,
        "api_token": token,
        "server_url": body.server_url.strip().rstrip("/"),
    }


@app.post("/api/v1/admin/users/{username}/rotate")
def admin_rotate_user(
    username: str,
    _admin: None = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    try:
        user, token = service_rotate_user_token(db, username)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"user": user, "api_token": token}


@app.post("/api/v1/admin/users/{username}/unbind")
def admin_unbind_user(
    username: str,
    _admin: None = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    try:
        user = service_unbind_user_feishu(db, username)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"user": user}


@app.post("/api/v1/admin/users/{username}/disable")
def admin_disable_user(
    username: str,
    _admin: None = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    try:
        user = service_set_user_active(db, username, False)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"user": user}


@app.post("/api/v1/admin/users/{username}/enable")
def admin_enable_user(
    username: str,
    _admin: None = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    try:
        user = service_set_user_active(db, username, True)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"user": user}


def _get_owned_agent(db: Session, agent_id: str, user: User) -> Agent:
    agent = db.get(Agent, agent_id)
    if agent is None or agent.user_id != user.id:
        raise HTTPException(status_code=404, detail="agent 不存在或无权访问")
    return agent


def _get_owned_task(db: Session, task_id: str, user: User, *, lock: bool = False) -> Task:
    task = db.get(Task, task_id, with_for_update=lock)
    if task is None or task.user_id != user.id:
        raise HTTPException(status_code=404, detail="任务不存在或无权访问")
    return task


def _validated_root(db: Session, task: Task, provided: str | None) -> str:
    try:
        root_id = root_for_task(db, task)
    except ValueError as exc:
        raise HTTPException(409, "任务链无效") from exc
    if provided is not None and provided != root_id:
        raise HTTPException(409, "任务链不匹配")
    return root_id


def _latest_card_message_id(db: Session, task_id: str) -> str | None:
    event = db.scalar(
        select(TaskEvent)
        .where(
            TaskEvent.task_id == task_id,
            TaskEvent.event_type == "card_notified",
        )
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    payload = getattr(event, "payload", None)
    if isinstance(payload, dict):
        msg_id = payload.get("message_id")
        if isinstance(msg_id, str) and msg_id:
            return msg_id
    return None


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


def _is_configured(value: str) -> bool:
    return bool(value) and "请填写" not in value


def _is_user_muted(user_id: int | None) -> bool:
    if user_id is None:
        return False
    try:
        return redis_client.is_user_muted(user_id)
    except RedisError:
        return False


def _enqueue_feishu_card_retry(open_id: str, card: dict, task_id: str, kind: str) -> None:
    try:
        redis_client.enqueue_feishu_retry(
            {
                "open_id": open_id,
                "card": card,
                "task_id": task_id,
                "kind": kind,
                "attempts": 0,
                "next_retry_at": time.time() + 15.0,
            }
        )
    except RedisError:
        logger.warning("Redis feishu retry enqueue failed")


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


@app.get("/api/v1/auth/whoami")
def auth_whoami(current_user: User = Depends(get_current_user)):
    return {
        "username": current_user.username,
        "feishu_bound": bool((current_user.feishu_open_id or "").strip()),
        "server_version": app.version,
        "bitable_configured": (
            _is_configured(server_config.BITABLE_APP_TOKEN)
            and _is_configured(server_config.BITABLE_TABLE_ID)
        ),
    }


@app.post("/api/v1/auth/test_card")
def auth_test_card(current_user: User = Depends(get_current_user)):
    open_id = (current_user.feishu_open_id or "").strip()
    if not open_id:
        return {
            "sent": False,
            "feishu_bound": False,
            "message": "尚未绑定飞书账号，请在飞书私聊机器人发送 bind <你的API Token> 后重试。",
        }
    sent = send_text_message(
        open_id,
        f"DevCompanion 连接测试成功（账号：{current_user.username}）。",
    )
    return {
        "sent": bool(sent),
        "feishu_bound": True,
        "message": (
            "测试通知已发送到飞书，请查看手机消息。"
            if sent
            else "测试通知发送失败，请检查服务端飞书应用配置与网络。"
        ),
    }


@app.post("/api/v1/agents/register")
def register_agent(
    body: AgentRegisterIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    hostname = sanitize_text(body.hostname)[:255]
    agent_name = sanitize_text(body.agent_name)[:128]
    agent = db.scalar(
        select(Agent).where(
            Agent.user_id == current_user.id,
            Agent.agent_name == agent_name,
            Agent.hostname == hostname,
        )
    )
    now = utcnow()
    if agent is None:
        agent = Agent(
            user_id=current_user.id,
            agent_name=agent_name,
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
    body: AgentHeartbeatIn | None = Body(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    agent = _get_owned_agent(db, agent_id, current_user)
    agent.last_seen_at = utcnow()
    db.commit()
    try:
        redis_client.touch_agent_heartbeat(agent.id)
    except RedisError:
        logger.warning("Redis agent heartbeat update failed")

    if body and body.task_id:
        task = db.get(Task, body.task_id)
        if task is not None and task.user_id == current_user.id and task.agent_id == agent.id and task.status == "running":
            cleaned = clean_results(body.final_metrics, body.best_metrics, {})
            progress: dict[str, Any] = {
                "updated_at": time.time(),
                **cleaned,
            }
            if body.elapsed_sec is not None:
                progress["elapsed_sec"] = round(float(body.elapsed_sec), 1)
            try:
                redis_client.set_task_progress(task.id, progress)
            except RedisError:
                logger.warning("Redis task progress update failed")
    return {"status": "ok", "agent_id": agent.id}


def _iso_utc(dt) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _serialize_task_item(
    task: Task,
    agent_map: dict[str, Agent],
    events_by_task: dict[str, list[TaskEvent]],
    *,
    include_logs: bool = False,
) -> dict[str, Any]:
    agent = agent_map.get(task.agent_id)
    events = events_by_task.get(task.id, [])
    started_payload: dict[str, Any] = {}
    finish_payload: dict[str, Any] = {}
    diagnosis: dict[str, Any] | None = None
    for ev in events:
        if ev.event_type == "task_started" and isinstance(ev.payload, dict):
            started_payload = ev.payload
        elif ev.event_type in ("task_finished", "task_failed") and isinstance(ev.payload, dict):
            finish_payload = ev.payload
            if isinstance(ev.payload.get("diagnosis"), dict):
                diagnosis = ev.payload["diagnosis"]

    duration_sec = finish_payload.get("duration_sec")
    if duration_sec is None and task.started_at is not None:
        end_dt = task.finished_at or utcnow()
        start_dt = task.started_at
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        duration_sec = round(max(0.0, (end_dt - start_dt).total_seconds()), 1)

    experiment: dict[str, Any] = {}
    for key in ("final_metrics", "best_metrics", "hyperparameters"):
        val = finish_payload.get(key)
        if isinstance(val, dict) and val:
            experiment[key] = val

    live_progress = None
    heartbeat_stale = False
    if task.status == "running":
        agent_alive = True
        try:
            live_progress = redis_client.get_task_progress(task.id)
            agent_alive = redis_client.is_agent_alive(task.agent_id)
        except RedisError:
            live_progress = None
            agent_alive = True
        heartbeat_stale = (
            live_progress is None
            and not agent_alive
            and isinstance(duration_sec, (int, float))
            and duration_sec >= 90.0
        )

    item: dict[str, Any] = {
        "id": task.id,
        "task_name": task.task_name or task.id[:8],
        "task_type": started_payload.get("task_type", "train"),
        "status": task.status,
        "exit_code": task.exit_code,
        "retry_count": task.retry_count,
        "git_commit": task.git_commit or "",
        "args": task.args or "",
        "summary": task.summary or "",
        "agent_name": agent.agent_name if agent else "unknown",
        "hostname": agent.hostname if agent else "",
        "started_at": _iso_utc(task.started_at),
        "finished_at": _iso_utc(task.finished_at),
        "duration_sec": duration_sec,
        "experiment": experiment,
        "diagnosis": diagnosis,
        "live_progress": live_progress,
        "heartbeat_stale": heartbeat_stale,
    }
    if include_logs:
        item["tail_logs"] = (task.tail_logs or "")[-8000:]
        item["events"] = [
            {
                "event_type": ev.event_type,
                "actor": ev.actor,
                "created_at": _iso_utc(ev.created_at),
            }
            for ev in events[-20:]
        ]
    return item


@app.get("/api/v1/tasks")
def list_user_tasks(
    limit: int = Query(default=40, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tasks = list(
        db.scalars(
            select(Task)
            .where(Task.user_id == current_user.id)
            .order_by(Task.started_at.desc())
            .limit(limit)
        )
    )
    agent_map = {
        agent.id: agent
        for agent in db.scalars(select(Agent).where(Agent.user_id == current_user.id))
    }
    task_ids = [t.id for t in tasks]
    events_by_task: dict[str, list[TaskEvent]] = {}
    if task_ids:
        for ev in db.scalars(
            select(TaskEvent)
            .where(
                TaskEvent.task_id.in_(task_ids),
                TaskEvent.event_type.in_(("task_started", "task_finished", "task_failed")),
            )
            .order_by(TaskEvent.id.asc())
        ):
            events_by_task.setdefault(ev.task_id, []).append(ev)

    serialized = [_serialize_task_item(t, agent_map, events_by_task) for t in tasks]
    counts = {
        "total": len(serialized),
        "running": sum(1 for t in serialized if t["status"] == "running"),
        "succeeded": sum(1 for t in serialized if t["status"] == "succeeded"),
        "failed": sum(
            1
            for t in serialized
            if t["status"] in ("failed", "circuit_broken", "cannot_downscale")
        ),
    }
    return {
        "username": current_user.username,
        "feishu_bound": bool((current_user.feishu_open_id or "").strip()),
        "counts": counts,
        "tasks": serialized,
    }


@app.get("/api/v1/tasks/{task_id}")
def get_user_task_detail(
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _get_owned_task(db, task_id, current_user)
    agent = db.get(Agent, task.agent_id)
    events = list(
        db.scalars(
            select(TaskEvent)
            .where(TaskEvent.task_id == task.id)
            .order_by(TaskEvent.id.asc())
        )
    )
    agent_map = {agent.id: agent} if agent is not None else {}
    return _serialize_task_item(task, agent_map, {task.id: events}, include_logs=True)


@app.post("/api/v1/tasks/start")
def start_task(
    body: TaskStartIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    agent = _get_owned_agent(db, body.agent_id, current_user)
    args_clean = (
        shlex.join(sanitize_argv(body.argv)) if body.argv is not None else sanitize_text(body.args)
    )
    command_clean = sanitize_text(body.command)
    task_name_clean = sanitize_text(body.task_name)[:255]
    if body.task_type != "train":
        tool = body.command if body.command in data_tasks.DOWNLOAD_TOOLS else "custom"
        command_clean = tool if body.task_type == "download" else "preprocess"
        args_clean = ""
        task_name_clean = body.task_type
    retry_count = 0
    root_task_id = None
    if body.parent_task_id:
        parent = _get_owned_task(db, body.parent_task_id, current_user, lock=True)
        if parent.agent_id != agent.id or parent.status not in ("restarting", "action_received"):
            raise HTTPException(409, "父任务不属于当前 Agent")
        root_task_id = _validated_root(db, parent, body.root_task_id)
        if latest_payload(db, parent.id, "task_started").get("task_type", "train") != body.task_type:
            raise HTTPException(409, "重跑必须沿用原任务类型")
        if body.task_type != "train" and parent.status != "action_received":
            raise HTTPException(409, "数据阶段重跑需要原终端确认指令")
        existing_child = db.scalar(select(TaskEvent.id).where(
            TaskEvent.event_type == "task_started",
            TaskEvent.payload["parent_task_id"].astext == parent.id,
        ).limit(1))
        if existing_child is not None:
            raise HTTPException(409, "父任务已创建重试任务")
        retry_count = parent.retry_count
    elif body.root_task_id:
        raise HTTPException(409, "任务链不匹配")

    task = Task(
        user_id=current_user.id,
        agent_id=agent.id,
        task_name=task_name_clean,
        command=command_clean,
        args=args_clean,
        git_commit=sanitize_text(body.git_commit)[:64],
        status="running",
        retry_count=retry_count,
        started_at=utcnow(),
    )
    db.add(task)
    db.flush()
    root_task_id = root_task_id or task.id
    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="task_started",
            actor="client",
            payload={
                "command": command_clean,
                "args": args_clean,
                "git_commit": task.git_commit,
                "failure_type": sanitize_text(body.failure_type or ""),
                "retry_count": retry_count,
                "root_task_id": root_task_id,
                "parent_task_id": body.parent_task_id,
                "monitor_protocol": body.monitor_protocol,
                "task_type": body.task_type,
                "health_window_sec": body.health_window_sec if body.parent_task_id else None,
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
        "monitor_protocol": body.monitor_protocol,
        "task_type": body.task_type,
    }


@app.post("/api/v1/tasks/{task_id}/monitor")
def report_monitor_event(
    task_id: str,
    body: run_monitor.MonitorEventIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _get_owned_task(db, task_id, current_user, lock=True)
    return run_monitor.record(db, task, current_user, body)


@app.post("/api/v1/tasks/{task_id}/finish")
def finish_task(
    task_id: str,
    body: TaskFinishIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _get_owned_task(db, task_id, current_user, lock=True)
    root_task_id = _validated_root(db, task, body.root_task_id)
    if task.status != "running":
        failed_notify = latest_payload(db, task.id, "card_notify_failed", "monitor_manual_failure")
        data_outcome = latest_payload(db, task.id, "data_outcome")
        data_window_open = (not data_outcome or bool(data_outcome.get("actions"))
                            and data_outcome.get("waiting_until", 0) > time.time())
        pending = _pending_task_command(db, task.id)
        return {
            "status": task.status,
            "awaiting_command": bool(pending or
                                     (task.status == "failed" and current_user.feishu_open_id
                                      and not failed_notify and data_window_open)),
            "retry_count": task.retry_count,
        }
    finished_at = utcnow()
    if body.duration_sec is not None:
        duration_sec: float | None = body.duration_sec
    elif task.started_at is not None:
        duration_sec = max(0.0, (finished_at - task.started_at).total_seconds())
    else:
        duration_sec = None

    started = latest_payload(db, task.id, "task_started")
    task_type = started.get("task_type", "train")
    data_task = task_type != "train"
    tail_clean = "" if data_task else sanitize_text(body.tail_logs or "")
    failure_type = sanitize_text(body.failure_type) if body.failure_type else None
    if data_task and failure_type != "hang":
        failure_type = None

    task.exit_code = body.exit_code
    task.tail_logs = tail_clean
    task.finished_at = finished_at
    if body.git_commit:
        task.git_commit = sanitize_text(body.git_commit)[:64]

    event_payload: dict[str, Any] = {
        "exit_code": body.exit_code,
        "duration_sec": duration_sec,
        "failure_type": failure_type,
        "retry_count": task.retry_count,
        "root_task_id": root_task_id,
    }

    if body.monitor_command_id:
        receipt = latest_payload(db, task.id, "action_result")
        if (receipt.get("command_id") != body.monitor_command_id
                or receipt.get("action") not in ("force_restart", "abort")
                or not receipt.get("incident_id")):
            raise HTTPException(409, "缺少对应的运行中处置回执")
        outcome = "force_restart" if receipt["action"] == "force_restart" else "budget_exhausted"
        if body.monitor_cleanup_failed:
            outcome = "cleanup_failed"
        return run_monitor.finish_failure(db, task, current_user, event_payload, root_task_id, outcome)
    if body.monitor_cleanup_failed:
        started = latest_payload(db, task.id, "task_started")
        if started.get("monitor_protocol") != 1 or failure_type != "hang":
            raise HTTPException(409, "进程树清理结果不属于当前任务")
        return run_monitor.finish_failure(db, task, current_user, event_payload, root_task_id, "cleanup_failed")

    data_outcome = None
    if data_task:
        data_outcome = data_tasks.outcome(
            task_type, body.exit_code, body.data_result,
            retries_left=task.retry_count < server_config.MAX_AUTO_RETRIES,
        )
        event_payload["data_outcome"] = data_outcome

    notify_health = None
    if body.recovery_result and not (data_outcome and data_outcome["reason"] == "source_changed"):
        started = latest_payload(db, task.id, "task_started")
        if started.get("monitor_protocol") != 1 or not started.get("parent_task_id"):
            raise HTTPException(409, "恢复结果不属于当前任务")
        previous = latest_payload(db, task.id, "monitor_health").get("phase")
        phase = body.recovery_result
        if body.exit_code == 0 and phase == "fast_crash":
            raise HTTPException(409, "正常退出不能触发快速连崩")
        if previous in ("recovered", "recovery_stalled") and previous != phase:
            raise HTTPException(409, "恢复结果与已记录阶段冲突")
        if previous != phase:
            run_monitor.add_event(db, task, "monitor_health", {"phase": phase})
            notify_health = phase
        event_payload["recovery_result"] = phase
        if phase == "fast_crash" or (phase == "recovery_stalled" and body.exit_code != 0):
            result = run_monitor.finish_failure(db, task, current_user, event_payload, root_task_id, phase)
            if phase == "recovery_stalled" and notify_health:
                run_monitor.notify(current_user, task, phase)
            return result

    if data_outcome:
        task.status = "succeeded" if body.exit_code == 0 else "failed"
        task.summary = data_tasks.describe(data_outcome)
        run_monitor.add_event(db, task, "data_outcome", data_outcome)
        run_monitor.add_event(db, task, "task_finished" if body.exit_code == 0 else "task_failed",
                              event_payload)
        enqueue_task_archive(db, task, status_label=data_outcome["title"], reason=task.summary,
                             action_text="数据阶段归档")
        db.commit()
        if notify_health:
            run_monitor.notify(current_user, task, notify_health)
        if not current_user.feishu_open_id:
            return {"status": task.status, "notify_status": "user_not_bound", "awaiting_command": False}
        if _is_user_muted(getattr(current_user, "id", None)):
            return {"status": task.status, "notify_status": "muted", "awaiting_command": False}
        sent = send_data_card(current_user.feishu_open_id, task, data_outcome)
        if not sent:
            run_monitor.add_event(db, task, "card_notify_failed", {"error": "send_failed"})
            db.commit()
        return {"status": task.status, "notify_status": "sent" if sent else "send_failed",
                "awaiting_command": bool(sent and data_outcome["actions"])}

    if body.exit_code == 0:
        experiment = clean_results(body.final_metrics, body.best_metrics, body.hyperparameters)
        event_payload.update(experiment)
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
        reason = f"最终参数: {(task.args or '')[:300]} | 总重试次数: {task.retry_count}"
        action_text = (
            f"自动归档（总重试 {task.retry_count} 次）" if task.retry_count else "自动归档"
        )
        enqueue_task_archive(
            db,
            task,
            status_label="成功",
            action_text=action_text,
            reason=reason,
            experiment=experiment,
        )
        db.commit()
        try:
            redis_client.delete_task_progress(task.id)
        except RedisError:
            pass
        if notify_health:
            run_monitor.notify(current_user, task, notify_health)
        notify_status = "user_not_bound"
        if current_user.feishu_open_id:
            if _is_user_muted(getattr(current_user, "id", None)):
                notify_status = "muted"
            else:
                sent = send_success_card(current_user.feishu_open_id, task, duration_sec, experiment)
                notify_status = "sent" if sent else "send_failed"
                if not sent:
                    db.add(
                        TaskEvent(
                            task_id=task.id,
                            event_type="card_notify_failed",
                            actor="server",
                            payload={"kind": "success_card", "error": "send_failed"},
                        )
                    )
                    db.commit()
                    _enqueue_feishu_card_retry(
                        current_user.feishu_open_id,
                        build_success_card(task, duration_sec, experiment),
                        task.id,
                        "success_card",
                    )
        try:
            redis_client.reset_retry_count(root_task_id)
        except RedisError:
            logger.warning("Redis retry counter reset failed")
        return {
            "status": "succeeded",
            "notify_status": notify_status,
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
    if failure_type == "hang" or diagnosis.get("error_type") == "PROCESS_HANG":
        enqueue_task_archive(
            db,
            task,
            status_label="假死终止",
            action_text="假死终止（已强杀进程树）",
            reason=task.summary,
            diagnosis=diagnosis,
        )

    db.commit()
    try:
        redis_client.delete_task_progress(task.id)
    except RedisError:
        pass
    if notify_health:
        run_monitor.notify(current_user, task, notify_health)

    user = current_user
    if not user.feishu_open_id:
        return {
            "status": "failed",
            "awaiting_command": False,
            "notify_status": "user_not_bound",
            "error_type": diagnosis.get("error_type"),
        }
    if _is_user_muted(getattr(user, "id", None)):
        return {
            "status": "failed",
            "awaiting_command": False,
            "notify_status": "muted",
            "error_type": diagnosis.get("error_type"),
        }

    agent = db.get(Agent, task.agent_id)
    notify_error = ""
    card_meta: dict[str, Any] = {}
    try:
        sent = send_failure_card(
            user.feishu_open_id,
            task,
            user,
            agent,
            diagnosis=diagnosis,
            retry_count=task.retry_count,
            max_retries=server_config.MAX_AUTO_RETRIES,
            out_meta=card_meta,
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
        _enqueue_feishu_card_retry(
            user.feishu_open_id,
            build_failure_card(
                task,
                user,
                agent,
                diagnosis=diagnosis,
                retry_count=task.retry_count,
                max_retries=server_config.MAX_AUTO_RETRIES,
            ),
            task.id,
            "failure_card",
        )
        return {
            "status": "failed",
            "awaiting_command": False,
            "notify_status": "send_failed",
            "error_type": diagnosis.get("error_type"),
        }

    notified_payload: dict[str, Any] = {
        "task_id": task.id,
        "error_type": diagnosis.get("error_type"),
        "source": diagnosis.get("source"),
    }
    if card_meta.get("message_id"):
        notified_payload["message_id"] = card_meta["message_id"]
    db.add(
        TaskEvent(
            task_id=task.id,
            event_type="card_notified",
            actor="server",
            payload=notified_payload,
        )
    )
    db.commit()
    return {
        "status": "failed",
        "awaiting_command": True,
        "notify_status": "sent",
        "error_type": diagnosis.get("error_type"),
    }


def _pending_task_command(db: Session, task_id: str) -> dict:
    command = task_command(db, task_id)
    if not command or command["expires_at"] <= time.time():
        return {}
    if latest_payload(db, task_id, "action_result").get("command_id") == command["command_id"]:
        return {}
    return command


@app.get("/api/v1/agents/{agent_id}/commands")
def get_agent_commands(
    agent_id: str,
    task_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    *, incident_id: str | None = None,
):
    _get_owned_agent(db, agent_id, current_user)
    if task_id is None:
        return {"command": None}
    task = _get_owned_task(db, task_id, current_user)
    if task.agent_id != agent_id:
        raise HTTPException(404, "任务不属于该 Agent")

    command = _pending_task_command(db, task.id)
    if not command or command.get("incident_id") != incident_id:
        return {"command": None}
    if incident_id and active_incident(db, task).get("incident_id") != incident_id:
        return {"command": None}
    try:
        queued = redis_client.pop_command(agent_id, task.id)
    except (RedisError, ValueError):
        queued = None
    if isinstance(queued, dict) and queued == command:
        return {"command": queued}
    return {"command": command}


_ACTION_TRANSITIONS = {
    "abort": ("circuit_broken", {"circuit_broken"}),
    "ignore": ("ignored", {"ignored"}),
    "restart_lower_bs": ("restarting", {"action_received", "cannot_downscale"}),
    "resume_download": ("restarting", {"action_received", "resume_blocked"}),
    "rerun_task": ("restarting", {"action_received", "resume_blocked"}),
}


@app.post("/api/v1/tasks/{task_id}/action_result")
def report_action_result(
    task_id: str,
    body: ActionResultIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = _get_owned_task(db, task_id, current_user, lock=True)
    result = {"task_id": task.id, "status": task.status}
    previous = latest_payload(db, task.id, "action_result")
    if body.command_id and previous.get("command_id") == body.command_id:
        if (previous.get("action"), previous.get("status")) != (body.action, body.status):
            raise HTTPException(409, "回执与已记录结果冲突")
        if previous.get("incident_id"):
            result["status"] = previous["status"]
        return result
    command = task_command(db, task.id)
    if command.get("incident_id"):
        return run_monitor.acknowledge(db, task, current_user, body, command)
    transition = _ACTION_TRANSITIONS.get(body.action)
    if (not transition or not command or command["action"] != body.action
            or command["command_id"] != body.command_id
            or task.status != transition[0] or body.status not in transition[1]):
        raise HTTPException(409, "指令或任务状态不允许此回执")

    if command.get("data_task") and command["expires_at"] <= time.time():
        raise HTTPException(409, "数据阶段指令已过期")
    detail = "" if command.get("data_task") else sanitize_text(body.detail or "")
    task.status = body.status
    db.add(TaskEvent(
        task_id=task.id,
        event_type="action_result",
        actor="client",
        payload={
            "action": body.action,
            "status": task.status,
            "detail": detail,
            "command_id": command["command_id"],
            "requested_at": command["requested_at"],
        },
    ))
    if body.action == "restart_lower_bs":
        label = "无法降参" if task.status == "cannot_downscale" else "已接收"
        enqueue_task_archive(
            db, task, status_label=label, action_text=detail or label,
            reason=f"客户端回执: {task.status}", diagnosis=_latest_diagnosis(db, task.id),
        )
    if command.get("data_task") and body.status == "resume_blocked":
        reason = data_tasks.outcome("download", 1, data_tasks.DataResult(reason="source_changed"),
                                    retries_left=False)
        enqueue_task_archive(db, task, status_label=reason["title"], reason=data_tasks.describe(reason),
                             action_text="校验失败，转人工")
    db.commit()
    if command.get("data_task") and body.status == "resume_blocked" and current_user.feishu_open_id:
        send_data_card(current_user.feishu_open_id, task, reason)
    if body.action in data_tasks.DATA_ACTIONS and body.status == "action_received":
        run_monitor.notify(current_user, task, "action_received")
    if (body.action == "restart_lower_bs" and task.status == "action_received"
            and latest_payload(db, task.id, "task_started").get("monitor_protocol") == 1):
        run_monitor.notify(current_user, task, "action_received")
    if body.action in ("restart_lower_bs", "abort", "ignore") and not command.get("data_task"):
        message_id = _latest_card_message_id(db, task.id)
        if message_id:
            try:
                patch_failure_card_receipt(
                    message_id,
                    task,
                    current_user,
                    db.get(Agent, task.agent_id),
                    _latest_diagnosis(db, task.id),
                    action=body.action,
                    status=task.status,
                    detail=detail,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Patch failure card receipt failed: %s", type(exc).__name__)
    return {"task_id": task.id, "status": task.status}
