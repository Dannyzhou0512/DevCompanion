# -*- coding: utf-8 -*-
"""模拟显存溢出（CUDA OOM）靶子：batch_size > 32 时崩溃。"""

import argparse
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

parser = argparse.ArgumentParser(description="Mock training task for OOM scenario")
parser.add_argument("--batch-size", type=int, default=64)
args = parser.parse_args()

if args.batch_size > 32:
    time.sleep(1)
    print("Traceback (most recent call last):", file=sys.stderr, flush=True)
    print('  File "tests/mock_oom.py", line 23, in <module>', file=sys.stderr, flush=True)
    print("    loss.backward()", file=sys.stderr, flush=True)
    print(
        "RuntimeError: CUDA out of memory. Tried to allocate 2.40 GiB "
        "(GPU 0; 8.00 GiB total capacity)",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(1)

time.sleep(2)
print("Epoch 10 | val_acc: 0.9080, loss: 0.231", flush=True)
sys.exit(0)
