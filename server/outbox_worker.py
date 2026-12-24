# -*- coding: utf-8 -*-
"""多维表格 Outbox 失败补发 Worker（基于现有 bitable_outbox 表字段，不改表结构）。

用法：
    python -m server.outbox_worker --once
    python -m server.outbox_worker [--interval 30] [--max-attempts 5] [--limit 50]
"""

import argparse
import hashlib
import logging
import sys
import time
import uuid
from typing import Any, Callable

from sqlalchemy import Float, cast, func, select
from sqlalchemy.orm import Session

from server.bitable_sync import push_fields_to_bitable
from server.db import SessionLocal
from server.feishu_bot import _send_interactive_card
from server.models import BitableOutbox, utcnow
from server.redis_client import redis_client
from server.sanitizer import sanitize_text

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_SEC = 30
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BATCH_LIMIT = 50
BACKOFF_BASE_SEC = 30
BACKOFF_MAX_SEC = 600


def _backoff_delay(attempts: int) -> float:
    exponent = max(0, attempts - 1)
    return float(min(BACKOFF_MAX_SEC, BACKOFF_BASE_SEC * (2 ** exponent)))


RETRY_AT = "_dc_retry_at"


def _client_token(row: BitableOutbox) -> str:
    digest = hashlib.sha256(f"devcompanion-outbox:{row.task_id}:{row.id}".encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def process_outbox_batch(
    db: Session,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    limit: int = DEFAULT_BATCH_LIMIT,
    sender: Callable[[dict[str, Any]], tuple[bool, str | None]] | None = None,
    now: float | None = None,
) -> dict[str, int]:
    """Claim one eligible row per transaction and hold its lock through delivery."""
    stats = {"scanned": 0, "sent": 0, "failed": 0, "skipped": 0, "max_reached": 0}
    for _ in range(limit):
        current_time = time.time() if now is None else now
        stmt = (
            select(BitableOutbox)
            .where(
                BitableOutbox.status.in_(("pending", "failed")),
                BitableOutbox.attempts < max_attempts,
                func.coalesce(cast(BitableOutbox.fields_json[RETRY_AT].astext, Float), 0)
                <= current_time,
            )
            .order_by(BitableOutbox.created_at.asc(), BitableOutbox.id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        row = db.scalar(stmt)
        if row is None:
            db.rollback()
            break

        row_id = row.id
        stats["scanned"] += 1
        fields = dict(row.fields_json) if isinstance(row.fields_json, dict) else {}
        fields.pop(RETRY_AT, None)
        try:
            if sender is None:
                ok, error = push_fields_to_bitable(fields, client_token=_client_token(row))
            else:
                ok, error = sender(fields)
        except Exception as exc:  # noqa: BLE001
            ok, error = False, f"{type(exc).__name__}: {exc}"

        row.attempts += 1
        if ok:
            row.status = "sent"
            row.last_error = None
            row.sent_at = utcnow()
        else:
            row.last_error = sanitize_text((error or "unknown error")[:4096])[:2000]
            row.status = "failed" if row.attempts >= max_attempts else "pending"
            if row.status == "pending":
                attempted_at = time.time() if now is None else now
                fields[RETRY_AT] = attempted_at + _backoff_delay(row.attempts)
        row.fields_json = fields
        terminal_failure = row.status == "failed"

        try:
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            logger.warning("outbox commit failed id=%s err=%s", row_id, type(exc).__name__)
            stats["failed"] += 1
            break
        stats["sent" if ok else "failed"] += 1
        stats["max_reached"] += int(terminal_failure)

    return stats


def _format_stats(stats: dict[str, int]) -> str:
    return (
        f"scanned={stats['scanned']} sent={stats['sent']} failed={stats['failed']} "
        f"skipped={stats['skipped']} max_reached={stats['max_reached']}"
    )


def drain_feishu_retry_queue(
    *,
    max_attempts: int = 3,
    limit: int = 20,
    sender: Callable[[str, dict[str, Any]], bool] | None = None,
    now: float | None = None,
) -> dict[str, int]:
    """Drain due failed Feishu notification cards from Redis with bounded backoff."""
    stats = {"scanned": 0, "sent": 0, "requeued": 0, "dropped": 0}
    send_fn = sender or _send_interactive_card
    requeue: list[dict[str, Any]] = []
    for _ in range(limit):
        try:
            item = redis_client.pop_feishu_retry()
        except Exception as exc:  # noqa: BLE001
            logger.warning("feishu retry pop failed: %s", type(exc).__name__)
            break
        if item is None:
            break
        stats["scanned"] += 1
        current_time = time.time() if now is None else now
        next_at = item.get("next_retry_at", 0)
        if isinstance(next_at, (int, float)) and next_at > current_time:
            requeue.append(item)
            stats["requeued"] += 1
            continue
        open_id = item.get("open_id")
        card = item.get("card")
        if not isinstance(open_id, str) or not open_id or not isinstance(card, dict):
            stats["dropped"] += 1
            continue
        try:
            ok = bool(send_fn(open_id, card))
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            stats["sent"] += 1
            continue
        attempts = int(item.get("attempts", 0)) + 1
        if attempts >= max_attempts:
            stats["dropped"] += 1
            continue
        item["attempts"] = attempts
        item["next_retry_at"] = current_time + _backoff_delay(attempts)
        requeue.append(item)
        stats["requeued"] += 1

    for pending in requeue:
        try:
            redis_client.enqueue_feishu_retry(pending)
        except Exception as exc:  # noqa: BLE001
            logger.warning("feishu retry requeue failed: %s", type(exc).__name__)
            break
    return stats


def run_once(*, max_attempts: int, limit: int) -> int:
    with SessionLocal() as db:
        stats = process_outbox_batch(db, max_attempts=max_attempts, limit=limit)
    retry_stats = drain_feishu_retry_queue()
    print(f"[outbox] once {_format_stats(stats)} feishu_retry={retry_stats}", flush=True)
    return 0


def run_forever(*, interval: int, max_attempts: int, limit: int) -> int:
    print(
        f"[outbox] worker 启动：interval={interval}s max_attempts={max_attempts} limit={limit}",
        flush=True,
    )
    try:
        while True:
            with SessionLocal() as db:
                stats = process_outbox_batch(
                    db,
                    max_attempts=max_attempts,
                    limit=limit,
                )
            retry_stats = drain_feishu_retry_queue()
            print(f"[outbox] {_format_stats(stats)} feishu_retry={retry_stats}", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n[outbox] 已收到中断信号，安全退出。", flush=True)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DevCompanion 多维表格 Outbox 补发 Worker")
    parser.add_argument("--once", action="store_true", help="只执行一次补发并打印统计")
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_POLL_INTERVAL_SEC,
        help=f"常驻轮询间隔秒数，默认 {DEFAULT_POLL_INTERVAL_SEC}",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help=f"单条记录最大尝试次数，默认 {DEFAULT_MAX_ATTEMPTS}",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_BATCH_LIMIT,
        help=f"单次最多处理条数，默认 {DEFAULT_BATCH_LIMIT}",
    )
    args = parser.parse_args(argv)

    if args.interval <= 0 or args.max_attempts <= 0 or args.limit <= 0:
        print("[outbox] 参数错误：interval / max-attempts / limit 必须为正整数", flush=True)
        return 2

    try:
        if args.once:
            return run_once(max_attempts=args.max_attempts, limit=args.limit)
        return run_forever(
            interval=args.interval,
            max_attempts=args.max_attempts,
            limit=args.limit,
        )
    except Exception as exc:  # noqa: BLE001
        # 仅打印异常类型，避免连接串等敏感信息进入日志
        print(f"[outbox] 运行失败：{type(exc).__name__}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
