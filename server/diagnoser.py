# -*- coding: utf-8 -*-
"""智能报错诊断器：优先调用 OpenAI-compatible LLM，失败自动降级为确定性规则。"""

import json
import logging
import re
from typing import Any

import httpx

from server import config as server_config
from server.sanitizer import sanitize_text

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

BATCH_SIZE_FLAGS = (
    "--batch-size",
    "--batch_size",
    "--per-device-train-batch-size",
    "--per_device_train_batch_size",
    "--micro-batch-size",
    "--micro_batch_size",
)
_BATCH_SIZE_RE = re.compile(
    r"(?:^|\s)("
    + "|".join(re.escape(flag) for flag in BATCH_SIZE_FLAGS)
    + r")(?:=|\s+)(\d+)(?=\s|$)"
)
_LLM_TIMEOUT_SEC = 8.0


def _is_valid_key(value: str) -> bool:
    return bool(value) and "请填写" not in value and value.strip() not in ("", "sk-")


def extract_batch_size_with_flag(args_text: str) -> tuple[str | None, int | None]:
    if not args_text:
        return None, None
    match = _BATCH_SIZE_RE.search(args_text)
    if not match:
        return None, None
    try:
        return match.group(1), int(match.group(2))
    except ValueError:
        return None, None


def extract_batch_size(args_text: str) -> int | None:
    _flag, value = extract_batch_size_with_flag(args_text)
    return value


def _scrub_for_llm(text: str) -> str:
    return sanitize_text(text)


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
    matched_flag, old_batch = extract_batch_size_with_flag(args or "")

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
            flag_label = matched_flag or "--batch-size"
            return {
                "error_type": "CUDA_OOM",
                "root_cause": f"显存不足（CUDA OOM），当前 {flag_label}={old_batch} 超出 GPU 可承载范围。",
                "suggestion": f"将 {flag_label} 从 {old_batch} 降至 {new_batch} 后重试，或开启梯度累积/混合精度训练。",
                "recommended_action": "restart_lower_bs",
                "recommended_batch_size": new_batch,
                "source": "rule_fallback",
            }
        return {
            "error_type": "CUDA_OOM",
            "root_cause": "显存不足（CUDA OOM），当前批大小参数已无法继续降低或未显式指定。",
            "suggestion": "请人工检查显存占用与模型规模，或补充显式 --batch-size 等受支持的批大小参数后重试。",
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

    if "no space left on device" in lower or "disk quota exceeded" in lower:
        return {
            "error_type": "RUNTIME_ERROR",
            "root_cause": "磁盘空间不足（No space left on device），无法继续写入检查点或缓存文件。",
            "suggestion": "清理旧 checkpoint / 缓存目录或切换输出路径到剩余空间充足的磁盘后再重启训练。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    if (
        "nccl" in lower
        and any(kw in lower for kw in ("timeout", "watchdog", "unhandled system error", "remote process exited"))
    ) or "distributeddataparallel" in lower and "timeout" in lower:
        return {
            "error_type": "RUNTIME_ERROR",
            "root_cause": f"多卡分布式通信异常（NCCL / DDP）：{_last_error_line(text)}",
            "suggestion": "检查各卡负载是否不均、是否存在单卡提前报错或网络接口配置问题，必要时适当增大分布式超时时间。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    if "device-side assert triggered" in lower or "illegal memory access" in lower:
        return {
            "error_type": "RUNTIME_ERROR",
            "root_cause": f"CUDA 核函数越界或非法显存访问：{_last_error_line(text)}",
            "suggestion": "常见原因是标签类别超出 num_classes、索引越界或词表大小不匹配。可用 CUDA_LAUNCH_BLOCKING=1 重跑定位精确报错行。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    if any(
        kw in lower
        for kw in (
            "mat1 and mat2 shapes cannot be multiplied",
            "size of tensor",
            "shape mismatch",
            "expected input",
            "shapes cannot be multiplied",
        )
    ):
        return {
            "error_type": "RUNTIME_ERROR",
            "root_cause": f"张量维度/形状不匹配：{_last_error_line(text)}",
            "suggestion": "核对数据预处理输出维度、batch 维度顺序与模型首层/全连接层输入维度配置。",
            "recommended_action": "manual_check",
            "recommended_batch_size": None,
            "source": "rule_fallback",
        }

    if re.search(r"\b(?:loss|grad(?:ient)?)\b.{0,24}\b(?:nan|inf)\b|\b(?:nan|inf)\b.{0,24}\b(?:loss|grad(?:ient)?)\b", lower):
        return {
            "error_type": "RUNTIME_ERROR",
            "root_cause": f"训练出现数值溢出（Loss/梯度为 NaN 或 Inf）：{_last_error_line(text)}",
            "suggestion": "尝试降低学习率（lr）、开启梯度裁剪（grad clip）、检查输入数据中是否存在 NaN，或从 FP16 切换至 BF16/FP32。",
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
        "failure_type": sanitize_text(failure_type or ""),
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

    root_cause = sanitize_text(str(parsed.get("root_cause") or "")[:4096]).strip()
    suggestion = sanitize_text(str(parsed.get("suggestion") or "")[:4096]).strip()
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
