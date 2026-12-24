# -*- coding: utf-8 -*-
"""客户端配置：优先级为 进程环境变量 > 当前目录 .env > 用户级配置文件 > 默认值，严禁打印 Token。"""

import json
import os
import socket
import uuid
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_SERVER_URL = "http://127.0.0.1:8000"

SOURCE_LABELS = {
    "env": "环境变量",
    "dotenv": "当前目录 .env",
    "user_config": "用户配置文件",
    "default": "默认值",
    "hostname": "主机名",
    "missing": "未设置",
}


@dataclass(frozen=True)
class ClientConfig:
    server_url: str
    api_token: str
    agent_name: str
    hostname: str
    trust_env: bool = True


@dataclass(frozen=True)
class ResolvedConfig:
    config: ClientConfig
    server_url_source: str
    token_source: str
    agent_name_source: str
    config_path: Path
    token_valid: bool


def validate_token(token: str) -> bool:
    return bool(token) and all("\x21" <= char <= "\x7e" for char in token)


def normalize_server_url(url: str | None) -> str:
    cleaned = (url or "").strip().rstrip("/")
    return cleaned or DEFAULT_SERVER_URL


def get_config_path() -> Path:
    override = os.getenv("DC_CONFIG_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        appdata = os.getenv("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "devcompanion" / "config.json"
        return Path.home() / ".config" / "devcompanion" / "config.json"
    xdg = os.getenv("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "devcompanion" / "config.json"


def read_user_config(path: Path | None = None) -> dict[str, object]:
    target = path or get_config_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, object] = {}
    for key in ("server_url", "api_token", "agent_name"):
        value = raw.get(key)
        if isinstance(value, str):
            result[key] = value
    if isinstance(raw.get("trust_env"), bool):
        result["trust_env"] = raw["trust_env"]
    return result


def save_user_config(
    server_url: str,
    api_token: str,
    agent_name: str = "",
    path: Path | None = None,
    *,
    trust_env: bool | None = None,
) -> Path:
    if not validate_token(api_token):
        raise ValueError("DC_API_TOKEN 格式无效")
    target = path or get_config_path()
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(parent, 0o700)

    payload: dict[str, object] = {
        "server_url": normalize_server_url(server_url),
        "api_token": api_token,
    }
    cleaned_agent = agent_name.strip()
    if cleaned_agent:
        payload["agent_name"] = cleaned_agent
    if trust_env is False:
        payload["trust_env"] = False

    content = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp_path = parent / f".config.{uuid.uuid4().hex}.tmp"
    try:
        if os.name != "nt":
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, content)
            finally:
                os.close(fd)
            os.chmod(tmp_path, 0o600)
        else:
            tmp_path.write_bytes(content)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def delete_user_config(path: Path | None = None) -> tuple[bool, Path]:
    target = path or get_config_path()
    try:
        target.unlink()
        return True, target
    except FileNotFoundError:
        return False, target


def _pick_value(
    pre_env: str | None,
    post_env: str | None,
    user_value: str | None,
    default: str,
    default_source: str,
    *,
    strip_value: bool = True,
) -> tuple[str, str]:
    def _clean(val: str | None) -> str:
        if val is None:
            return ""
        return val.strip() if strip_value else val

    if _clean(pre_env):
        return _clean(pre_env), "env"
    if _clean(post_env):
        return _clean(post_env), "dotenv"
    if _clean(user_value):
        return _clean(user_value), "user_config"
    return default, default_source


def _parse_bool_flag(raw: object) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in {"0", "false", "no", "off"}:
            return False
        if cleaned in {"1", "true", "yes", "on"}:
            return True
    return None


def resolve_config(*, require_token: bool = True) -> ResolvedConfig:
    pre_server = os.environ.get("DC_SERVER_URL")
    pre_token = os.environ.get("DC_API_TOKEN")
    pre_agent = os.environ.get("DC_AGENT_NAME")
    pre_trust_env = os.environ.get("DC_TRUST_ENV")

    load_dotenv(Path.cwd() / ".env")

    post_server = os.environ.get("DC_SERVER_URL")
    post_token = os.environ.get("DC_API_TOKEN")
    post_agent = os.environ.get("DC_AGENT_NAME")
    post_trust_env = os.environ.get("DC_TRUST_ENV")

    cfg_path = get_config_path()
    user_cfg = read_user_config(cfg_path)

    server_raw, server_source = _pick_value(
        pre_server, post_server, str(user_cfg.get("server_url") or ""), DEFAULT_SERVER_URL, "default"
    )
    server_url = normalize_server_url(server_raw)

    token, token_source = _pick_value(
        pre_token,
        post_token,
        str(user_cfg.get("api_token") or ""),
        "",
        "missing",
        strip_value=False,
    )

    hostname = socket.gethostname()
    agent_name, agent_source = _pick_value(
        pre_agent, post_agent, str(user_cfg.get("agent_name") or ""), hostname, "hostname"
    )

    trust_env = True
    for candidate in (pre_trust_env, post_trust_env, user_cfg.get("trust_env")):
        parsed = _parse_bool_flag(candidate)
        if parsed is not None:
            trust_env = parsed
            break

    token_valid = validate_token(token)
    if require_token:
        if not token:
            print(
                "[错误] 未设置环境变量 DC_API_TOKEN，请先运行 `devcompanion login` 登录，或设置环境变量：\n"
                "  PowerShell: $env:DC_API_TOKEN='<你的API Token>'\n"
                "  或在当前工作目录 .env 中添加 DC_API_TOKEN=<你的API Token>",
                flush=True,
            )
            raise SystemExit(1)

        if not token_valid:
            print(
                "[错误] DC_API_TOKEN 格式无效。请检查是否混入非 ASCII 字符、空白或控制字符，"
                "并确认只复制了 Token 本身。",
                flush=True,
            )
            raise SystemExit(1)

    return ResolvedConfig(
        config=ClientConfig(
            server_url=server_url,
            api_token=token,
            agent_name=agent_name,
            hostname=hostname,
            trust_env=trust_env,
        ),
        server_url_source=server_source,
        token_source=token_source,
        agent_name_source=agent_source,
        config_path=cfg_path,
        token_valid=token_valid,
    )


def load_config() -> ClientConfig:
    return resolve_config(require_token=True).config
