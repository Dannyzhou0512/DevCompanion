# -*- coding: utf-8 -*-
"""飞书 WebSocket 长连接独立进程入口：python -m server.feishu_worker"""

import sys

import lark_oapi as lark

from server import config
from server.feishu_bot import build_event_handler


def _is_configured(value: str) -> bool:
    return bool(value) and "请填写" not in value


def main() -> int:
    if not _is_configured(config.FEISHU_APP_ID) or not _is_configured(config.FEISHU_APP_SECRET):
        print(
            "[错误] FEISHU_APP_ID / FEISHU_APP_SECRET 未配置或仍为占位符，"
            "请检查项目根目录 .env 后重试。",
            flush=True,
        )
        return 1

    event_handler = build_event_handler()
    ws_client = lark.ws.Client(
        config.FEISHU_APP_ID,
        config.FEISHU_APP_SECRET,
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
    )
    print("[启动] 飞书 WebSocket 长连接客户端启动中...", flush=True)
    try:
        ws_client.start()
    except KeyboardInterrupt:
        print("[退出] 已收到中断信号，飞书长连接结束。", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[错误] 飞书长连接启动失败：{type(exc).__name__}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
