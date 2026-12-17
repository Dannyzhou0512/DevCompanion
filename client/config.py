# -*- coding: utf-8 -*-
"""客户端配置：从环境变量（或项目根目录 .env）读取，严禁打印 Token。"""

import os
import socket
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_SERVER_URL = "http://127.0.0.1:8000"


@dataclass(frozen=True)
class ClientConfig:
    server_url: str
    api_token: str
    agent_name: str
    hostname: str


def load_config() -> ClientConfig:
    server_url = (os.getenv("DC_SERVER_URL") or DEFAULT_SERVER_URL).strip().rstrip("/")
    if not server_url:
        server_url = DEFAULT_SERVER_URL

    token = (os.getenv("DC_API_TOKEN") or "").strip()
    if not token:
        print(
            "[错误] 未设置环境变量 DC_API_TOKEN，请先设置后再运行，例如：\n"
            "  PowerShell: $env:DC_API_TOKEN='<你的API Token>'\n"
            "  或在项目根目录 .env 中添加 DC_API_TOKEN=<你的API Token>",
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
