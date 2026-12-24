# -*- coding: utf-8 -*-
"""团队成员账号管理 CLI：支持 create / list / disable / enable / rotate。"""

import argparse
import sys
from typing import Callable

from server.user_service import (
    InvalidUsernameError,
    USERNAME_RE,
    UserAlreadyExistsError,
    UserNotFoundError,
    create_user,
    list_users,
    rotate_user_token,
    set_user_active,
    unbind_user_feishu,
    validate_username,
)

_validate_username = validate_username


def _default_session_factory():
    from server.db import SessionLocal

    return SessionLocal


def _cmd_create(session_factory: Callable, username: str, server_url: str) -> int:
    try:
        with session_factory() as db:
            _user, token = create_user(db, username)
    except InvalidUsernameError as exc:
        print(f"[manage_users] {exc}", flush=True)
        return 2
    except UserAlreadyExistsError as exc:
        print(f"[manage_users] {exc}", flush=True)
        return 1

    url_display = (server_url or "").strip().rstrip("/") or "<管理员提供的网关地址>"
    login_cmd = (
        f"devcompanion login --server-url {url_display}"
        if (server_url or "").strip()
        else "devcompanion login"
    )
    print(f"[manage_users] 账号已创建：{username}", flush=True)
    print("请立即复制下方 API Token 并通过安全渠道单独发给本人（数据库仅存哈希，后续无法找回）：", flush=True)
    print(token, flush=True)
    print("", flush=True)
    print("--- 可直接发给组员的 3 步接入指引（不含明文 Token，请另行私发 Token） ---", flush=True)
    print(f"1. 安装客户端并登录：pip install -U devcompanion-client && {login_cmd}", flush=True)
    print("2. 打开飞书私聊团队机器人，发送：bind <你的API Token>", flush=True)
    print("3. 运行自检验证手机收通知：devcompanion doctor --test-card", flush=True)
    return 0


def _cmd_list(session_factory: Callable) -> int:
    with session_factory() as db:
        users = list_users(db)
    if not users:
        print("[manage_users] 当前暂无账号。", flush=True)
        return 0
    print(f"{'用户名':<24} {'状态':<8} {'飞书绑定'}", flush=True)
    print("-" * 46, flush=True)
    for user in users:
        status = "启用" if user["is_active"] else "已停用"
        bound = "已绑定" if user["feishu_bound"] else "未绑定"
        print(f"{user['username']:<24} {status:<8} {bound}", flush=True)
    return 0


def _cmd_set_active(session_factory: Callable, username: str, active: bool) -> int:
    try:
        with session_factory() as db:
            set_user_active(db, username, active)
    except UserNotFoundError as exc:
        print(f"[manage_users] {exc}", flush=True)
        return 1
    label = "已启用" if active else "已停用"
    print(f"[manage_users] 账号 {username} {label}。", flush=True)
    return 0


def _cmd_rotate(session_factory: Callable, username: str) -> int:
    try:
        with session_factory() as db:
            _user, token = rotate_user_token(db, username)
    except UserNotFoundError as exc:
        print(f"[manage_users] {exc}", flush=True)
        return 1
    print(f"[manage_users] 账号 {username} 的 API Token 已轮换，旧 Token 已失效。", flush=True)
    print("请立即复制下方新 Token 并私发给本人（仅显示这一次）：", flush=True)
    print(token, flush=True)
    return 0


def _cmd_unbind(session_factory: Callable, username: str) -> int:
    try:
        with session_factory() as db:
            unbind_user_feishu(db, username)
    except UserNotFoundError as exc:
        print(f"[manage_users] {exc}", flush=True)
        return 1
    print(f"[manage_users] 账号 {username} 已解除飞书绑定，成员可重新发送 bind 绑定新飞书账号。", flush=True)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m server.manage_users",
        description="DevCompanion 团队成员账号管理 CLI。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="创建新成员账号并生成一次性 API Token。")
    p_create.add_argument("username", help="成员用户名（1-64 位字母、数字、._-）。")
    p_create.add_argument("--server-url", default="", help="可选：写入接入指引的网关地址。")

    sub.add_parser("list", help="列出所有账号的启用状态和飞书绑定状态。")

    p_disable = sub.add_parser("disable", help="停用成员账号，阻止后续认证与卡片操作。")
    p_disable.add_argument("username", help="要停用的用户名。")

    p_enable = sub.add_parser("enable", help="重新启用成员账号。")
    p_enable.add_argument("username", help="要启用的用户名。")

    p_rotate = sub.add_parser("rotate", help="轮换成员 API Token（旧 Token 立即失效）。")
    p_rotate.add_argument("username", help="要轮换 Token 的用户名。")

    p_unbind = sub.add_parser("unbind", help="解除成员的飞书绑定（允许重新绑定新飞书账号）。")
    p_unbind.add_argument("username", help="要解绑飞书的用户名。")
    return parser


def main(argv: list[str] | None = None, *, session_factory: Callable | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = _build_parser()
    args = parser.parse_args(argv)
    factory = session_factory or _default_session_factory()

    if args.command == "create":
        return _cmd_create(factory, args.username, args.server_url)
    if args.command == "list":
        return _cmd_list(factory)
    if args.command == "disable":
        return _cmd_set_active(factory, args.username, False)
    if args.command == "enable":
        return _cmd_set_active(factory, args.username, True)
    if args.command == "rotate":
        return _cmd_rotate(factory, args.username)
    if args.command == "unbind":
        return _cmd_unbind(factory, args.username)
    return 2


if __name__ == "__main__":
    sys.exit(main())
