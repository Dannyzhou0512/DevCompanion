# -*- coding: utf-8 -*-
"""模拟包含敏感凭证（均为虚构占位数据）的报错日志靶子。"""

import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

print("Traceback (most recent call last):", file=sys.stderr, flush=True)
print('  File "tests/mock_secret.py", line 15, in <module>', file=sys.stderr, flush=True)
print("    client = connect(host, token)", file=sys.stderr, flush=True)
print(
    "ConnectionError: failed to reach http://192.168.1.105:8080/health "
    "with API_KEY=sk-proj-98a7b6c5d4e3f2a10987654321fedcba",
    file=sys.stderr,
    flush=True,
)
print(
    "DatabaseError: could not connect to "
    "postgres://admin:SuperSecretPass123@10.0.0.12:5432/exp",
    file=sys.stderr,
    flush=True,
)
sys.exit(1)
