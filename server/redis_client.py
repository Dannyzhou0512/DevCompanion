# -*- coding: utf-8 -*-
"""同步 redis-py 封装：统一键前缀 dc:，负责幂等、心跳、指令队列与重试计数。"""

import json
import math
import time
from typing import Any

import redis

from server.config import (
    AGENT_HEARTBEAT_TTL,
    EVENT_DEDUP_TTL,
    REDIS_DB,
    REDIS_HOST,
    REDIS_PASSWORD,
    REDIS_PORT,
)

KEY_PREFIX = "dc:"


class RedisClient:
    def __init__(self) -> None:
        self.client = redis.Redis(
            host=REDIS_HOST,
            port=REDIS_PORT,
            password=REDIS_PASSWORD or None,
            db=REDIS_DB,
            decode_responses=True,
        )

    @staticmethod
    def _key(*parts: str) -> str:
        return KEY_PREFIX + ":".join(parts)

    def try_mark_event_processed(self, event_id: str, ttl: int = EVENT_DEDUP_TTL) -> bool:
        key = self._key("event", event_id)
        return bool(self.client.set(key, "1", nx=True, ex=ttl))

    def touch_agent_heartbeat(self, agent_id: str, ttl: int = AGENT_HEARTBEAT_TTL) -> None:
        self.client.set(self._key("hb", agent_id), "1", ex=ttl)

    def is_agent_alive(self, agent_id: str) -> bool:
        return bool(self.client.exists(self._key("hb", agent_id)))

    def push_command(self, agent_id: str, cmd: dict[str, Any]) -> None:
        key = self._key("cmd", agent_id, cmd["task_id"])
        ttl = math.ceil(cmd["expires_at"] - time.time())
        if ttl > 0:
            with self.client.pipeline(transaction=True) as pipe:
                pipe.rpush(key, json.dumps(cmd, ensure_ascii=False))
                pipe.expire(key, ttl)
                pipe.execute()

    def pop_command(self, agent_id: str, task_id: str) -> dict[str, Any] | None:
        raw = self.client.lpop(self._key("cmd", agent_id, task_id))
        return json.loads(raw) if raw is not None else None

    def set_retry_count(self, task_id: str, count: int) -> None:
        self.client.set(self._key("retry", task_id), count, ex=EVENT_DEDUP_TTL)

    def incr_retry_count(self, task_id: str, ttl: int = EVENT_DEDUP_TTL) -> int:
        key = self._key("retry", task_id)
        count = int(self.client.incr(key))
        self.client.expire(key, ttl)
        return count

    def reset_retry_count(self, task_id: str) -> None:
        self.client.delete(self._key("retry", task_id))

    def delete_event_key(self, event_id: str) -> None:
        self.client.delete(self._key("event", event_id))

    def delete_heartbeat_key(self, agent_id: str) -> None:
        self.client.delete(self._key("hb", agent_id))

    def delete_command_queue(self, agent_id: str, task_id: str) -> None:
        self.client.delete(self._key("cmd", agent_id, task_id))

    def set_task_progress(self, task_id: str, data: dict[str, Any], ttl: int = AGENT_HEARTBEAT_TTL * 2) -> None:
        self.client.set(self._key("progress", task_id), json.dumps(data, ensure_ascii=False), ex=ttl)

    def get_task_progress(self, task_id: str) -> dict[str, Any] | None:
        raw = self.client.get(self._key("progress", task_id))
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def delete_task_progress(self, task_id: str) -> None:
        self.client.delete(self._key("progress", task_id))

    def set_user_mute(self, user_id: int, duration_sec: int) -> None:
        self.client.set(self._key("mute", str(user_id)), "1", ex=max(1, int(duration_sec)))

    def get_user_mute_ttl(self, user_id: int) -> int:
        ttl_fn = getattr(self.client, "ttl", None)
        if callable(ttl_fn):
            try:
                value = int(ttl_fn(self._key("mute", str(user_id))))
                return value if value > 0 else 0
            except (TypeError, ValueError):
                return 0
        return 1 if self.client.exists(self._key("mute", str(user_id))) else 0

    def is_user_muted(self, user_id: int) -> bool:
        return bool(self.client.exists(self._key("mute", str(user_id))))

    def clear_user_mute(self, user_id: int) -> None:
        self.client.delete(self._key("mute", str(user_id)))

    def is_card_event_processed(self, event_id: str) -> bool:
        return bool(self.client.exists(self._key("card_event", event_id)))

    def mark_card_event_processed(self, event_id: str, ttl: int = 300) -> None:
        self.client.set(self._key("card_event", event_id), "1", ex=ttl)

    def enqueue_feishu_retry(self, item: dict[str, Any], *, max_queue: int = 200) -> None:
        key = self._key("feishu_retry")
        llen_fn = getattr(self.client, "llen", None)
        if callable(llen_fn) and int(llen_fn(key)) >= max_queue:
            return
        with self.client.pipeline(transaction=True) as pipe:
            pipe.rpush(key, json.dumps(item, ensure_ascii=False))
            pipe.expire(key, 3600)
            pipe.execute()

    def pop_feishu_retry(self) -> dict[str, Any] | None:
        raw = self.client.lpop(self._key("feishu_retry"))
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None


redis_client = RedisClient()
