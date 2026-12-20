# -*- coding: utf-8 -*-
"""客户端配置：从环境变量（或当前工作目录 .env）读取，严禁打印 Token。"""

import os
import socket
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_SERVER_URL = "http://127.0.0.1:8000"


@dataclass(frozen=True)
class ClientConfig:
    server_url: str
    api_token: str
    agent_name: str
    hostname: str


def load_config() -> ClientConfig:
    load_dotenv(Path.cwd() / ".env")
    server_url = (os.getenv("DC_SERVER_URL") or DEFAULT_SERVER_URL).strip().rstrip("/")
    if not server_url:
        server_url = DEFAULT_SERVER_URL

    token = os.getenv("DC_API_TOKEN", "")
    if not token:
        print(
            "[错误] 未设置环境变量 DC_API_TOKEN，请先设置后再运行，例如：\n"
            "  PowerShell: $env:DC_API_TOKEN='<你的API Token>'\n"
            "  或在当前工作目录 .env 中添加 DC_API_TOKEN=<你的API Token>",
            flush=True,
        )
        raise SystemExit(1)

    if any(not "\x21" <= char <= "\x7e" for char in token):
        print(
            "[错误] DC_API_TOKEN 格式无效。请检查是否混入非 ASCII 字符、空白或控制字符，"
            "并确认只复制了 Token 本身。",
            flush=True,
        )
        raise SystemExit(1)

    hostname = socket.gethostname()
    agent_name = (os.getenv("DC_AGENT_NAME") or "").strip() or hostname
    return ClientConfig(
        server_url=server_url,
        api_token=token,
        agent_name=agent_name,
        hostname=hostname,
    )
