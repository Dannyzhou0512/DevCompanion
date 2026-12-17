# -*- coding: utf-8 -*-
"""第 1 轮：飞书多维表格连通性测试（仅写入两条记录）。"""

import sys
from datetime import datetime

from dotenv import load_dotenv
import os

import lark_oapi as lark
from lark_oapi.api.bitable.v1 import AppTableRecord, CreateAppTableRecordRequest


def mask(value: str) -> str:
    """仅用于日志展示，避免输出完整密钥/Token。"""
    if not value:
        return "<empty>"
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}***{value[-4:]}"


def main() -> int:
    load_dotenv()

    app_id = (os.getenv("FEISHU_APP_ID") or "").strip()
    app_secret = (os.getenv("FEISHU_APP_SECRET") or "").strip()
    app_token = (os.getenv("BITABLE_APP_TOKEN") or "").strip()
    table_id = (os.getenv("BITABLE_TABLE_ID") or "").strip()

    for name, value in (("FEISHU_APP_ID", app_id), ("FEISHU_APP_SECRET", app_secret)):
        if not value or "请填写" in value:
            print(
                f"[错误] 环境变量 {name} 未配置或仍为模板占位值（当前：{mask(value)}）。\n"
                f"请打开项目根目录 .env，将 {name} 替换为飞书开放平台自建应用的真实凭证后重试。",
                flush=True,
            )
            return 1

    if not app_token or "请填写" in app_token:
        print(
            f"[错误] BITABLE_APP_TOKEN 未正确配置（当前：{mask(app_token)}），请检查 .env。",
            flush=True,
        )
        return 1

    if not table_id or "请填写" in table_id:
        print(
            f"[错误] BITABLE_TABLE_ID 未正确配置（当前：{mask(table_id)}），请检查 .env。",
            flush=True,
        )
        return 1

    client = (
        lark.Client.builder()
        .app_id(app_id)
        .app_secret(app_secret)
        .log_level(lark.LogLevel.ERROR)
        .build()
    )

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = [
        {
            "时间": now,
            "任务名": "stage1_conn_ok.py",
            "结局状态": "成功",
            "启动参数": "--batch-size 32 --lr 1e-4",
            "Git版本": "init001",
            "核心指标与原因": "val_acc: 0.9125 | 连通性测试(成功分流)",
            "处置动作": "自动归档",
        },
        {
            "时间": now,
            "任务名": "stage1_conn_fail.py",
            "结局状态": "OOM失败",
            "启动参数": "--batch-size 64",
            "Git版本": "init001",
            "核心指标与原因": "CUDA out of memory | 连通性测试(错题分流)",
            "处置动作": "待人工确认",
        },
    ]

    all_ok = True
    for idx, fields in enumerate(rows, start=1):
        record = AppTableRecord.builder().fields(fields).build()
        request = (
            CreateAppTableRecordRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .request_body(record)
            .build()
        )
        response = client.bitable.v1.app_table_record.create(request)

        if not response.success():
            all_ok = False
            log_id = response.get_log_id()
            print(
                f"[失败] 第 {idx} 条记录写入失败：\n"
                f"  code   = {response.code}\n"
                f"  msg    = {response.msg}\n"
                f"  log_id = {log_id}\n"
                "排查建议：\n"
                "  1) 核对 .env 中 FEISHU_APP_ID / FEISHU_APP_SECRET 是否为真实应用凭证；\n"
                "  2) 确认应用已开通 bitable:app 读写权限，且已发布测试版本使权限生效；\n"
                "  3) 确认 BITABLE_APP_TOKEN / BITABLE_TABLE_ID 正确，且机器人/应用已被添加为多维表格协作者；\n"
                "  4) 核对表头字段名是否严格为：时间、任务名、结局状态、启动参数、Git版本、核心指标与原因、处置动作；\n"
                "  5) 若为权限或网络问题，可凭 log_id 到飞书开放平台应用日志中排查。",
                flush=True,
            )
            break

        record_id = response.data.record.record_id if response.data and response.data.record else None
        print(f"[成功] 第 {idx} 条记录已写入，record_id = {record_id}", flush=True)

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
