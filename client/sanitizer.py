# -*- coding: utf-8 -*-
"""客户端本地脱敏：敏感信息绝不出本机，统一替换为 [REDACTED]。"""

import re
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = (
    r"(?:[A-Za-z0-9]+[_-])*(?:api[_-]?key|apikey|app[_-]?secret|secret[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|access[_-]?key|secret|password|passwd|pwd|"
    r"token|webhook)"
)

SENSITIVE_FLAGS = {
    "--api-key",
    "--api_key",
    "--apikey",
    "--secret",
    "--app-secret",
    "--app_secret",
    "--secret-key",
    "--secret_key",
    "--password",
    "--passwd",
    "--pwd",
    "--token",
    "--access-token",
    "--access_token",
    "--refresh-token",
    "--refresh_token",
    "--access-key",
    "--access_key",
    "--webhook",
}

_RULES: list[tuple[re.Pattern[str], Any]] = [
    # 数据库/消息队列连接串（含账号密码与内网地址，整段替换）
    (
        re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss|amqp)://[^\s'\"<>]+", re.I),
        lambda m: m.group(0).split("://", 1)[0] + "://" + REDACTED,
    ),
    # URL 查询参数中的凭据
    (
        re.compile(
            r"([?&](?:token|ticket|access_key|secret|api_key|password|passwd|key)=)[^&\s'\"]+",
            re.I,
        ),
        lambda m: m.group(1) + REDACTED,
    ),
    # JWT
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        lambda m: REDACTED,
    ),
    # Bearer / Authorization 头
    (
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}"),
        lambda m: "Bearer " + REDACTED,
    ),
    (
        re.compile(r"(?i)\bAuthorization\s*[:=]\s*[^\r\n]+"),
        lambda m: "Authorization: " + REDACTED,
    ),
    # 带引号的键值赋值（JSON / YAML / Python 字典）
    (
        re.compile(
            r"(?i)(?<![\w-])([\"']?" + _SENSITIVE_KEY + r"[\"']?\s*[:=]\s*)([\"'])(.*?)\2"
        ),
        lambda m: m.group(1) + m.group(2) + REDACTED + m.group(2),
    ),
    # 不带引号的键值赋值（忽略大小写）
    (
        re.compile(r"(?i)(\b" + _SENSITIVE_KEY + r"\b\s*[:=]\s*)([^\s,;\"']+)"),
        lambda m: m.group(1) + REDACTED,
    ),
    # CLI 形式：--api-key xxx / --token xxx
    (
        re.compile(
            r"(?i)(--(?:api[_-]?key|apikey|secret|app[_-]?secret|secret[_-]?key|password|"
            r"passwd|pwd|token|access[_-]?token|refresh[_-]?token|access[_-]?key|webhook)\s+)"
            r"(?:\"[^\"]*\"|'[^']*'|\S+)"
        ),
        lambda m: m.group(1) + REDACTED,
    ),
    # AWS Access Key
    (
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        lambda m: "AKIA***REDACTED***",
    ),
    # OpenAI / DeepSeek 等常见平台 Key
    (
        re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{12,}"),
        lambda m: m.group(0)[:3] + "***REDACTED***",
    ),
    # 内网 IP（可带端口）
    (
        re.compile(
            r"\b(?:(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
            r"192\.168\.\d{1,3}\.\d{1,3}|"
            r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})"
            r"(?::\d{2,5})?\b"
        ),
        lambda m: REDACTED,
    ),
]


def sanitize_text_with_count(text: str) -> tuple[str, int]:
    """对文本做本地脱敏，返回 (脱敏后文本, 命中次数)。"""
    if not text:
        return text, 0
    result = str(text)
    total = 0
    for pattern, repl in _RULES:
        result, count = pattern.subn(repl, result)
        total += count
    return result, total


def sanitize_text(text: str) -> str:
    return sanitize_text_with_count(text)[0]


def sanitize_args_with_count(args: list[str] | str) -> tuple[list[str] | str, int]:
    """对启动参数脱敏：保持输入类型（str -> str，list -> list）。"""
    if isinstance(args, str):
        return sanitize_text_with_count(args)

    result: list[str] = []
    total = 0
    redact_next = False
    for item in args:
        value = str(item)
        if redact_next:
            result.append(REDACTED)
            total += 1
            redact_next = False
            continue

        lowered = value.lower()
        if lowered in SENSITIVE_FLAGS or re.fullmatch(r"--" + _SENSITIVE_KEY, lowered):
            result.append(value)
            redact_next = True
            continue

        if lowered.startswith("--") and "=" in value:
            flag, _, _ = value.partition("=")
            if flag.lower() in SENSITIVE_FLAGS or re.fullmatch(r"--" + _SENSITIVE_KEY, flag, re.I):
                result.append(f"{flag}={REDACTED}")
                total += 1
                continue

        cleaned, count = sanitize_text_with_count(value)
        result.append(cleaned)
        total += count

    return result, total


def sanitize_args(args: list[str] | str) -> list[str] | str:
    return sanitize_args_with_count(args)[0]
