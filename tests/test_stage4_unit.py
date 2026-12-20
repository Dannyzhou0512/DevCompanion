# -*- coding: utf-8 -*-
"""第 4 轮本地单元自检：脱敏 / 降参改写 / 假死检测 / 诊断降级 / 熔断 / 卡片构建。"""

import json
import re
import subprocess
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


def test_sanitizer() -> None:
    from client.sanitizer import sanitize_args_with_count, sanitize_text_with_count

    proc = subprocess.run(
        [sys.executable, "tests/mock_secret.py"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    raw = (proc.stdout or "") + "\n" + (proc.stderr or "")
    cleaned, count = sanitize_text_with_count(raw)
    # 从靶子脚本输出中动态提取敏感串，避免在源码中硬编码假密钥字面量
    forbidden = re.findall(
        r"sk-[A-Za-z0-9_-]+|postgres://[^\s]+|\b192\.168\.\d+\.\d+:\d+\b|[A-Za-z]+Pass\d+",
        raw,
    )
    remaining = [item for item in forbidden if item in cleaned]
    check(
        "mock_secret 输出脱敏后不含原始敏感串且 redacted_count > 0",
        bool(forbidden) and not remaining and count > 0,
        f"remaining={remaining}, count={count}",
    )

    fake_cli_key = "sk-" + "evalfake" + "1234"
    fake_cli_token = "evaltoken" + "12345678"
    args_raw = [
        "python",
        "train.py",
        "--api-key",
        fake_cli_key,
        f"--token={fake_cli_token}",
        "--batch-size",
        "64",
    ]
    args_clean, arg_count = sanitize_args_with_count(args_raw)
    args_text = " ".join(args_clean)
    check(
        "sanitize_args 脱敏 CLI 形式密钥并保留普通参数",
        fake_cli_key not in args_text
        and fake_cli_token not in args_text
        and "64" in args_clean
        and arg_count > 0,
        f"args_clean={args_clean}, count={arg_count}",
    )

    fake_bearer = "abc" + "defghijklmnopqrstuvwxyz"
    fake_aws = "AKIA" + "ABCDEFGHIJKLMNOP"
    fake_jwt_sig = "signature" + "value123"
    extra = (
        f"Authorization: Bearer {fake_bearer} "
        f"{fake_aws} url?token=abc123 "
        f"eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.{fake_jwt_sig}"
    )
    extra_clean, extra_count = sanitize_text_with_count(extra)
    check(
        "Bearer/AWS/URL token/JWT 模式均被脱敏",
        fake_bearer not in extra_clean
        and fake_aws not in extra_clean
        and "abc123" not in extra_clean
        and fake_jwt_sig not in extra_clean
        and extra_count > 0,
        f"clean={extra_clean}, count={extra_count}",
    )


def test_rewrite_batch_size() -> None:
    from client.cli import rewrite_batch_size

    cmd, old, new = rewrite_batch_size(["python", "tests/mock_oom.py", "--batch-size", "64"])
    check(
        "rewrite_batch_size 空格形式 64 -> 32",
        old == 64 and new == 32 and cmd[-1] == "32",
        f"cmd={cmd}, old={old}, new={new}",
    )

    cmd2, old2, new2 = rewrite_batch_size(["python", "tests/mock_oom.py", "--batch-size=16"])
    check(
        "rewrite_batch_size 等号形式 16 -> 8",
        old2 == 16 and new2 == 8 and "--batch-size=8" in cmd2,
        f"cmd={cmd2}, old={old2}, new={new2}",
    )

    cmd3, old3, new3 = rewrite_batch_size(["python", "tests/mock_oom.py", "--batch-size", "1"])
    check(
        "rewrite_batch_size 最小值为 1 不再降低",
        old3 == 1 and new3 == 1 and cmd3[-1] == "1",
        f"cmd={cmd3}, old={old3}, new={new3}",
    )

    cmd4, old4, new4 = rewrite_batch_size(["python", "tests/mock_oom.py", "--batch-size", "2"])
    check(
        "rewrite_batch_size 2 -> 1",
        old4 == 2 and new4 == 1 and cmd4[-1] == "1",
        f"cmd={cmd4}, old={old4}, new={new4}",
    )

    cmd5, old5, new5 = rewrite_batch_size(["python", "tests/mock_oom.py"])
    check(
        "rewrite_batch_size 无 --batch-size 时保持不变",
        old5 is None and new5 is None and cmd5 == ["python", "tests/mock_oom.py"],
        f"cmd={cmd5}, old={old5}, new={new5}",
    )

    cmd6, old6, new6 = rewrite_batch_size(
        ["python", "tests/mock_oom.py", "--batch-size", "64"], 20
    )
    check(
        "rewrite_batch_size 支持显式 target_batch_size",
        old6 == 64 and new6 == 20 and cmd6[-1] == "20",
        f"cmd={cmd6}, old={old6}, new={new6}",
    )


def test_watcher_hang() -> None:
    from client import watcher
    from client.monitor import Activity, MonitorSettings, RunMonitor

    started = time.monotonic()
    result = watcher.run_command(
        [sys.executable, "tests/mock_hang.py"],
        monitor=RunMonitor(MonitorSettings(3, sample_interval=0.1, wait=1, auto_terminate=True)),
        sampler_factory=lambda _: lambda: Activity(0, 0, "per_pid"),
    )
    elapsed = time.monotonic() - started
    check(
        "watcher 假死检测及时返回 timed_out/failure_type=hang/exit_code=-1",
        result.get("timed_out") is True
        and result.get("failure_type") == "hang"
        and result.get("exit_code") == -1
        and elapsed < 15,
        f"result={result}, elapsed={elapsed:.2f}s",
    )


def test_diagnoser_fallback() -> None:
    from server import config as server_config
    from server.diagnoser import diagnose_failure

    old_key = server_config.LLM_API_KEY
    server_config.LLM_API_KEY = ""
    try:
        oom = diagnose_failure(
            tail_logs=(
                "Traceback (most recent call last):\n"
                "RuntimeError: CUDA out of memory. Tried to allocate 2.40 GiB "
                "(GPU 0; 8.00 GiB total capacity)"
            ),
            exit_code=1,
            args="python tests/mock_oom.py --batch-size 64",
        )
        check(
            "无 LLM Key 降级 rule_fallback 并识别 CUDA_OOM(64 -> 32)",
            oom.get("source") == "rule_fallback"
            and oom.get("error_type") == "CUDA_OOM"
            and oom.get("recommended_batch_size") == 32
            and oom.get("recommended_action") == "restart_lower_bs",
            f"diag={oom}",
        )

        hang = diagnose_failure(
            tail_logs="[mock_hang] 开始训练，进入等待状态...",
            exit_code=-1,
            failure_type="hang",
            args="python tests/mock_hang.py",
        )
        check(
            "无 LLM Key 降级并识别 PROCESS_HANG 不建议降参",
            hang.get("source") == "rule_fallback"
            and hang.get("error_type") == "PROCESS_HANG"
            and hang.get("recommended_action") == "manual_check",
            f"diag={hang}",
        )

        imp = diagnose_failure(
            tail_logs="ModuleNotFoundError: No module named 'some_missing_pkg'",
            exit_code=1,
        )
        check(
            "规则识别 ModuleNotFoundError 为 IMPORT_ERROR",
            imp.get("error_type") == "IMPORT_ERROR",
            f"diag={imp}",
        )

        syn = diagnose_failure(tail_logs="SyntaxError: invalid syntax", exit_code=1)
        check(
            "规则识别 SyntaxError",
            syn.get("error_type") in ("SYNTAX_ERROR", "IMPORT_ERROR", "RUNTIME_ERROR"),
            f"diag={syn}",
        )

        from server.diagnoser import _scrub_for_llm

        scrubbed_url = _scrub_for_llm(
            "DatabaseError: could not connect to "
            "postgres://admin:SuperSecretPass123@10.0.0.12:5432/exp"
        )
        check(
            "诊断器脱敏占位符与日志一致（postgres://[REDACTED]）",
            "postgres://[REDACTED]" in scrubbed_url
            and "SuperSecretPass123" not in scrubbed_url
            and "[REDACTED_URL]" not in scrubbed_url,
            f"scrubbed={scrubbed_url}",
        )
    finally:
        server_config.LLM_API_KEY = old_key


def test_circuit_breaker() -> None:
    from server import config as server_config
    from server.feishu_bot import check_restart_budget
    from server.redis_client import redis_client

    chain_key = f"test_stage4_{uuid.uuid4().hex}"
    old_limit = server_config.MAX_AUTO_RETRIES
    server_config.MAX_AUTO_RETRIES = 2
    try:
        redis_client.reset_retry_count(chain_key)
        first = check_restart_budget(chain_key)
        second = check_restart_budget(chain_key)
        third = check_restart_budget(chain_key)
        check(
            "Redis 重试计数第 1/2 次允许、第 3 次触发熔断",
            first == (True, 1) and second == (True, 2) and third == (False, 3),
            f"results={[first, second, third]}",
        )
    finally:
        redis_client.reset_retry_count(chain_key)
        server_config.MAX_AUTO_RETRIES = old_limit

    still_exists = redis_client.client.exists(f"dc:retry:{chain_key}")
    check("临时 Redis 重试 Key 已清理", still_exists == 0, f"exists={still_exists}")


def test_feishu_card() -> None:
    from server.feishu_bot import MAX_TAIL_LOG_CHARS, _build_processed_card, build_failure_card

    diag = {
        "error_type": "CUDA_OOM",
        "root_cause": "显存不足（CUDA OOM），当前 batch-size=64 超出显存。",
        "suggestion": "将 --batch-size 从 64 降至 32 后重试。",
        "recommended_action": "restart_lower_bs",
        "recommended_batch_size": 32,
        "source": "rule_fallback",
    }
    task = SimpleNamespace(
        id="task-demo-1",
        agent_id="agent-demo-1",
        task_name="mock_oom.py",
        exit_code=1,
        args="python tests/mock_oom.py --batch-size 64",
        tail_logs=(
            'Traceback (most recent call last):\n'
            '  File "tests/mock_oom.py", line 23, in <module>\n'
            "RuntimeError: CUDA out of memory | API_KEY=[REDACTED]"
        ),
        retry_count=0,
        status="failed",
    )
    user = SimpleNamespace(username="alice")
    agent = SimpleNamespace(agent_name="alice-agent", hostname="host-a")
    card = build_failure_card(task, user, agent, diagnosis=diag, retry_count=0, max_retries=2)
    card_text = json.dumps(card, ensure_ascii=False)
    parsed_card = json.loads(card_text)
    buttons = [
        action
        for element in parsed_card.get("elements", [])
        if element.get("tag") == "action"
        for action in element.get("actions", [])
    ]
    has_restart_button = any(
        b.get("value", {}).get("action") == "restart_lower_bs"
        and b.get("value", {}).get("target_batch_size") == 32
        and "降参重启" in b.get("text", {}).get("content", "")
        and "64 -> 32" in b.get("text", {}).get("content", "")
        for b in buttons
    )
    check(
        "失败卡片 JSON 可序列化且包含诊断字段、脱敏文本与降参按钮",
        "CUDA_OOM" in card_text
        and "规则引擎" in card_text
        and "0/2" in card_text
        and "[REDACTED]" in card_text
        and "sk-proj-" not in card_text
        and has_restart_button,
        f"has_restart_button={has_restart_button}, buttons={buttons}",
    )
    long_task = SimpleNamespace(**vars(task))
    long_task.tail_logs = "omitted row\n" * 15 + "x" * 1400 + "\n" + task.tail_logs
    circuit_card = _build_processed_card(long_task, user, agent, diag, mode="circuit")
    failure_log = parsed_card["elements"][1]["text"]
    circuit_log = circuit_card["elements"][1]["text"]
    summary = circuit_log["content"].split("\n", 1)[1]
    check(
        "失败和熔断卡片按纯文本保留 <module>、换行和有界尾部",
        failure_log["tag"] == circuit_log["tag"] == "plain_text"
        and task.tail_logs in failure_log["content"]
        and task.tail_logs in summary
        and "&lt;module&gt;" not in json.dumps([failure_log, circuit_log])
        and summary.startswith("...\n")
        and "omitted row" not in summary
        and len(summary) == MAX_TAIL_LOG_CHARS,
        f"circuit_summary_chars={len(summary)}",
    )

    hang_diag = {
        "error_type": "PROCESS_HANG",
        "root_cause": "进程长时间无日志输出，判定为假死。",
        "suggestion": "人工排查阻塞点。",
        "recommended_action": "manual_check",
        "recommended_batch_size": None,
        "source": "rule_fallback",
    }
    card_hang = build_failure_card(
        task, user, agent, diagnosis=hang_diag, retry_count=0, max_retries=2
    )
    hang_text = json.dumps(card_hang, ensure_ascii=False)
    check(
        "假死卡片不提供降参按钮而提供人工排查/已阅",
        "人工排查/已阅" in hang_text and "降参重启（" not in hang_text,
        f"card={hang_text[:500]}",
    )

    circuit_task = SimpleNamespace(**{**task.__dict__, "status": "circuit_broken"})
    card_circuit = build_failure_card(
        circuit_task, user, agent, diagnosis=diag, retry_count=2, max_retries=2
    )
    circuit_text = json.dumps(card_circuit, ensure_ascii=False)
    check(
        "已熔断卡片转人工排查并标注原因",
        "人工排查/已阅" in circuit_text
        and "已熔断" in circuit_text
        and "降参重启（" not in circuit_text,
        f"card={circuit_text[:500]}",
    )


class _FakeSession:
    """仅用于卡片回调单元测试：不连接数据库、不修改 users 表。"""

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
        # 第 1 次来自 _resolve_chain_key，第 2 次来自 _latest_diagnosis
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


def _make_card_event(event_id: str, open_id: str, value: dict):
    return SimpleNamespace(
        header=SimpleNamespace(event_id=event_id),
        token=None,
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id=open_id),
            action=SimpleNamespace(value=value),
        ),
    )


def test_card_action_updates_and_guard() -> None:
    from server import config as server_config
    from server import feishu_bot
    from server.redis_client import redis_client

    old_session_local = feishu_bot.SessionLocal
    old_archive = feishu_bot.enqueue_task_archive
    old_limit = server_config.MAX_AUTO_RETRIES
    server_config.MAX_AUTO_RETRIES = 2

    archive_calls: list[tuple[str, str, str]] = []
    cleanup_event_ids: list[str] = []
    cleanup_agents: list[str] = []
    cleanup_retries: list[str] = []

    def fake_archive(db, task, *, action_text, status_label, diagnosis=None):
        archive_calls.append((task.id, action_text, status_label))

    try:
        feishu_bot.enqueue_task_archive = fake_archive
        suffix = uuid.uuid4().hex
        user = SimpleNamespace(id=1, username="alice", feishu_open_id="ou_test_alice", is_active=True)
        open_id = "ou_test_alice"

        # ---------- 场景 A：ignore / 人工排查已阅 ----------
        task_id = f"test_task_ignore_{suffix}"
        agent_id = f"test_agent_ignore_{suffix}"
        event_id = f"test_evt_ignore_{suffix}"
        cleanup_event_ids.append(event_id)
        cleanup_agents.append(agent_id)
        cleanup_retries.append(task_id)
        task = SimpleNamespace(
            id=task_id,
            user_id=1,
            agent_id=agent_id,
            task_name="mock_hang.py",
            exit_code=-1,
            args="python tests/mock_hang.py",
            tail_logs="[mock_hang] 开始训练，进入等待状态...",
            retry_count=0,
            status="failed",
            summary="[PROCESS_HANG] 进程长时间无日志输出",
        )
        agent = SimpleNamespace(id=agent_id, agent_name="alice-agent", hostname="host-a")
        hang_diag = {
            "error_type": "PROCESS_HANG",
            "root_cause": "进程长时间无日志输出，判定为假死。",
            "suggestion": "人工排查阻塞点。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }
        session = _FakeSession(task, user, agent, hang_diag)
        feishu_bot.SessionLocal = lambda: session
        redis_client.reset_retry_count(task_id)
        redis_client.delete_command_queue(agent_id, task_id)
        redis_client.delete_event_key(event_id)

        resp = feishu_bot._handle_card_action(
            _make_card_event(
                event_id,
                open_id,
                {"task_id": task_id, "agent_id": agent_id, "action": "ignore"},
            )
        )
        queue_cmd = redis_client.pop_command(agent_id, task_id)
        check(
            "ignore 动作向客户端队列推送 ignore 指令",
            isinstance(queue_cmd, dict)
            and queue_cmd.get("action") == "ignore"
            and queue_cmd.get("task_id") == task_id,
            f"queue_cmd={queue_cmd}",
        )
        card_data = resp.card.data if resp.card else None
        card_text = json.dumps(card_data, ensure_ascii=False) if isinstance(card_data, dict) else ""
        no_action_elem = isinstance(card_data, dict) and all(
            e.get("tag") != "action" for e in card_data.get("elements", [])
        )
        check(
            "ignore 卡片原地刷新为灰色已处理并保留诊断信息",
            task.status == "ignored"
            and resp.card is not None
            and resp.card.type == "raw"
            and isinstance(card_data, dict)
            and card_data.get("header", {}).get("template") == "grey"
            and card_data.get("header", {}).get("title", {}).get("content")
            == "任务已处理/已忽略"
            and "✅ 已确认人工排查/已忽略" in card_text
            and "PROCESS_HANG" in card_text
            and no_action_elem,
            f"card={card_text[:400]}",
        )

        # ---------- 场景 B：restart 原地刷新 + 任务级重复点击守卫 ----------
        task_id = f"test_task_restart_{suffix}"
        agent_id = f"test_agent_restart_{suffix}"
        evt1 = f"test_evt_restart1_{suffix}"
        evt2 = f"test_evt_restart2_{suffix}"
        cleanup_event_ids.extend([evt1, evt2])
        cleanup_agents.append(agent_id)
        cleanup_retries.append(task_id)
        task = SimpleNamespace(
            id=task_id,
            user_id=1,
            agent_id=agent_id,
            task_name="mock_oom.py",
            exit_code=1,
            args="python tests/mock_oom.py --batch-size 64",
            tail_logs=(
                'Traceback (most recent call last):\n'
                '  File "tests/mock_oom.py", line 23, in <module>\n'
                "RuntimeError: CUDA out of memory"
            ),
            retry_count=0,
            status="failed",
            summary="[CUDA_OOM] 显存不足",
        )
        oom_diag = {
            "error_type": "CUDA_OOM",
            "root_cause": "显存不足（CUDA OOM），当前 batch-size=64 超出显存。",
            "suggestion": "将 --batch-size 从 64 降至 32 后重试。",
            "recommended_action": "restart_lower_bs",
            "recommended_batch_size": 32,
            "source": "rule_fallback",
        }
        session = _FakeSession(task, user, agent, oom_diag)
        feishu_bot.SessionLocal = lambda: session
        redis_client.reset_retry_count(task_id)
        redis_client.delete_command_queue(agent_id, task_id)
        for evt in (evt1, evt2):
            redis_client.delete_event_key(evt)

        resp1 = feishu_bot._handle_card_action(
            _make_card_event(
                evt1,
                open_id,
                {
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "action": "restart_lower_bs",
                    "target_batch_size": 32,
                },
            )
        )
        cmd1 = redis_client.pop_command(agent_id, task_id)
        check(
            "restart 动作推送含目标 batch-size 与重试次数的指令",
            isinstance(cmd1, dict)
            and cmd1.get("action") == "restart_lower_bs"
            and cmd1.get("target_batch_size") == 32
            and cmd1.get("retry_count") == 1
            and cmd1.get("task_id") == task_id,
            f"cmd1={cmd1}",
        )
        card1 = resp1.card.data if resp1.card else None
        text1 = json.dumps(card1, ensure_ascii=False) if isinstance(card1, dict) else ""
        no_action1 = isinstance(card1, dict) and all(
            e.get("tag") != "action" for e in card1.get("elements", [])
        )
        check(
            "restart 卡片原地刷新并移除原按钮",
            isinstance(card1, dict)
            and card1.get("header", {}).get("title", {}).get("content")
            == "任务已下发重启"
            and "✅ 已下发降参重启指令（BS -> 32），重试 1/2" in text1
            and "CUDA_OOM" in text1
            and no_action1,
            f"card={text1[:400]}",
        )

        retry_before = int(redis_client.client.get(f"dc:retry:{task_id}") or 0)
        archive_before = len(archive_calls)
        resp2 = feishu_bot._handle_card_action(
            _make_card_event(
                evt2,
                open_id,
                {
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "action": "restart_lower_bs",
                    "target_batch_size": 32,
                },
            )
        )
        cmd_after = redis_client.pop_command(agent_id, task_id)
        retry_after = int(redis_client.client.get(f"dc:retry:{task_id}") or 0)
        check(
            "任务级状态守卫拦截重复点击且不重复推队列/递增重试/归档",
            resp2.toast is not None
            and resp2.toast.content == "该任务已处理，请勿重复操作"
            and (resp2.card is None or getattr(resp2.card, "type", None) is None)
            and cmd_after is None
            and retry_before == 1
            and retry_after == 1
            and task.retry_count == 1
            and task.status == "restarting"
            and len(archive_calls) == archive_before,
            f"toast={resp2.toast.content if resp2.toast else None}, "
            f"retry={retry_before}->{retry_after}, cmd_after={cmd_after}",
        )

        # ---------- 场景 C：触发熔断卡片原地刷新 ----------
        task_id = f"test_task_circuit_{suffix}"
        agent_id = f"test_agent_circuit_{suffix}"
        evt3 = f"test_evt_circuit_{suffix}"
        cleanup_event_ids.append(evt3)
        cleanup_agents.append(agent_id)
        cleanup_retries.append(task_id)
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
        session = _FakeSession(task, user, agent, oom_diag)
        feishu_bot.SessionLocal = lambda: session
        redis_client.reset_retry_count(task_id)
        redis_client.incr_retry_count(task_id)
        redis_client.incr_retry_count(task_id)
        redis_client.delete_command_queue(agent_id, task_id)
        redis_client.delete_event_key(evt3)

        resp3 = feishu_bot._handle_card_action(
            _make_card_event(
                evt3,
                open_id,
                {
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "action": "restart_lower_bs",
                    "target_batch_size": 16,
                },
            )
        )
        card3 = resp3.card.data if resp3.card else None
        text3 = json.dumps(card3, ensure_ascii=False) if isinstance(card3, dict) else ""
        no_action3 = isinstance(card3, dict) and all(
            e.get("tag") != "action" for e in card3.get("elements", [])
        )
        abort_cmd = redis_client.pop_command(agent_id, task_id)
        check(
            "触发熔断卡片原地刷新为橙色并移除降参按钮",
            task.status == "circuit_broken"
            and isinstance(abort_cmd, dict)
            and abort_cmd.get("action") == "abort"
            and abort_cmd.get("reason") == "circuit_broken"
            and isinstance(card3, dict)
            and card3.get("header", {}).get("template") == "orange"
            and card3.get("header", {}).get("title", {}).get("content")
            == "任务已熔断（需人工介入）"
            and "最大自动重试次数" in text3
            and no_action3,
            f"card={text3[:400]}, status={task.status}, abort_cmd={abort_cmd}",
        )
    finally:
        feishu_bot.SessionLocal = old_session_local
        feishu_bot.enqueue_task_archive = old_archive
        server_config.MAX_AUTO_RETRIES = old_limit
        for event_id in cleanup_event_ids:
            try:
                redis_client.delete_event_key(event_id)
            except Exception:  # noqa: BLE001
                pass
        for agent_id in cleanup_agents:
            try:
                redis_client.delete_command_queue(agent_id, task_id)
            except Exception:  # noqa: BLE001
                pass
        for task_id in cleanup_retries:
            try:
                redis_client.reset_retry_count(task_id)
            except Exception:  # noqa: BLE001
                pass


def main() -> int:
    tests = [
        test_sanitizer,
        test_rewrite_batch_size,
        test_watcher_hang,
        test_diagnoser_fallback,
        test_circuit_breaker,
        test_feishu_card,
        test_card_action_updates_and_guard,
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
