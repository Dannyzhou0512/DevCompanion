# -*- coding: utf-8 -*-
"""共享的团队成员账号服务：供 manage_users CLI 与 Web 管理接口共用。"""

import re
import secrets
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from server.auth import hash_api_token
from server.models import User

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class InvalidUsernameError(ValueError):
    """用户名不符合 1-64 位字母、数字、._- 规范。"""


class UserAlreadyExistsError(ValueError):
    """用户名已存在。"""


class UserNotFoundError(LookupError):
    """找不到指定用户名。"""


def validate_username(username: str) -> bool:
    return bool(USERNAME_RE.fullmatch(username or ""))


def serialize_user(user: User) -> dict[str, Any]:
    """返回脱敏后的成员状态，严禁包含 api_token_hash 或真实 feishu_open_id。"""
    return {
        "username": user.username,
        "is_active": bool(user.is_active),
        "feishu_bound": bool((user.feishu_open_id or "").strip()),
    }


def list_users(db: Session) -> list[dict[str, Any]]:
    users = list(db.scalars(select(User).order_by(User.username)))
    return [serialize_user(user) for user in users]


def create_user(db: Session, username: str) -> tuple[dict[str, Any], str]:
    if not validate_username(username):
        raise InvalidUsernameError(
            "用户名格式无效：仅支持 1-64 位字母、数字、点(.)、下划线(_)或短横线(-)。"
        )
    existing = db.scalar(select(User).where(User.username == username))
    if existing is not None:
        raise UserAlreadyExistsError(f"用户名已存在：{username}")

    token = secrets.token_urlsafe(32)
    user = User(
        username=username,
        api_token_hash=hash_api_token(token),
        is_active=True,
    )
    db.add(user)
    db.commit()
    return serialize_user(user), token


def set_user_active(db: Session, username: str, active: bool) -> dict[str, Any]:
    user = db.scalar(select(User).where(User.username == username))
    if user is None:
        raise UserNotFoundError(f"找不到账号：{username}")
    user.is_active = active
    db.commit()
    return serialize_user(user)


def rotate_user_token(db: Session, username: str) -> tuple[dict[str, Any], str]:
    user = db.scalar(select(User).where(User.username == username))
    if user is None:
        raise UserNotFoundError(f"找不到账号：{username}")
    token = secrets.token_urlsafe(32)
    user.api_token_hash = hash_api_token(token)
    db.commit()
    return serialize_user(user), token


def unbind_user_feishu(db: Session, username: str) -> dict[str, Any]:
    user = db.scalar(select(User).where(User.username == username))
    if user is None:
        raise UserNotFoundError(f"找不到账号：{username}")
    user.feishu_open_id = None
    db.commit()
    return serialize_user(user)
