# -*- coding: utf-8 -*-
"""服务端交互式配置向导：自动生成数据库/Redis 随机密码，仅必问飞书应用凭据。"""

import argparse
import getpass
import os
import secrets
import sys
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LLM_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_LLM_MODEL = "deepseek-chat"


def _sanitize_env_value(value: str) -> str:
    cleaned = value.replace("\r", "").replace("\n", "").strip()
    return cleaned


def _prompt_required(label: str, *, secret: bool = False) -> str:
    while True:
        raw = getpass.getpass(f"{label}（必填，输入已隐藏）: ") if secret else input(f"{label}（必填）: ")
        value = _sanitize_env_value(raw)
        if value:
            return value
        print(f"[setup] {label} 不能为空，请重新输入。", flush=True)


def _prompt_optional(label: str, *, default: str = "", secret: bool = False) -> str:
    suffix = f" [默认: {default}]" if default else "（可选，直接回车跳过）"
    raw = getpass.getpass(f"{label}{suffix}: ") if secret else input(f"{label}{suffix}: ")
    value = _sanitize_env_value(raw)
    return value or default


def render_env_content(
    *,
    feishu_app_id: str,
    feishu_app_secret: str,
    postgres_password: str,
    redis_password: str,
    admin_token: str = "",
    public_url: str = "",
    bitable_app_token: str = "",
    bitable_table_id: str = "",
    llm_api_key: str = "",
    llm_base_url: str = DEFAULT_LLM_BASE_URL,
    llm_model: str = DEFAULT_LLM_MODEL,
) -> str:
    lines = [
        "# DevCompanion 服务端环境配置（由 python -m server.setup 生成，请勿提交到 Git）",
        "",
        "# 飞书应用凭据",
        f"FEISHU_APP_ID={_sanitize_env_value(feishu_app_id)}",
        f"FEISHU_APP_SECRET={_sanitize_env_value(feishu_app_secret)}",
        f"BITABLE_APP_TOKEN={_sanitize_env_value(bitable_app_token)}",
        f"BITABLE_TABLE_ID={_sanitize_env_value(bitable_table_id)}",
        "BITABLE_EXPERIMENT_COLUMNS=0",
        "",
        "# 大模型（OpenAI-compatible，可选；留空则走服务端规则诊断）",
        f"LLM_API_KEY={_sanitize_env_value(llm_api_key)}",
        f"LLM_BASE_URL={_sanitize_env_value(llm_base_url) or DEFAULT_LLM_BASE_URL}",
        f"LLM_MODEL={_sanitize_env_value(llm_model) or DEFAULT_LLM_MODEL}",
        "MAX_AUTO_RETRIES=2",
        "",
        "# PostgreSQL & Redis（由向导自动生成强随机密码）",
        "POSTGRES_USER=dc_admin",
        f"POSTGRES_PASSWORD={_sanitize_env_value(postgres_password)}",
        "POSTGRES_DB=devcompanion",
        "POSTGRES_HOST=127.0.0.1",
        "POSTGRES_PORT=5432",
        "REDIS_HOST=127.0.0.1",
        "REDIS_PORT=6379",
        f"REDIS_PASSWORD={_sanitize_env_value(redis_password)}",
        "REDIS_DB=0",
        "",
        "# Web 管理控制台（/admin 与 /api/v1/admin/*）",
        f"DC_ADMIN_TOKEN={_sanitize_env_value(admin_token)}",
        "DC_ADMIN_LOCAL_HOST_ONLY=true",
        f"DC_PUBLIC_URL={_sanitize_env_value(public_url).rstrip('/')}",
        "",
    ]
    return "\n".join(lines)


def _write_secure_file(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    tmp_path = target.parent / f".env.{uuid.uuid4().hex}.tmp"
    try:
        if os.name != "nt":
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            os.chmod(tmp_path, 0o600)
        else:
            tmp_path.write_bytes(data)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m server.setup",
        description="交互式生成 DevCompanion 服务端 .env 配置文件（自动生成数据库与 Redis 随机密码）。",
    )
    parser.add_argument(
        "--output",
        default=str(PROJECT_ROOT / ".env"),
        help="输出文件路径，默认为仓库根目录 .env。",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="允许覆盖已存在的目标文件。",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="非交互模式，需通过命令行参数提供飞书凭据。",
    )
    parser.add_argument("--feishu-app-id", default="", help="飞书 App ID。")
    parser.add_argument("--feishu-app-secret", default="", help="飞书 App Secret。")
    parser.add_argument("--bitable-app-token", default="", help="可选：多维表格 App Token。")
    parser.add_argument("--bitable-table-id", default="", help="可选：多维表格 Table ID。")
    parser.add_argument("--llm-api-key", default="", help="可选：OpenAI 兼容大模型 API Key。")
    parser.add_argument("--llm-base-url", default=DEFAULT_LLM_BASE_URL, help="可选：大模型 Base URL。")
    parser.add_argument("--llm-model", default=DEFAULT_LLM_MODEL, help="可选：大模型名称。")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = _build_parser()
    args = parser.parse_args(argv)
    target = Path(args.output).expanduser()

    if target.exists() and not args.force:
        if args.non_interactive:
            print(
                f"[setup] 目标文件已存在：{target}。为防止覆盖现有配置已中止（如需覆盖请显式传 --force 或更换 --output）。",
                flush=True,
            )
            return 1
        try:
            answer = input(f"[setup] 目标文件已存在（{target}），是否覆盖？[y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n[setup] 已取消。", flush=True)
            return 1
        if answer not in ("y", "yes"):
            print("[setup] 已保留现有配置文件，未作修改。", flush=True)
            return 1

    if args.non_interactive:
        feishu_app_id = _sanitize_env_value(args.feishu_app_id)
        feishu_app_secret = _sanitize_env_value(args.feishu_app_secret)
        if not feishu_app_id or not feishu_app_secret:
            print("[setup] 非交互模式下必须同时提供 --feishu-app-id 和 --feishu-app-secret。", flush=True)
            return 2
        bitable_app_token = _sanitize_env_value(args.bitable_app_token)
        bitable_table_id = _sanitize_env_value(args.bitable_table_id)
        llm_api_key = _sanitize_env_value(args.llm_api_key)
        llm_base_url = _sanitize_env_value(args.llm_base_url) or DEFAULT_LLM_BASE_URL
        llm_model = _sanitize_env_value(args.llm_model) or DEFAULT_LLM_MODEL
    else:
        print("=== DevCompanion 服务端初始化向导 ===", flush=True)
        print("数据库与 Redis 密码将自动生成，您只需填写飞书自建应用凭据（其余项可直接回车跳过）。", flush=True)
        try:
            feishu_app_id = _sanitize_env_value(args.feishu_app_id) or _prompt_required("飞书 App ID")
            feishu_app_secret = _sanitize_env_value(args.feishu_app_secret) or _prompt_required(
                "飞书 App Secret", secret=True
            )
            bitable_app_token = _sanitize_env_value(args.bitable_app_token) or _prompt_optional(
                "多维表格 BITABLE_APP_TOKEN"
            )
            bitable_table_id = _sanitize_env_value(args.bitable_table_id) or _prompt_optional(
                "多维表格 BITABLE_TABLE_ID"
            )
            llm_api_key = _sanitize_env_value(args.llm_api_key) or _prompt_optional(
                "大模型 LLM_API_KEY", secret=True
            )
            if llm_api_key:
                llm_base_url = _prompt_optional("大模型 LLM_BASE_URL", default=DEFAULT_LLM_BASE_URL)
                llm_model = _prompt_optional("大模型 LLM_MODEL", default=DEFAULT_LLM_MODEL)
            else:
                llm_base_url = DEFAULT_LLM_BASE_URL
                llm_model = DEFAULT_LLM_MODEL
        except (EOFError, KeyboardInterrupt):
            print("\n[setup] 已取消配置。", flush=True)
            return 1

    postgres_password = secrets.token_urlsafe(24)
    redis_password = secrets.token_urlsafe(24)
    admin_token = secrets.token_urlsafe(32)
    content = render_env_content(
        feishu_app_id=feishu_app_id,
        feishu_app_secret=feishu_app_secret,
        postgres_password=postgres_password,
        redis_password=redis_password,
        admin_token=admin_token,
        bitable_app_token=bitable_app_token,
        bitable_table_id=bitable_table_id,
        llm_api_key=llm_api_key,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
    )
    _write_secure_file(target, content)
    print(f"[setup] 配置已生成：{target}", flush=True)
    print("[setup] 数据库密码、Redis 密码与 Web 管理员 Token（DC_ADMIN_TOKEN）均已自动生成。", flush=True)
    print(
        "[setup] 下一步：\n"
        "  1. 一键启动全栈服务：docker compose --profile full up -d --build\n"
        "  2. 本机打开管理台：  http://127.0.0.1:8000/admin（使用 .env 中的 DC_ADMIN_TOKEN 登录）\n"
        "  3. 或用 CLI 开户：   python -m server.manage_users create <用户名> --server-url <网关地址>",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
