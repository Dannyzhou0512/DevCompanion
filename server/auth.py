# -*- coding: utf-8 -*-
"""FastAPI 鉴权依赖：Authorization: Bearer <API Token> -> users 表 SHA-256 查询。"""

import hashlib

from fastapi import Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from server.db import get_db
from server.models import User


def hash_api_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_current_user(
    authorization: str | None = Header(default=None, alias="Authorization"),
    db: Session = Depends(get_db),
) -> User:
    if not authorization or not authorization.strip():
        raise HTTPException(
            status_code=401,
            detail="缺少 Authorization 认证头",
            headers={"WWW-Authenticate": "Bearer"},
        )
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(
            status_code=401,
            detail="Authorization 格式应为 Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = parts[1].strip()
    token_hash = hash_api_token(token)
    user = db.scalar(
        select(User).where(
            User.api_token_hash == token_hash,
            User.is_active.is_(True),
        )
    )
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="无效或已停用的 API Token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
