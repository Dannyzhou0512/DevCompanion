# -*- coding: utf-8 -*-
"""智能报错诊断器：优先调用 OpenAI-compatible LLM，失败自动降级为确定性规则。"""

import json
import logging
import re
from typing import Any

import httpx

from server import config as server_config

logger = logging.getLogger(__name__)

ALLOWED_ERROR_TYPES = {
    "CUDA_OOM",
    "PROCESS_HANG",
    "IMPORT_ERROR",
    "SYNTAX_ERROR",
    "RUNTIME_ERROR",
    "UNKNOWN",
}
ALLOWED_ACTIONS = {"restart_lower_bs", "manual_check", "ignore"}

_BATCH_SIZE_EQ_RE = re.compile(r"--batch-size=(\d+)")
_BATCH_SIZE_SPACE_RE = re.compile(r"--batch-size\s+(\d+)")
_LLM_TIMEOUT_SEC = 8.0


def _is_valid_key(value: str) -> bool:
    return bool(value) and "请填写" not in value and value.strip() not in ("", "sk-")


def extract_batch_size(args_text: str) -> int | None:
    if not args_text:
        return None
    match = _BATCH_SIZE_EQ_RE.search(args_text)
    if not match:
        match = _BATCH_SIZE_SPACE_RE.search(args_text)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _scrub_for_llm(text: str) -> str:
    """发送给 LLM 前的轻量兜底脱敏。"""
    if not text:
        return ""
    result = text
    result = re.sub(
        r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss|amqp)://[^\s'\"<>]+",
        lambda m: m.group(0).split("://", 1)[0] + "://[REDACTED]",
        result,
        flags=re.I,
    )
    result = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}", "Bearer [REDACTED]", result)
    result = re.sub(r"(?i)\bAuthorization\s*[:=]\s*[^\r\n]+", "Authorization: [REDACTED]", result)
    result = re.sub(
        r"(?i)(\b(?:api[_-]?key|secret|app[_-]?secret|password|passwd|token)\b\s*[:=]\s*)([^\s,;\"']+)",
        r"\1[REDACTED]",
        result,
    )
    result = re.sub(r"\bAKIA[0-9A-Z]{16}\b", "[REDACTED]", result)
    result = re.sub(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{12,}", "sk-***REDACTED***", result)
    result = re.sub(
        r"\b(?:(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
        r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?::\d{2,5})?\b",
        "[REDACTED]",
        result,
    )
    return result


def _last_error_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if "error" in line.lower() or "exception" in line.lower():
            return line[:300]
    return lines[-1][:300] if lines else "未知错误"


def rule_based_diagnosis(
    *,
    tail_logs: str,
    exit_code: int | None,
    failure_type: str | None,
    args: str,
) -> dict[str, Any]:
    text = tail_logs or ""
    lower = text.lower()
    failure = (failure_type or "").lower()
    old_batch = extract_batch_size(args or "")

    if failure == "hang" or "process_hang" in failure:
        return {
            "error_type": "PROCESS_HANG",
            "root_cause": "进程长时间无日志输出，已被判定为假死（可能卡在数据加载、锁等待或死循环）。",
            "suggestion": "检查数据加载、IO 与锁等待；确认无正常长耗时阶段后，人工终止并排查阻塞点，不建议盲目降参。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    if "cuda out of memory" in lower or "outofmemoryerror" in lower or "cuda oom" in lower:
        if old_batch is not None and old_batch > 1:
            new_batch = max(1, old_batch // 2)
            return {
                "error_type": "CUDA_OOM",
                "root_cause": f"显存不足（CUDA OOM），当前 batch-size={old_batch} 超出 GPU 可承载范围。",
                "suggestion": f"将 --batch-size 从 {old_batch} 降至 {new_batch} 后重试，或开启梯度累积/混合精度训练。",
                "recommended_action": "restart_lower_bs",
                "recommended_batch_size": new_batch,
                "source": "rule_fallback",
            }
        return {
            "error_type": "CUDA_OOM",
            "root_cause": "显存不足（CUDA OOM），当前 batch-size 已无法继续降低或未显式指定。",
            "suggestion": "请人工检查显存占用与模型规模，或补充显式 --batch-size 参数后重试。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    if "modulenotfounderror" in lower or "no module named" in lower or "importerror" in lower:
        return {
            "error_type": "IMPORT_ERROR",
            "root_cause": f"导入依赖失败：{_last_error_line(text)}",
            "suggestion": "确认运行环境已安装缺失依赖，并检查 PYTHONPATH 与模块导入路径后重试。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    if "syntaxerror" in lower or "indentationerror" in lower:
        return {
            "error_type": "SYNTAX_ERROR",
            "root_cause": f"代码存在语法/缩进错误：{_last_error_line(text)}",
            "suggestion": "按照报错文件与行号修复语法或缩进问题后重新运行。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    if "traceback" in lower or "error" in lower or "exception" in lower:
        return {
            "error_type": "RUNTIME_ERROR",
            "root_cause": f"运行时报错：{_last_error_line(text)}",
            "suggestion": "查看完整堆栈定位报错行，修复代码或配置后重新运行。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    return {
        "error_type": "UNKNOWN",
        "root_cause": f"任务以退出码 {exit_code} 结束，未能从日志中匹配已知错误模式。",
        "suggestion": "请人工查看完整日志并确认运行环境与参数。",
        "recommended_action": "manual_check",
        "recommended_batch_size": None,
        "source": "rule_fallback",
    }


def _parse_llm_json(content: str) -> dict[str, Any] | None:
    if not content:
        return None
    cleaned = content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
    except Exception:  # noqa: BLE001
        match = re.search(r"\{.*\}", cleaned, flags=re.S)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except Exception:  # noqa: BLE001
            return None
    return data if isinstance(data, dict) else None


def _llm_diagnosis(
    *,
    safe_logs: str,
    exit_code: int | None,
    failure_type: str | None,
    safe_args: str,
) -> dict[str, Any] | None:
    api_key = server_config.LLM_API_KEY
    base_url = (server_config.LLM_BASE_URL or "").rstrip("/")
    model = server_config.LLM_MODEL or "deepseek-chat"
    if not _is_valid_key(api_key) or not base_url:
        return None

    prompt_payload = {
        "exit_code": exit_code,
        "failure_type": failure_type,
        "args": safe_args[:500],
        "tail_logs": safe_logs[-3000:],
    }
    system_prompt = (
        "你是科研训练任务排错助手。只根据给定日志判断根因，输出严格 JSON，不要输出额外文字。"
        "字段：error_type（CUDA_OOM/PROCESS_HANG/IMPORT_ERROR/SYNTAX_ERROR/RUNTIME_ERROR/UNKNOWN）、"
        "root_cause（简体中文1-2句）、suggestion（简体中文可执行建议）、"
        "recommended_action（restart_lower_bs/manual_check/ignore）、recommended_batch_size（整数或null）。"
    )
    try:
        response = httpx.post(
            f"{base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": json.dumps(prompt_payload, ensure_ascii=False),
                    },
                ],
            },
            timeout=_LLM_TIMEOUT_SEC,
        )
        response.raise_for_status()
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM 诊断失败，降级规则引擎: %s", type(exc).__name__)
        return None

    parsed = _parse_llm_json(str(content))
    if not parsed:
        logger.warning("LLM 诊断返回非合法 JSON，降级规则引擎")
        return None

    error_type = str(parsed.get("error_type") or "UNKNOWN").upper()
    if error_type not in ALLOWED_ERROR_TYPES:
        error_type = "RUNTIME_ERROR" if error_type else "UNKNOWN"
    action = str(parsed.get("recommended_action") or "manual_check")
    if action not in ALLOWED_ACTIONS:
        action = "manual_check"
    batch = parsed.get("recommended_batch_size")
    try:
        batch_int = int(batch) if batch is not None and str(batch).strip() != "" else None
    except (TypeError, ValueError):
        batch_int = None
    if batch_int is not None and batch_int < 1:
        batch_int = None
    if action != "restart_lower_bs":
        batch_int = None

    root_cause = str(parsed.get("root_cause") or "").strip()
    suggestion = str(parsed.get("suggestion") or "").strip()
    if not root_cause or not suggestion:
        return None
    return {
        "error_type": error_type,
        "root_cause": root_cause[:500],
        "suggestion": suggestion[:800],
        "recommended_action": action,
        "recommended_batch_size": batch_int,
        "source": "llm",
    }


def diagnose_failure(
    *,
    tail_logs: str,
    exit_code: int | None,
    failure_type: str | None = None,
    args: str = "",
) -> dict[str, Any]:
    """统一诊断入口；任何异常都不会抛出，始终返回结构化 dict。"""
    try:
        safe_logs = _scrub_for_llm(tail_logs or "")
        safe_args = _scrub_for_llm(args or "")

        llm_result = _llm_diagnosis(
            safe_logs=safe_logs,
            exit_code=exit_code,
            failure_type=failure_type,
            safe_args=safe_args,
        )
        if llm_result is not None:
            return llm_result
        return rule_based_diagnosis(
            tail_logs=safe_logs,
            exit_code=exit_code,
            failure_type=failure_type,
            args=safe_args,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("诊断器异常，使用默认兜底: %s", type(exc).__name__)
        return {
            "error_type": "UNKNOWN",
            "root_cause": "诊断过程发生异常，未能确定根因。",
            "suggestion": "请人工查看完整日志并确认运行环境与参数。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }
