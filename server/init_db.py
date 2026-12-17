# -*- coding: utf-8 -*-
"""数据库初始化：建表与幂等创建演示账号。

用法：
    python -m server.init_db
    python -m server.init_db --create-demo-users
"""

import argparse
import hashlib
import secrets
import sys

from sqlalchemy import select

import server.models  # noqa: F401  # 确保所有模型已注册到 Base.metadata
from server.db import Base, SessionLocal, engine
from server.models import User

DEMO_USERS = ("alice", "bob")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_tables() -> None:
    Base.metadata.create_all(bind=engine)
    print("[OK] 数据表已确保创建完成。", flush=True)


def create_demo_users() -> None:
    created: list[tuple[str, str]] = []
    with SessionLocal() as db:
        for username in DEMO_USERS:
            existing = db.scalar(select(User).where(User.username == username))
            if existing is not None:
                print(f"[SKIP] 演示账号已存在，跳过：{username}", flush=True)
                continue
            token = secrets.token_urlsafe(24)
            db.add(
                User(
                    username=username,
                    api_token_hash=hash_token(token),
                    is_active=True,
                )
            )
            created.append((username, token))
        db.commit()

    for username, token in created:
        print(f"[NEW] 演示账号 {username} 创建成功。", flush=True)
        print(f"      明文 API Token（仅本次打印，请立即保存）：{token}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="DevCompanion 数据库初始化")
    parser.add_argument(
        "--create-demo-users",
        action="store_true",
        help="幂等创建演示账号 alice 与 bob",
    )
    args = parser.parse_args()

    create_tables()
    if args.create_demo_users:
        create_demo_users()
    return 0


if __name__ == "__main__":
    sys.exit(main())
