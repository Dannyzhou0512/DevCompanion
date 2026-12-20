# -*- coding: utf-8 -*-
"""第 5 轮本地单元自检：熔断 abort 通知、Outbox 补发、配置读取与无泄漏。"""

import contextlib
import importlib
import io
import json
import os
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PASSED = 0
FAILED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"[PASS] {name}", flush=True)
    else:
        FAILED += 1
        suffix = f" - {detail}" if detail else ""
        print(f"[FAIL] {name}{suffix}", flush=True)


class _FakeSession:
    def __init__(self, task, user, agent, diagnosis):
        self.task = task
        self.user = user
        self.agent = agent
        self.diagnosis = diagnosis
        self.events = []
        self._scalar_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, model, ident, with_for_update=False):
        from server.models import Agent, Task, User

        if model is Task and ident == getattr(self.task, "id", None):
            return self.task
        if model is User and ident == getattr(self.task, "user_id", None):
            return self.user
        if model is Agent and ident == getattr(self.task, "agent_id", None):
            return self.agent
        return None

    def scalar(self, stmt):
        self._scalar_calls += 1
        if self._scalar_calls == 2 and self.diagnosis is not None:
            return SimpleNamespace(payload={"diagnosis": self.diagnosis})
        return None

    def add(self, obj):
        self.events.append(obj)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def _card_event(event_id: str, open_id: str, value: dict):
    return SimpleNamespace(
        header=SimpleNamespace(event_id=event_id),
        token=None,
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id=open_id),
            action=SimpleNamespace(value=value),
        ),
    )


def test_circuit_breaker_pushes_abort() -> None:
    from server import config as server_config
    from server import feishu_bot
    from server.redis_client import redis_client

    suffix = uuid.uuid4().hex
    task_id = f"test5_task_{suffix}"
    agent_id = f"test5_agent_{suffix}"
    event_id = f"test5_evt_{suffix}"
    task = SimpleNamespace(
        id=task_id,
        user_id=1,
        agent_id=agent_id,
        task_name="mock_oom.py",
        exit_code=1,
        args="python tests/mock_oom.py --batch-size 32",
        tail_logs="RuntimeError: CUDA out of memory",
        retry_count=2,
        status="failed",
        summary="[CUDA_OOM] 显存不足",
    )
    user = SimpleNamespace(id=1, username="alice", feishu_open_id="ou_test_alice", is_active=True)
    agent = SimpleNamespace(id=agent_id, agent_name="alice-agent", hostname="host-a")
    diag = {
        "error_type": "CUDA_OOM",
        "root_cause": "显存不足（CUDA OOM）",
        "suggestion": "降低 batch-size",
        "recommended_action": "restart_lower_bs",
        "recommended_batch_size": 16,
        "source": "rule_fallback",
    }
    session = _FakeSession(task, user, agent, diag)

    old_session_local = feishu_bot.SessionLocal
    old_archive = feishu_bot.enqueue_task_archive
    old_limit = server_config.MAX_AUTO_RETRIES
    archive_calls = []
    try:
        feishu_bot.SessionLocal = lambda: session
        feishu_bot.enqueue_task_archive = lambda *args, **kwargs: archive_calls.append(args)
        server_config.MAX_AUTO_RETRIES = 2
        redis_client.reset_retry_count(task_id)
        redis_client.delete_command_queue(agent_id, task_id)
        redis_client.delete_event_key(event_id)
        redis_client.incr_retry_count(task_id)
        redis_client.incr_retry_count(task_id)

        resp = feishu_bot._handle_card_action(
            _card_event(
                event_id,
                "ou_test_alice",
                {
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "action": "restart_lower_bs",
                    "target_batch_size": 16,
                },
            )
        )
        cmd = redis_client.pop_command(agent_id, task_id)
        check(
            "熔断时向客户端队列推送 abort(reason=circuit_broken)",
            isinstance(cmd, dict)
            and cmd.get("action") == "abort"
            and cmd.get("reason") == "circuit_broken"
            and cmd.get("task_id") == task_id,
            f"cmd={cmd}",
        )
        card_data = resp.card.data if resp.card else None
        card_text = json.dumps(card_data, ensure_ascii=False) if isinstance(card_data, dict) else ""
        check(
            "熔断时任务状态置 circuit_broken、刷新橙色卡片并归档",
            task.status == "circuit_broken"
            and isinstance(card_data, dict)
            and card_data.get("header", {}).get("title", {}).get("content")
            == "任务已熔断（需人工介入）"
            and "最大自动重试次数" in card_text
            and len(archive_calls) == 1,
            f"status={task.status}, archive={archive_calls}",
        )
    finally:
        feishu_bot.SessionLocal = old_session_local
        feishu_bot.enqueue_task_archive = old_archive
        server_config.MAX_AUTO_RETRIES = old_limit
        redis_client.reset_retry_count(task_id)
        redis_client.delete_command_queue(agent_id, task_id)
        redis_client.delete_event_key(event_id)


class _FakeResponse:
    def __init__(self, data=None, status_code=200):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = json.dumps(self._data, ensure_ascii=False)

    def json(self):
        return self._data


class _FakeHttpClient:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, headers=None, json=None):
        self.calls.append(("POST", url, json))
        if url.endswith("/api/v1/agents/register"):
            return _FakeResponse({"agent_id": "agent-test-1"})
        if url.endswith("/api/v1/tasks/start"):
            return _FakeResponse({"task_id": "task-test-1", "status": "running", "root_task_id": "task-test-1"})
        if url.endswith("/api/v1/tasks/task-test-1/finish"):
            return _FakeResponse(
                {"status": "failed", "awaiting_command": True, "notify_status": "sent"}
            )
        if url.endswith("/api/v1/tasks/task-test-1/action_result"):
            return _FakeResponse({"task_id": "task-test-1", "status": "circuit_broken"})
        return _FakeResponse({"detail": "unexpected"}, 500)

    def get(self, url, headers=None, params=None):
        self.calls.append(("GET", url, None))
        if url.endswith("/api/v1/agents/agent-test-1/commands"):
            return _FakeResponse(
                {
                    "command": {
                        "task_id": "task-test-1",
                        "command_id": "cmd-test",
                        "expires_at": time.time() + 60,
                        "action": "abort",
                        "reason": "circuit_broken",
                        "requested_at": "2026-01-01T00:00:00+00:00",
                    }
                }
            )
        return _FakeResponse({"detail": "unexpected"}, 500)


def test_client_handles_abort_and_exits() -> None:
    from client import cli

    fake_cfg = SimpleNamespace(
        server_url="http://127.0.0.1:8000",
        api_token="fake-test-token",
        agent_name="test-agent",
        hostname="test-host",
    )
    fake_http = _FakeHttpClient()

    old_load = cli.load_config
    old_httpx = cli.httpx
    old_run = cli.watcher.run_command
    old_heartbeat = cli._start_heartbeat
    output = io.StringIO()
    try:
        cli.load_config = lambda: fake_cfg
        cli.httpx = SimpleNamespace(Client=lambda timeout=15.0: fake_http)
        cli.watcher.run_command = lambda cmd, hang_timeout=None, **kwargs: {
            "exit_code": 1,
            "duration_sec": 0.1,
            "tail_logs": "RuntimeError: CUDA out of memory",
            "timed_out": False,
            "failure_type": None,
        }
        cli._start_heartbeat = lambda cfg, agent_id: None
        with contextlib.redirect_stdout(output):
            rc = cli.main(["run", "--", "python", "fake_task.py"])
    finally:
        cli.load_config = old_load
        cli.httpx = old_httpx
        cli.watcher.run_command = old_run
        cli._start_heartbeat = old_heartbeat

    text = output.getvalue()
    action_calls = [
        payload
        for method, url, payload in fake_http.calls
        if method == "POST" and url.endswith("/action_result")
    ]
    check(
        "client 收到 abort 后上报 action_result 并以约定非零退出码退出",
        rc == cli.CIRCUIT_BROKEN_EXIT_CODE
        and rc != 0
        and "服务端已触发熔断，终止等待并退出" in text
        and len(action_calls) == 1
        and action_calls[0].get("action") == "abort"
        and action_calls[0].get("status") == "circuit_broken",
        f"rc={rc}, action_calls={action_calls}, output={text[-200:]}",
    )


class _FakeOutboxSession:
    def __init__(self, rows):
        self.rows = rows
        self.commits = 0
        self.rollbacks = 0

    def scalar(self, stmt):
        params = stmt.compile().params
        due = next(value for value in params.values() if isinstance(value, float))
        max_attempts = params["attempts_1"]
        return next((row for row in self.rows
                     if row.status in ("pending", "failed")
                     and row.attempts < max_attempts
                     and row.fields_json.get("_dc_retry_at", 0) <= due), None)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_outbox_worker_once_logic() -> None:
    from server import outbox_worker
    from datetime import datetime, timezone

    created = datetime.now(timezone.utc)
    row_ok = SimpleNamespace(
        id=101,
        task_id="task-ok",
        fields_json={"任务名": "ok.py"},
        status="pending",
        attempts=1,
        last_error="old error",
        created_at=created,
        sent_at=None,
    )
    row_fail = SimpleNamespace(
        id=102,
        task_id="task-fail",
        fields_json={"任务名": "fail.py"},
        status="pending",
        attempts=1,
        last_error=None,
        created_at=created,
        sent_at=None,
    )
    db = _FakeOutboxSession([row_ok, row_fail])

    def sender(fields):
        if fields.get("任务名") == "ok.py":
            return True, None
        return False, "simulated feishu error"

    stats = outbox_worker.process_outbox_batch(db, max_attempts=3, limit=10, sender=sender)
    check(
        "Outbox 单次补发：成功置 sent、失败置 pending 并累计 attempts/last_error",
        stats == {"scanned": 2, "sent": 1, "failed": 1, "skipped": 0, "max_reached": 0}
        and row_ok.status == "sent"
        and row_ok.attempts == 2
        and row_ok.last_error is None
        and row_ok.sent_at is not None
        and row_fail.status == "pending"
        and row_fail.attempts == 2
        and row_fail.last_error == "simulated feishu error"
        and db.commits == 2,
        f"stats={stats}, ok={row_ok.__dict__}, fail={row_fail.__dict__}",
    )

    db.rows = [row_fail]
    stats2 = outbox_worker.process_outbox_batch(
        db, max_attempts=3, limit=10, sender=lambda fields: (False, "still failing"), now=time.time() + 600
    )
    check(
        "Outbox 达到最大重试次数后停止补发并标记 failed（避免死循环）",
        stats2 == {"scanned": 1, "sent": 0, "failed": 1, "skipped": 0, "max_reached": 1}
        and row_fail.status == "failed"
        and row_fail.attempts == 3
        and row_ok.attempts == 2,
        f"stats2={stats2}, fail={row_fail.__dict__}",
    )

    # 退避逻辑：失败后写入 retry_after，未到期记录被跳过
    row_backoff = SimpleNamespace(
        id=103,
        task_id="task-backoff",
        fields_json={"任务名": "backoff.py"},
        status="pending",
        attempts=1,
        last_error=None,
        created_at=created,
        sent_at=None,
    )
    db2 = _FakeOutboxSession([row_backoff])
    s1 = outbox_worker.process_outbox_batch(
        db2,
        max_attempts=5,
        sender=lambda fields: (False, "fail"),
        now=100.0,
    )
    s2 = outbox_worker.process_outbox_batch(
        db2,
        max_attempts=5,
        sender=lambda fields: (True, None),
        now=110.0,
    )
    check(
        "Outbox 失败退避：未到下次重试时间时跳过该记录",
        s1["failed"] == 1
        and row_backoff.fields_json["_dc_retry_at"] == 160
        and s2["scanned"] == 0
        and s2["sent"] == 0
        and row_backoff.attempts == 2,
        f"s1={s1}, s2={s2}, retry_at={row_backoff.fields_json.get('_dc_retry_at')}",
    )


def test_config_loads_llm_and_no_leak() -> None:
    import server.config as cfg

    keys = ["LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "MAX_AUTO_RETRIES"]
    old_env = {key: os.environ.get(key) for key in keys}
    fake_key = "sk-config-eval-fake-1234567890"
    try:
        os.environ["LLM_API_KEY"] = fake_key
        os.environ["LLM_BASE_URL"] = "http://127.0.0.1:11434/v1"
        os.environ["LLM_MODEL"] = "eval-model"
        os.environ["MAX_AUTO_RETRIES"] = "4"
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            importlib.reload(cfg)
        check(
            "config 正确读取 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL / MAX_AUTO_RETRIES",
            cfg.LLM_API_KEY == fake_key
            and cfg.LLM_BASE_URL == "http://127.0.0.1:11434/v1"
            and cfg.LLM_MODEL == "eval-model"
            and cfg.MAX_AUTO_RETRIES == 4,
            f"key_len={len(cfg.LLM_API_KEY)}, base={cfg.LLM_BASE_URL}, model={cfg.LLM_MODEL}, retries={cfg.MAX_AUTO_RETRIES}",
        )
        check(
            "config 加载过程不向 stdout/stderr 泄漏 LLM_API_KEY",
            fake_key not in captured.getvalue(),
            f"captured={captured.getvalue()[:200]}",
        )
    finally:
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(cfg)


def main() -> int:
    tests = [
        test_circuit_breaker_pushes_abort,
        test_client_handles_abort_and_exits,
        test_outbox_worker_once_logic,
        test_config_loads_llm_and_no_leak,
    ]
    for test in tests:
        try:
            test()
        except Exception as exc:  # noqa: BLE001
            global FAILED
            FAILED += 1
            print(f"[FAIL] {test.__name__} 抛出异常：{type(exc).__name__}: {exc}", flush=True)

    print(f"\n汇总：PASS={PASSED}，FAIL={FAILED}", flush=True)
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
