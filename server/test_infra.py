# -*- coding: utf-8 -*-
"""基础设施自检：PostgreSQL 连通性/表结构/演示账号 + Redis 封装方法。"""

import re
import sys
import uuid
import time

from sqlalchemy import inspect, select, text

import server.models  # noqa: F401
from server.config import AGENT_HEARTBEAT_TTL, EVENT_DEDUP_TTL
from server.db import SessionLocal, engine
from server.models import User
from server.redis_client import redis_client

EXPECTED_TABLES = {"users", "agents", "tasks", "task_events", "bitable_outbox"}
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class Checker:
    def __init__(self) -> None:
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        tag = "PASS" if ok else "FAIL"
        suffix = f" - {detail}" if detail else ""
        print(f"[{tag}] {name}{suffix}", flush=True)
        if not ok:
            self.failed += 1
        return ok


def main() -> int:
    c = Checker()

    # 1. PostgreSQL 连通性
    pg_ok = False
    try:
        with engine.connect() as conn:
            pg_ok = conn.execute(text("SELECT 1")).scalar() == 1
    except Exception as exc:  # noqa: BLE001
        c.check("PostgreSQL SELECT 1", False, type(exc).__name__)
    if pg_ok:
        c.check("PostgreSQL SELECT 1", True)

    # 2. 5 张表存在
    try:
        tables = set(inspect(engine).get_table_names())
        missing = sorted(EXPECTED_TABLES - tables)
        c.check("5 张数据表存在", not missing, f"缺少: {missing}" if missing else "全部存在")
    except Exception as exc:  # noqa: BLE001
        c.check("5 张数据表存在", False, type(exc).__name__)

    # 3. 演示账号 alice/bob 存在且 token 为 SHA-256 哈希（64 位十六进制）
    try:
        with SessionLocal() as db:
            users = {
                u.username: u
                for u in db.scalars(select(User).where(User.username.in_(("alice", "bob")))).all()
            }
        users_ok = set(users) == {"alice", "bob"}
        c.check("演示账号 alice/bob 存在", users_ok)
        for name in ("alice", "bob"):
            user = users.get(name)
            hash_ok = bool(user and HEX64.match(user.api_token_hash or ""))
            c.check(
                f"{name} api_token_hash 为 64 位哈希（非明文）",
                hash_ok,
                f"length={len(user.api_token_hash) if user else 0}",
            )
    except Exception as exc:  # noqa: BLE001
        c.check("演示账号校验", False, type(exc).__name__)

    # 4. Redis ping
    try:
        c.check("Redis ping", bool(redis_client.client.ping()))
    except Exception as exc:  # noqa: BLE001
        c.check("Redis ping", False, type(exc).__name__)

    # Redis 临时 key 清理
    suffix = uuid.uuid4().hex
    event_id = f"test_event_{suffix}"
    agent_id = f"test_agent_{suffix}"
    task_id = f"test_task_{suffix}"
    try:
        # 5. 幂等去重 SET NX EX
        first = redis_client.try_mark_event_processed(event_id, ttl=EVENT_DEDUP_TTL)
        second = redis_client.try_mark_event_processed(event_id, ttl=EVENT_DEDUP_TTL)
        c.check("try_mark_event_processed 首次 True / 重复 False", first is True and second is False)

        # 6. 心跳
        redis_client.touch_agent_heartbeat(agent_id, ttl=AGENT_HEARTBEAT_TTL)
        c.check("touch_agent_heartbeat 后 is_agent_alive 为 True", redis_client.is_agent_alive(agent_id))

        # 7. 指令队列
        cmd = {"action": "restart_lower_bs", "task_id": task_id, "command_id": uuid.uuid4().hex,
               "expires_at": time.time() + 60, "target_batch_size": 32}
        redis_client.push_command(agent_id, cmd)
        popped = redis_client.pop_command(agent_id, task_id)
        again = redis_client.pop_command(agent_id, task_id)
        c.check("push_command / pop_command 内容一致", popped == cmd, f"popped={popped}")
        c.check("队列为空后 pop_command 返回 None", again is None)

        # 8. 重试计数
        redis_client.reset_retry_count(task_id)
        r1 = redis_client.incr_retry_count(task_id)
        r2 = redis_client.incr_retry_count(task_id)
        redis_client.reset_retry_count(task_id)
        r3 = redis_client.incr_retry_count(task_id)
        c.check(
            "incr_retry_count 递增 / reset_retry_count 清零",
            (r1, r2, r3) == (1, 2, 1),
            f"r1={r1}, r2={r2}, reset后={r3}",
        )
    except Exception as exc:  # noqa: BLE001
        c.check("Redis 封装方法", False, type(exc).__name__)
    finally:
        try:
            redis_client.delete_event_key(event_id)
            redis_client.delete_heartbeat_key(agent_id)
            redis_client.delete_command_queue(agent_id, task_id)
            redis_client.reset_retry_count(task_id)
            c.check("清理本次测试临时 Redis key", True)
        except Exception as exc:  # noqa: BLE001
            c.check("清理本次测试临时 Redis key", False, type(exc).__name__)

    print(f"\n汇总：失败项 {c.failed} 个。", flush=True)
    return 0 if c.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
