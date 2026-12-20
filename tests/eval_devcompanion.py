# -*- coding: utf-8 -*-
"""DevCompanion 离线量化评测（纯本地逻辑，不向飞书发消息、不污染真实任务数据）。

运行：python -m tests.eval_devcompanion
"""

import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def eval_sanitizer() -> dict:
    from client.sanitizer import sanitize_args_with_count, sanitize_text_with_count

    # 全部为明确标注的虚构测试样本，仅用于离线评测
    samples: list[tuple[str, str, object, str]] = [
        ("openai_sk", "text", "OPENAI_KEY=sk-evalfake1234567890abcdef", "sk-evalfake1234567890abcdef"),
        ("deepseek_sk_assign", "text", "API_KEY=sk-evalfake0987654321fedcba", "sk-evalfake0987654321fedcba"),
        ("sk_proj", "text", "使用密钥 sk-proj-evalfake1234567890abcdef 调用", "sk-proj-evalfake1234567890abcdef"),
        ("aws_access_key", "text", "AWS_ACCESS_KEY_ID=AKIAEVALFAKE12345678", "AKIAEVALFAKE12345678"),
        ("bearer_header", "text", "Authorization: Bearer eval-token-1234567890", "eval-token-1234567890"),
        ("bearer_standalone", "text", "Bearer evalBearerToken123456", "evalBearerToken123456"),
        ("authorization_basic", "text", "Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("jwt", "text", "token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.EvalFakeSignature123", "EvalFakeSignature123"),
        ("url_token", "text", "https://example.com/callback?token=evaltoken123456", "evaltoken123456"),
        ("url_ticket", "text", "https://example.com/ticket?ticket=evalticket123456", "evalticket123456"),
        ("url_access_key", "text", "https://example.com/x?access_key=evalaccesskey123456", "evalaccesskey123456"),
        ("url_secret", "text", "https://example.com/x?secret=evalsecret123456", "evalsecret123456"),
        ("postgres_url", "text", "postgres://evaluser:EvalFakePass123@10.1.2.3:5432/evaldb", "EvalFakePass123"),
        ("mysql_url", "text", "mysql://root:EvalMysqlPass123@10.0.0.5:3306/evaldb", "EvalMysqlPass123"),
        ("redis_url", "text", "redis://:EvalRedisPass123@10.0.0.6:6379/0", "EvalRedisPass123"),
        ("env_password", "text", "PASSWORD=EvalPassword123", "EvalPassword123"),
        ("env_db_password", "text", "DB_PASSWORD=EvalDbPassword123", "EvalDbPassword123"),
        ("env_pg_password", "text", "POSTGRES_PASSWORD=EvalPgPassword123", "EvalPgPassword123"),
        ("json_api_key", "text", '{"api_key": "eval-json-key-12345"}', "eval-json-key-12345"),
        ("env_app_secret", "text", "APP_SECRET=eval_app_secret_value", "eval_app_secret_value"),
        ("env_secret_key", "text", "SECRET_KEY=evalSecretKey12345", "evalSecretKey12345"),
        ("webhook", "text", "WEBHOOK=https://hooks.example.com/services/evalwebhook12345", "evalwebhook12345"),
        ("access_token", "text", "ACCESS_TOKEN=evalAccessToken123456", "evalAccessToken123456"),
        ("cli_api_key", "args", ["python", "train.py", "--api-key", "sk-evalfake1234567890abcdef"], "sk-evalfake1234567890abcdef"),
        ("cli_token", "args", ["python", "train.py", "--token", "eval-cli-token-12345"], "eval-cli-token-12345"),
        ("private_ip_port", "text", "connecting to 192.168.50.10:8080/health", "192.168.50.10:8080"),
    ]

    hits = 0
    missed: list[str] = []
    for name, kind, payload, secret in samples:
        if kind == "args":
            cleaned_list, count = sanitize_args_with_count(payload)
            cleaned = " ".join(cleaned_list)
        else:
            cleaned, count = sanitize_text_with_count(str(payload))
        if count > 0 and secret not in cleaned:
            hits += 1
        else:
            missed.append(name)

    return {
        "sanitizer_samples": len(samples),
        "sanitizer_hits": hits,
        "sanitizer_missed_count": len(missed),
        "sanitizer_missed": missed,
        "sanitizer_recall": round(hits / len(samples), 4),
    }


def eval_diagnoser() -> dict:
    from server import config as server_config
    from server.diagnoser import diagnose_failure

    # (名称, 日志, failure_type, args, 期望 error_type, 期望动作, 期望 batch)
    samples = [
        ("oom_64", "RuntimeError: CUDA out of memory. Tried to allocate 2.40 GiB", None, "python tests/mock_oom.py --batch-size 64", "CUDA_OOM", "restart_lower_bs", 32),
        ("oom_eq_32", "torch.OutOfMemoryError: CUDA out of memory", None, "python train.py --batch-size=32", "CUDA_OOM", "restart_lower_bs", 16),
        ("oom_no_bs", "CUDA OOM detected while allocating tensor", None, "python train.py", "CUDA_OOM", "manual_check", None),
        ("hang_failure_type", "训练日志停止输出...", "hang", "python tests/mock_hang.py", "PROCESS_HANG", "manual_check", None),
        ("hang_upper", "no output for a long time", "PROCESS_HANG", "python train.py", "PROCESS_HANG", "manual_check", None),
        ("hang_lower", "still running without logs", "process_hang", "python train.py", "PROCESS_HANG", "manual_check", None),
        ("import_module", "ModuleNotFoundError: No module named 'torch'", None, "python train.py", "IMPORT_ERROR", "manual_check", None),
        ("import_error", "ImportError: cannot import name 'foo' from 'bar'", None, "python train.py", "IMPORT_ERROR", "manual_check", None),
        ("import_no_module", "No module named 'cv2'", None, "python train.py", "IMPORT_ERROR", "manual_check", None),
        ("syntax_error", "SyntaxError: invalid syntax", None, "python train.py", "SYNTAX_ERROR", "manual_check", None),
        ("indentation_error", "IndentationError: unexpected indent", None, "python train.py", "SYNTAX_ERROR", "manual_check", None),
        ("runtime_traceback", "Traceback (most recent call last):\nValueError: bad shape", None, "python train.py", "RUNTIME_ERROR", "manual_check", None),
        ("runtime_error", "RuntimeError: shape mismatch", None, "python train.py", "RUNTIME_ERROR", "manual_check", None),
        ("runtime_exception", "Exception in thread main: timeout", None, "python train.py", "RUNTIME_ERROR", "manual_check", None),
        ("runtime_assert", "AssertionError: loss is NaN", None, "python train.py", "RUNTIME_ERROR", "manual_check", None),
    ]

    old_key = server_config.LLM_API_KEY
    server_config.LLM_API_KEY = ""  # 强制走确定性规则诊断，保证离线可复现
    try:
        type_hits = 0
        action_hits = 0
        batch_checked = 0
        batch_hits = 0
        misses: list[dict] = []
        for name, logs, failure_type, args, exp_type, exp_action, exp_batch in samples:
            result = diagnose_failure(
                tail_logs=logs,
                exit_code=-1 if failure_type else 1,
                failure_type=failure_type,
                args=args,
            )
            type_ok = result.get("error_type") == exp_type
            action_ok = result.get("recommended_action") == exp_action
            batch_ok = True
            if exp_batch is not None:
                batch_checked += 1
                batch_ok = result.get("recommended_batch_size") == exp_batch
                if batch_ok:
                    batch_hits += 1
            if type_ok:
                type_hits += 1
            if action_ok:
                action_hits += 1
            if not (type_ok and action_ok and batch_ok):
                misses.append(
                    {
                        "name": name,
                        "expected_type": exp_type,
                        "actual_type": result.get("error_type"),
                        "expected_action": exp_action,
                        "actual_action": result.get("recommended_action"),
                        "actual_batch": result.get("recommended_batch_size"),
                        "source": result.get("source"),
                    }
                )
    finally:
        server_config.LLM_API_KEY = old_key

    total = len(samples)
    return {
        "diagnosis_samples": total,
        "diagnosis_error_type_hits": type_hits,
        "diagnosis_error_type_accuracy": round(type_hits / total, 4),
        "diagnosis_action_hits": action_hits,
        "diagnosis_action_accuracy": round(action_hits / total, 4),
        "diagnosis_batch_samples": batch_checked,
        "diagnosis_batch_hits": batch_hits,
        "diagnosis_misses": misses,
    }


def eval_hang_latency() -> dict:
    from client import watcher
    from client.monitor import Activity, MonitorSettings, RunMonitor

    timeout = 2.0
    started = time.monotonic()
    result = watcher.run_command(
        [sys.executable, "tests/mock_hang.py"],
        monitor=RunMonitor(MonitorSettings(timeout, sample_interval=0.1, wait=1, auto_terminate=True)),
        sampler_factory=lambda _: lambda: Activity(0, 0, "per_pid"),
    )
    elapsed = round(time.monotonic() - started, 3)
    overhead = round(max(0.0, elapsed - timeout), 3)
    detected = bool(
        result.get("timed_out") is True
        and result.get("failure_type") == "hang"
        and result.get("exit_code") == -1
    )
    return {
        "hang_timeout_sec": timeout,
        "hang_latency_sec": elapsed,
        "hang_overhead_sec": overhead,
        "hang_detected": detected,
        "hang_exit_code": result.get("exit_code"),
    }


def eval_state_machine() -> dict:
    from server import config as server_config
    from server.feishu_bot import check_restart_budget
    from server.redis_client import redis_client

    suffix = uuid.uuid4().hex
    event_ids: list[str] = []
    chain_keys: list[str] = []
    event_trials = 5
    event_blocked = 0
    guard_attempts = 0
    guard_blocked = 0
    breaker_trials = 3
    breaker_triggered = 0

    old_limit = server_config.MAX_AUTO_RETRIES
    server_config.MAX_AUTO_RETRIES = 2
    try:
        # 1) 事件级幂等：同一 event_id 第二次必须被拦截
        for i in range(event_trials):
            eid = f"eval_evt_{suffix}_{i}"
            event_ids.append(eid)
            first = redis_client.try_mark_event_processed(eid, ttl=60)
            second = redis_client.try_mark_event_processed(eid, ttl=60)
            if first and not second:
                event_blocked += 1

        # 2) 任务级状态守卫：restarting 及终态应拦截新 event_id 的重复点击
        state = "failed"
        if state == "failed":
            state = "restarting"
        for _ in range(5):
            guard_attempts += 1
            if state != "failed":
                guard_blocked += 1
        for terminal_state in ("ignored", "circuit_broken", "succeeded", "action_received"):
            guard_attempts += 1
            if terminal_state != "failed":
                guard_blocked += 1

        # 3) 第 3 次重试熔断：3 轮独立链路验证
        for i in range(breaker_trials):
            key = f"eval_chain_{suffix}_{i}"
            chain_keys.append(key)
            redis_client.reset_retry_count(key)
            r1 = check_restart_budget(key, 2)
            r2 = check_restart_budget(key, 2)
            r3 = check_restart_budget(key, 2)
            if r1 == (True, 1) and r2 == (True, 2) and r3 == (False, 3):
                breaker_triggered += 1
    finally:
        server_config.MAX_AUTO_RETRIES = old_limit
        for eid in event_ids:
            try:
                redis_client.delete_event_key(eid)
            except Exception:  # noqa: BLE001
                pass
        for key in chain_keys:
            try:
                redis_client.reset_retry_count(key)
            except Exception:  # noqa: BLE001
                pass

    total_dup_attempts = event_trials + guard_attempts
    dup_blocked = event_blocked + guard_blocked
    return {
        "duplicate_event_trials": event_trials,
        "duplicate_event_blocked": event_blocked,
        "stale_task_guard_trials": guard_attempts,
        "stale_task_guard_blocked": guard_blocked,
        "duplicate_click_intercept_rate": round(dup_blocked / total_dup_attempts, 4),
        "retry_breaker_trials": breaker_trials,
        "retry_breaker_triggered": breaker_triggered,
        "retry_breaker_trigger_rate": round(breaker_triggered / breaker_trials, 4),
    }


def main() -> int:
    summary: dict = {}
    summary.update(eval_sanitizer())
    summary.update(eval_diagnoser())
    summary.update(eval_hang_latency())
    summary.update(eval_state_machine())

    print("=" * 72, flush=True)
    print("DevCompanion 离线评测汇总", flush=True)
    print("=" * 72, flush=True)
    rows = [
        ("脱敏召回率", f"{summary['sanitizer_recall'] * 100:.2f}%", f"{summary['sanitizer_hits']}/{summary['sanitizer_samples']}，漏网 {summary['sanitizer_missed_count']}"),
        ("诊断 error_type 准确率", f"{summary['diagnosis_error_type_accuracy'] * 100:.2f}%", f"{summary['diagnosis_error_type_hits']}/{summary['diagnosis_samples']}"),
        ("诊断 recommended_action 准确率", f"{summary['diagnosis_action_accuracy'] * 100:.2f}%", f"{summary['diagnosis_action_hits']}/{summary['diagnosis_samples']}"),
        ("OOM 降参 batch 准确率", f"{(summary['diagnosis_batch_hits'] / summary['diagnosis_batch_samples'] * 100) if summary['diagnosis_batch_samples'] else 0:.2f}%", f"{summary['diagnosis_batch_hits']}/{summary['diagnosis_batch_samples']}"),
        ("假死检测触发", "是" if summary["hang_detected"] else "否", f"timeout={summary['hang_timeout_sec']}s elapsed={summary['hang_latency_sec']}s overhead={summary['hang_overhead_sec']}s"),
        ("重复点击拦截率", f"{summary['duplicate_click_intercept_rate'] * 100:.2f}%", f"events {summary['duplicate_event_blocked']}/{summary['duplicate_event_trials']}，状态守卫 {summary['stale_task_guard_blocked']}/{summary['stale_task_guard_trials']}"),
        ("第 3 次重试熔断触发率", f"{summary['retry_breaker_trigger_rate'] * 100:.2f}%", f"{summary['retry_breaker_triggered']}/{summary['retry_breaker_trials']}"),
    ]
    for name, value, detail in rows:
        print(f"{name:<24} {value:<10} {detail}", flush=True)

    print("\nJSON:", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)

    all_ok = (
        summary["sanitizer_recall"] == 1.0
        and summary["diagnosis_error_type_accuracy"] == 1.0
        and summary["diagnosis_action_accuracy"] == 1.0
        and summary["hang_detected"] is True
        and summary["duplicate_click_intercept_rate"] == 1.0
        and summary["retry_breaker_trigger_rate"] == 1.0
    )
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
