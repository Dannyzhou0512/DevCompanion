"""Validation at the server boundary for experimental results."""
import math

from server.sanitizer import sanitize_text

METRICS = ("val_acc", "acc", "train_acc", "loss", "val_loss", "train_loss",
           "rmse", "mae", "f1", "auc")
HYPERPARAMETERS = ("batch_size", "lr", "epochs", "seed", "model")


def clean_results(final_metrics: dict, best_metrics: dict, hyperparameters: dict) -> dict:
    result = {}
    for section, values, allowed in (
        ("final_metrics", final_metrics, (*METRICS, "epoch")),
        ("best_metrics", best_metrics, (*METRICS, "best_epoch")),
        ("hyperparameters", hyperparameters, HYPERPARAMETERS),
    ):
        cleaned = {}
        for key in allowed:
            value = values.get(key)
            if key == "model":
                if isinstance(value, str):
                    safe = sanitize_text(value)[:120]
                    if safe:
                        cleaned[key] = safe
            elif type(value) in (float, int) and abs(value) <= 1e15 and math.isfinite(value):
                cleaned[key] = value
        if cleaned:
            result[section] = cleaned
    return result
