# -*- coding: utf-8 -*-
"""集中配置：从项目根目录 .env 加载，严禁打印任何密码或完整 Token。"""

import os
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# 飞书参数
FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")
BITABLE_APP_TOKEN = os.getenv("BITABLE_APP_TOKEN", "")
BITABLE_TABLE_ID = os.getenv("BITABLE_TABLE_ID", "")

# 大模型（OpenAI-compatible）
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat").strip() or "deepseek-chat"


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


MAX_AUTO_RETRIES = max(0, _int_env("MAX_AUTO_RETRIES", 2))

# PostgreSQL
POSTGRES_USER = os.getenv("POSTGRES_USER", "dc_admin")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD", "")
POSTGRES_DB = os.getenv("POSTGRES_DB", "devcompanion")
POSTGRES_HOST = os.getenv("POSTGRES_HOST", "127.0.0.1")
POSTGRES_PORT = int(os.getenv("POSTGRES_PORT", "5432"))

DATABASE_URL = (
    f"postgresql+psycopg://{quote_plus(POSTGRES_USER)}:{quote_plus(POSTGRES_PASSWORD)}"
    f"@{POSTGRES_HOST}:{POSTGRES_PORT}/{quote_plus(POSTGRES_DB)}"
)

BITABLE_EXPERIMENT_COLUMNS = os.getenv("BITABLE_EXPERIMENT_COLUMNS", "").strip().lower() in {"1", "true"}

# Redis
REDIS_HOST = os.getenv("REDIS_HOST", "127.0.0.1")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", "")
REDIS_DB = int(os.getenv("REDIS_DB", "0"))

# Web 管理控制台安全配置（Fail-Closed：未配置 DC_ADMIN_TOKEN 时管理接口统一返回 503）
DC_ADMIN_TOKEN = os.getenv("DC_ADMIN_TOKEN", "").strip()
DC_ADMIN_LOCAL_HOST_ONLY = os.getenv("DC_ADMIN_LOCAL_HOST_ONLY", "true").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
DC_PUBLIC_URL = os.getenv("DC_PUBLIC_URL", "").strip().rstrip("/")

# 运行常量
AGENT_HEARTBEAT_TTL = 60
EVENT_DEDUP_TTL = 86400
