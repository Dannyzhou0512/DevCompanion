"""Bounded numeric summaries of sanitized training output."""
import math
import re

HIGHER_IS_BETTER = {"acc", "val_acc", "train_acc", "f1", "auc"}
LOWER_IS_BETTER = {"loss", "val_loss", "train_loss", "rmse", "mae"}
# The inferred best epoch describes the first available metric in this order.
PRIMARY_METRICS = ("val_acc", "val_loss", "rmse", "mae", "f1", "auc",
                   "acc", "loss", "train_acc", "train_loss")
ALIASES = {
    "accuracy": "acc", "val_accuracy": "val_acc", "train_accuracy": "train_acc",
    "eval_rmse": "rmse", "validation_rmse": "rmse", "eval_mae": "mae",
    "validation_mae": "mae", "f1_score": "f1", "roc_auc": "auc",
    "\u51c6\u786e\u7387": "acc", "\u9a8c\u8bc1\u51c6\u786e\u7387": "val_acc",
    "\u635f\u5931": "loss", "\u9a8c\u8bc1\u635f\u5931": "val_loss",
    "\u5747\u65b9\u6839\u8bef\u5dee": "rmse",
}
_NAMES = "|".join(sorted(HIGHER_IS_BETTER | LOWER_IS_BETTER | ALIASES.keys(),
                         key=lambda name: (-len(name), name))).replace("_", "[-_]")
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?"
_METRIC = re.compile(
    rf"(?<![\w./-])(?P<best>best[_ -]+)?(?P<name>{_NAMES})\s*[:=\uff1a]\s*"
    rf"(?P<value>{_NUMBER})(?P<pct>\s*%)?(?=$|[\s,;|\])\}}])",
    re.IGNORECASE,
)
_EPOCH = re.compile(
    r"(?<![\w.-])(?P<best>best[_ -]+)?epoch\s*(?:[:=\uff1a]\s*)?\[?(\d{1,9})"
    r"(?=$|[\s/,:;|\]])", re.IGNORECASE,
)
_CN_EPOCH = re.compile(r"(?:\u6700\u4f73)?\u8f6e\u6b21\s*[:=\uff1a]\s*(\d{1,9})(?!\d)")
_XGBOOST_ROUND = re.compile(r"^\s*\[(\d{1,9})\]\s+")
_HPARAM_NAMES = {"batch_size", "lr", "epochs", "model", "seed"}


def extract_hyperparameters(safe_argv: list[str]) -> dict:
    result = {}
    for index, arg in enumerate(safe_argv):
        if arg == "--":
            break
        option, separator, value = arg.partition("=")
        name = option[2:].replace("-", "_") if option.startswith("--") else ""
        if name not in _HPARAM_NAMES:
            continue
        if not separator:
            value = safe_argv[index + 1] if index + 1 < len(safe_argv) else ""
        if not value or value.startswith("--"):
            continue
        if name == "model":
            result[name] = value[:120]
            continue
        if not re.fullmatch(_NUMBER, value, re.IGNORECASE) or len(value) > 32:
            continue
        number = float(value)
        if math.isfinite(number) and abs(number) <= 1e15:
            if name == "lr":
                result[name] = number
            elif number.is_integer():
                result[name] = int(number)
    return result


class MetricTracker:
    def __init__(self):
        self.final = {}
        self.observed_best = {}
        self.explicit_best = {}
        self.best_epochs = {}
        self.epoch = None
        self.best_epoch = None

    def observe(self, line: str) -> None:
        epoch = _EPOCH.search(line)
        chinese_epoch = _CN_EPOCH.search(line)
        xgboost_round = _XGBOOST_ROUND.match(line)
        best_line = bool((epoch and epoch["best"]) or
                         (chinese_epoch and chinese_epoch[0].startswith("\u6700\u4f73")))
        if best_line:
            self.best_epoch = int((epoch or chinese_epoch).group(2 if epoch else 1))
        elif epoch or chinese_epoch or xgboost_round:
            self.epoch = int((epoch or chinese_epoch or xgboost_round).group(2 if epoch else 1))
            self.final["epoch"] = self.epoch

        for match in _METRIC.finditer(line):
            name = match["name"].lower().replace("-", "_")
            name = ALIASES.get(name, name)
            value = float(match["value"])
            if not math.isfinite(value):
                continue
            if match["pct"]:
                value /= 100
            if best_line or match["best"]:
                self.explicit_best[name] = value
                continue
            self.final[name] = value
            previous = self.observed_best.get(name)
            if previous is None or (value > previous if name in HIGHER_IS_BETTER else value < previous):
                self.observed_best[name] = value
                self.best_epochs[name] = self.epoch

    def summary(self) -> dict:
        best = self.observed_best | self.explicit_best
        best_epoch = self.best_epoch
        if best_epoch is None and not self.explicit_best:
            best_epoch = next((self.best_epochs[key] for key in PRIMARY_METRICS
                               if self.best_epochs.get(key) is not None), None)
        if best_epoch is not None:
            best["best_epoch"] = best_epoch
        return {"final_metrics": self.final.copy(), "best_metrics": best}
