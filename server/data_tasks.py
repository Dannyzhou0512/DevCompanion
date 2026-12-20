"""Schema and display labels for data-stage outcomes. Text from tools stays local."""
import time
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

DataTaskType = Literal["train", "download", "preprocess"]
DATA_ACTIONS = ("resume_download", "rerun_task")
DOWNLOAD_TOOLS = {"curl", "wget", "aria2c", "rsync", "custom"}

REASONS = {
    "ready": "子进程正常完成",
    "transfer_interrupted": "网络或传输中断",
    "source_changed": "源文件或分片校验失败，保留原文件，需人工处理",
    "download_error": "下载命令执行失败",
    "missing_file": "输入文件缺失",
    "disk_full": "磁盘空间或配额不足",
    "permission": "文件访问权限不足",
    "parse_error": "解析或编码失败",
    "preprocess_error": "清洗命令执行失败",
}


class DataSummary(BaseModel):
    file_count: int = Field(ge=0, le=10000)
    total_bytes: int = Field(ge=0, le=2**63 - 1)
    latest_mtime: int = Field(ge=0, le=253402300799)
    incomplete: bool = False


class DataResult(BaseModel):
    reason: Literal["ready", "transfer_interrupted", "source_changed", "download_error",
                    "missing_file", "disk_full", "permission", "parse_error", "preprocess_error"]
    can_resume: bool = False
    resume_unavailable: Literal["aria2_control_file"] | None = None
    summary: DataSummary | None = None


def outcome(task_type, exit_code, result, *, retries_left):
    if exit_code == 0:
        title = "数据就绪" if task_type == "download" else "清洗完成"
        reason = "ready"
    elif task_type == "download":
        reason = result.reason if result and result.reason in (
            "transfer_interrupted", "source_changed", "download_error"
        ) else "download_error"
        title = "下载中断" if reason != "download_error" else "下载失败"
    else:
        title = "清洗失败"
        reason = result.reason if result and result.reason in (
            "missing_file", "disk_full", "permission", "parse_error"
        ) else "preprocess_error"
    manual_aria2 = bool(task_type == "download" and reason == "transfer_interrupted"
                        and result and result.resume_unavailable == "aria2_control_file")
    actions = []
    if exit_code != 0 and reason != "source_changed":
        if retries_left and not manual_aria2:
            if reason == "transfer_interrupted" and result and result.can_resume:
                actions.append("resume_download")
            actions.append("rerun_task")
        actions.append("ignore")
    return {
        "task_type": task_type, "title": title, "reason": reason, "actions": actions,
        "resume_unavailable": "aria2_control_file" if manual_aria2 else None,
        "summary": result.summary.model_dump() if exit_code == 0 and result and result.summary else {},
        "waiting_until": time.time() + 600 if actions else 0,
    }


def describe(outcome):
    text = REASONS[outcome["reason"]]
    if outcome.get("resume_unavailable") == "aria2_control_file":
        text += ("。检测到或无法确认 .aria2 控制文件，无法验证已下载分块。"
                 "保留分片和控制文件，核对源文件后，在本机用原 aria2c 命令续传。")
    summary = outcome.get("summary")
    if summary:
        timestamp = summary["latest_mtime"]
        updated = (datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
                   if timestamp else "无")
        scope = "，扫描不完整" if summary["incomplete"] else ""
        text += f"。文件数 {summary['file_count']}，总字节数 {summary['total_bytes']}，最新修改 {updated}{scope}"
    return f"{outcome['task_type']} | {text}"
