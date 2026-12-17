# -*- coding: utf-8 -*-
"""模拟静默假死（进程存活但日志静止、无算力消耗）靶子。"""

import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

print("[mock_hang] 初始化数据集加载器...", flush=True)
print("[mock_hang] 开始训练，进入等待状态...", flush=True)

while True:
    time.sleep(10)
