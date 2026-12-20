"""Local observation state and incident lifetimes."""
import math
import os
import time
import uuid
from dataclasses import dataclass

from .activity import Activity


def positive(value, default, maximum=3600):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if 0 < number <= maximum else default


@dataclass(frozen=True)
class MonitorSettings:
    silence: float
    health: float = 60
    sample_interval: float = 5
    idle_samples: int = 3
    threshold: float = 5
    wait: int = 120
    auto_terminate: bool = False
    cpu_only: bool = False

    @classmethod
    def from_env(cls, silence, health):
        return cls(
            silence, health,
            positive(os.getenv("DC_ACTIVITY_INTERVAL"), 5, 60),
            max(2, int(positive(os.getenv("DC_HANG_IDLE_SAMPLES"), 3, 60))),
            positive(os.getenv("DC_ACTIVITY_THRESHOLD"), 5, 100),
            math.ceil(positive(os.getenv("DC_HANG_DECISION_TIMEOUT"), 120, 600)),
            os.getenv("DC_HANG_AUTO_TERMINATE") == "1",
            os.getenv("DC_HANG_UNKNOWN_POLICY") == "cpu_only",
        )


class RunMonitor:
    def __init__(self, settings, *, restarted=False, emit=None, poll=None, clock=time.monotonic):
        self.settings = settings
        self.restarted = restarted
        self.emit = emit
        self.poll = poll
        self.clock = clock
        self.incident_id = None
        self.deadline = 0
        self.silence_start = 0
        self.last_output = 0
        self.health_status = None
        self.health_progress = False
        self.idle_samples = 0
        self.activity = Activity()
        self.sampled_at = None
        self.last_reported = None
        self.next_poll = 0
        self.action = None
        self.started = None

    def _event(self, event, **fields):
        labels = {
            "suspected": "疑似假死，进程继续运行，等待处置",
            "process_started": "重跑进程已启动，进入健康观察窗",
            "recovered": "恢复成功",
            "recovery_stalled": "恢复未进展，转人工处置，进程继续运行",
        }
        if event in labels:
            print(f"[client] {labels[event]}", flush=True)
        return bool(self.emit and self.emit(event, **fields))

    def on_spawn(self, now):
        self.started = now
        self.silence_start = self.last_output = now
        if self.restarted:
            self._event("process_started")

    def tick(self, now, last_output, sample=None):
        output_changed = last_output > self.last_output
        if output_changed:
            self.last_output = last_output
            self.health_progress = True
        if sample is not None:
            self.activity = sample
            self.sampled_at = now
        fresh = self.sampled_at is not None and now - self.sampled_at <= self.settings.sample_interval + 9
        if not fresh:
            self.idle_samples = 0
        state = (self.activity if fresh else Activity()).state(self.settings.threshold, self.settings.cpu_only)
        if output_changed or (sample is not None and state == "active"):
            self.silence_start = now
            self.idle_samples = 0
            if self.incident_id:
                self.close("progress")
        if sample is not None:
            if state == "active":
                self.health_progress = True
            # Count fresh samples only. Missing attribution resets a default idle streak.
            self.idle_samples = self.idle_samples + 1 if state == "idle" else 0

        if self.restarted and self.health_status is None:
            if now - self.started >= self.settings.health:
                self._health("recovered" if self.health_progress else "recovery_stalled")
            return None
        if self.health_status == "recovery_stalled":
            return None

        if self.incident_id:
            if now >= self.deadline:
                confirmed_idle = state == "idle" and self.idle_samples >= self.settings.idle_samples
                self.close("wait_expired")
                if self.settings.auto_terminate and confirmed_idle:
                    return "terminate"
            elif self.poll and now >= self.next_poll:
                self.next_poll = now + 2
                self.action = self.poll(self.incident_id)
                if self.action:
                    if self.action["action"] == "continue_wait":
                        print("[client] 已收到继续等待指令，重新计时", flush=True)
                        self.close("continue_wait", notify=False)
                        self.action = None
                    else:
                        print("[client] 已收到处置指令，正在清理进程树", flush=True)
                        return self.action["action"]
            return None

        if now - self.silence_start < self.settings.silence:
            return None
        if state == "sampling_unavailable":
            classification = (state, self.activity.gpu_attribution)
            if classification != self.last_reported:
                self.last_reported = classification
                print(f"[client] {state}; gpu_attribution={classification[1]}，保留进程", flush=True)
        if state == "idle" and self.idle_samples >= self.settings.idle_samples:
            self.incident_id = uuid.uuid4().hex
            self.deadline = now + self.settings.wait
            self.next_poll = now
            self._event(
                "suspected", incident_id=self.incident_id, wait_sec=self.settings.wait,
                gpu_attribution=self.activity.gpu_attribution,
            )
        return None

    def close(self, reason, *, notify=True):
        incident_id, self.incident_id = self.incident_id, None
        self.silence_start = self.clock()
        self.idle_samples = 0
        if incident_id and notify:
            self._event("close", incident_id=incident_id, reason=reason)

    def _health(self, status):
        self.health_status = status
        if status != "fast_crash":
            self._event(status)
        else:
            print("[client] 快速连崩熔断，停止重试", flush=True)

    def on_exit(self, now, exit_code):
        if self.incident_id and not self.action:
            self.close("process_exited")
        if self.restarted and self.health_status is None:
            if exit_code == 0:
                self._health("recovered")
            elif self.started is None or now - self.started < self.settings.health:
                self._health("fast_crash")
            else:
                self._health("recovered" if self.health_progress else "recovery_stalled")
        return self.health_status
