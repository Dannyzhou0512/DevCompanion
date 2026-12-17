# -*- coding: utf-8 -*-
"""模拟正常完成的训练任务靶子。"""

import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

for epoch in range(1, 4):
    time.sleep(1)
    train_loss = 0.5 / epoch
    val_acc = 0.85 + epoch * 0.02
    print(
        f"Epoch {epoch:02d} | train_loss: {train_loss:.4f} | val_acc: {val_acc:.4f}",
        flush=True,
    )

print("Training finished! val_acc: 0.9100", flush=True)
sys.exit(0)
