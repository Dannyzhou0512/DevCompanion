"""Reproducible v3 experiment-log benchmark with exact per-sample comparisons."""
import json

from client.metrics import MetricTracker, extract_hyperparameters
from client.sanitizer import sanitize_args_with_count, sanitize_text


CASES = [
    ("pytorch", ["Epoch 1/2 | val_acc: 0.8 | train_loss: 0.6",
                 "Epoch 2/2 | val_acc: 0.9 | train_loss: 0.4"],
     {"epoch": 2, "val_acc": .9, "train_loss": .4}, {"best_epoch": 2, "val_acc": .9, "train_loss": .4}),
    ("keras", ["Epoch 1/2", "40/40 - 12s - loss: 0.2 - accuracy: 0.87 - val_accuracy: 0.94",
                "Epoch 2/2", "40/40 - 11s - loss: 0.1 - accuracy: 0.95 - val_accuracy: 0.92"],
     {"epoch": 2, "loss": .1, "acc": .95, "val_acc": .92},
     {"best_epoch": 1, "loss": .1, "acc": .95, "val_acc": .94}),
    ("xgboost", ["[0]\teval-rmse:1.2", "[1]\teval-rmse:0.8", "[2]\teval-rmse:0.9"],
     {"epoch": 2, "rmse": .9}, {"best_epoch": 1, "rmse": .8}),
    ("regression", ["RMSE=2.25, MAE=1.8", "RMSE=2.5, MAE=1.6"],
     {"rmse": 2.5, "mae": 1.6}, {"rmse": 2.25, "mae": 1.6}),
    ("zh", ["\u8f6e\u6b21\uff1a3 | \u9a8c\u8bc1\u51c6\u786e\u7387\uff1a88% | \u9a8c\u8bc1\u635f\u5931\uff1a.45",
            "\u8f6e\u6b21\uff1a4 | \u9a8c\u8bc1\u51c6\u786e\u7387\uff1a87% | \u9a8c\u8bc1\u635f\u5931\uff1a.41"],
     {"epoch": 4, "val_acc": .87, "val_loss": .41}, {"best_epoch": 3, "val_acc": .88, "val_loss": .41}),
    ("f1-auc", ["epoch=2 F1=0.7 AUC=0.9", "epoch=3 F1=0.8 AUC=0.85"],
     {"epoch": 3, "f1": .8, "auc": .85}, {"best_epoch": 3, "f1": .8, "auc": .9}),
    ("early-best", ["Epoch 1 val_acc=.99", *["step 4200 elapsed 00:00:09"] * 80, "Epoch 9 val_acc=.8"],
     {"epoch": 9, "val_acc": .8}, {"best_epoch": 1, "val_acc": .99}),
    ("explicit-epoch", ["Epoch 2 val_acc=.96", "Epoch 3 val_acc=.90",
                        "Best Epoch: 3 | val_acc=.90 | val_loss=.25"],
     {"epoch": 3, "val_acc": .9}, {"best_epoch": 3, "val_acc": .9, "val_loss": .25}),
    ("explicit-metric", ["loss=0.12 val_acc=.88", "best_val_acc=.84 best_epoch=9"],
     {"loss": .12, "val_acc": .88}, {"loss": .12, "val_acc": .84, "best_epoch": 9}),
    ("exponents", ["Epoch [12/20] train_acc=9.1e-1 loss=2e-3", "Epoch [20/20] train_acc=.89 loss=1e-3"],
     {"epoch": 20, "train_acc": .89, "loss": .001},
     {"best_epoch": 20, "train_acc": .91, "loss": .001}),
    ("noise", ["2026-12-18 19:42:00 port=8080 IP=192.0.2.2", "read 18 samples after 2h",
               "my_loss=0.1 error_code=3 loss=73ms loss=-1e999 loss=NaN"],
     {}, {}),
    ("mixed-noise", ["INFO: 14:12:13 TCP :8000 | loss: .53 | port: 9000", "ETA=45 packets=170"],
     {"loss": .53}, {"loss": .53}),
    ("equal-best", ["Epoch 5 val_acc=.82", "Epoch 6 val_acc=.82"],
     {"epoch": 6, "val_acc": .82}, {"best_epoch": 5, "val_acc": .82}),
    ("credential-log", ["Authorization: Basic synthetic-private", "epoch=1 val_acc=.42 token=synthetic-private"],
     {"epoch": 1, "val_acc": .42}, {"best_epoch": 1, "val_acc": .42}),
    ("sklearn-eval", ["F1-score: 0.65; ROC-AUC: 0.73", "F1-score: 0.64; ROC-AUC: 0.76"],
     {"f1": .64, "auc": .76}, {"f1": .65, "auc": .76}),
]


def main() -> int:
    passed = 0
    for name, logs, final, best in CASES:
        tracker = MetricTracker()
        safe_logs = [sanitize_text(line) for line in logs]
        for line in safe_logs:
            tracker.observe(line)
        expected = {"final_metrics": final, "best_metrics": best}
        actual = tracker.summary()
        if name == "credential-log":
            args, _ = sanitize_args_with_count(["--model", "token=synthetic-private", "--seed", "7"])
            actual["private_value_retained"] = (
                "synthetic-private" in str(safe_logs + [extract_hyperparameters(args)])
            )
            expected["private_value_retained"] = False
        differences = {
            key: {"expected": value, "actual": actual.get(key)}
            for key, value in expected.items() if actual.get(key) != value
        }
        passed += not differences
        print(f"[metrics] {name}: {json.dumps(differences, ensure_ascii=True) if differences else 'OK (no differences)'}")
    accuracy = passed / len(CASES)
    print(f"[metrics] exact sample accuracy: {passed}/{len(CASES)} ({accuracy:.2%}), v3 target >=92%")
    return int(accuracy < .92)


if __name__ == "__main__":
    raise SystemExit(main())
