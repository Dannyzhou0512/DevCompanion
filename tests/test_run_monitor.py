"""Offline coverage for process activity, live card actions, and retry health."""
import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi import HTTPException

from client import activity, cli, watcher
from client.monitor import Activity, MonitorSettings, RunMonitor
from server import feishu_bot, main, run_monitor, task_state


class Clock:
    now = 0

    def __call__(self):
        return self.now


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.emit = Mock(return_value=True)
        self.poll = Mock(return_value=None)

    def monitor(self, *, restarted=False, **settings):
        monitor = RunMonitor(MonitorSettings(10, **settings), restarted=restarted,
                             emit=self.emit, poll=self.poll, clock=self.clock)
        monitor.on_spawn(0)
        return monitor

    def tick(self, monitor, now, sample=None, log=0):
        self.clock.now = now
        return monitor.tick(now, log, sample)

    def make_idle(self, monitor):
        for now in (5, 10, 15):
            self.assertIsNone(self.tick(monitor, now, Activity(0, 0, "per_pid")))

    def test_slow_epoch_with_cpu_or_pid_gpu_activity(self):
        for sample in (Activity(20), Activity(None, 30, "per_pid")):
            with self.subTest(sample=sample):
                monitor = self.monitor()
                for now in range(5, 90, 5):
                    self.assertIsNone(self.tick(monitor, now, sample))
                self.assertIsNone(monitor.incident_id)
        self.emit.assert_not_called()

    def test_idle_notifies_before_disposition_and_duplicate_wait_restarts_timer(self):
        monitor = self.monitor(wait=20)
        self.make_idle(monitor)
        incident = monitor.incident_id
        self.assertIsNotNone(incident)
        self.emit.assert_called_once_with("suspected", incident_id=incident, wait_sec=20,
                                          gpu_attribution="per_pid")
        self.poll.return_value = {"action": "continue_wait"}
        self.assertIsNone(self.tick(monitor, 16))
        self.poll.assert_called_once_with(incident)
        self.assertIsNone(monitor.incident_id)
        for now in (18, 20, 24):
            self.tick(monitor, now, Activity(0, 0, "per_pid"))
        self.assertIsNone(monitor.incident_id)
        self.assertIsNone(self.tick(monitor, 26, Activity(0, 0, "per_pid")))
        self.assertNotEqual(incident, monitor.incident_id)

    def test_default_keeps_process_at_expiry_and_opt_in_requires_fresh_idle(self):
        for setting, final_sample, expected in (
            (False, Activity(0, 0), None),
            (True, Activity(0, 0), "terminate"),
            (True, Activity(0, None, "shared_unknown"), None),
            (True, None, None),
        ):
            with self.subTest(setting=setting, final_sample=final_sample):
                monitor = self.monitor(wait=20, auto_terminate=setting)
                self.make_idle(monitor)
                for now in (17, 22, 27):
                    self.tick(monitor, now, Activity(0, 0))
                if final_sample is None:
                    monitor.sampled_at = 15
                self.assertEqual(self.tick(monitor, 35, final_sample), expected)

    def test_unavailable_or_shared_gpu_keeps_process_by_default(self):
        for sample in (Activity(), Activity(0, None, "shared_unknown")):
            monitor = self.monitor(auto_terminate=True)
            for now in range(5, 90, 5):
                self.assertIsNone(self.tick(monitor, now, sample))
            self.assertIsNone(monitor.incident_id)
        monitor = self.monitor(cpu_only=True)
        for now in (5, 10, 15):
            self.tick(monitor, now, Activity(0))
        self.assertIsNotNone(monitor.incident_id)

    def test_gpu_sampler_ignores_foreign_pid_and_unsupported_metrics(self):
        with patch.object(activity, "_tool", return_value="# gpu pid type sm\n0 42 C 97\n"):
            self.assertEqual(activity._gpu_activity({101}), (None, "shared_unknown"))
            self.assertEqual(activity._gpu_activity({42}), (97.0, "per_pid"))
        with patch.object(activity, "_tool", return_value="0 42 C -\n"):
            self.assertEqual(activity._gpu_activity({42}), (None, "shared_unknown"))
        with patch.object(activity, "_tool", side_effect=FileNotFoundError):
            self.assertEqual(activity._gpu_activity({42}), (None, "sampling_unavailable"))

    def test_tree_cpu_includes_children_and_excludes_other_tasks(self):
        snapshots = [
            {1: (0, 1, "one", 0), 2: (1, 2, "two", 1), 3: (0, 3, "three", 1)},
            {1: (0, 1, "one", 0), 2: (1, 2, "two", 2), 3: (0, 3, "three", 8)},
        ]
        with patch.object(activity.sys, "platform", "linux"), \
             patch.object(activity, "_linux_processes", side_effect=snapshots), \
             patch.object(activity.time, "monotonic", side_effect=[1, 3]), \
             patch.object(activity, "_gpu_activity", return_value=(None, "shared_unknown")) as gpu:
            sample = activity.ProcessActivity(1)
            self.assertIsNone(sample().cpu)
            self.assertEqual(sample().cpu, 50)
        gpu.assert_called_with({1, 2})

    def test_health_window_fast_crash_stall_activity_logs_and_short_success(self):
        fast = self.monitor(restarted=True)
        self.assertEqual(fast.on_exit(59, 1), "fast_crash")
        stalled = self.monitor(restarted=True)
        self.tick(stalled, 59, Activity())
        self.assertIsNone(stalled.health_status)
        self.tick(stalled, 60, Activity())
        self.assertEqual(stalled.health_status, "recovery_stalled")
        self.assertEqual(stalled.on_exit(70, 1), "recovery_stalled")
        for sample, log in ((Activity(10), 0), (Activity(), 30)):
            healthy = self.monitor(restarted=True)
            self.tick(healthy, 30, sample, log)
            self.tick(healthy, 60, Activity(), log)
            self.assertEqual(healthy.health_status, "recovered")
            self.assertEqual(healthy.on_exit(70, 2), "recovered")
        short = self.monitor(restarted=True)
        self.assertEqual(short.on_exit(1, 0), "recovered")
        never_spawned = RunMonitor(MonitorSettings(10), restarted=True)
        self.assertEqual(never_spawned.on_exit(1, 127), "fast_crash")


class EventDB:
    def __init__(self, task, user):
        self.task, self.user = task, user
        self.events = []
        self.commits = 0

    def get(self, model, key, **kw):
        return self.user if model is feishu_bot.User else self.task

    def add(self, event):
        self.events.append(event)

    def commit(self):
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def latest(self, db, task_id, *types):
        return next((event.payload for event in reversed(self.events)
                     if event.task_id == task_id and event.event_type in types), {})


class ServerMonitorTests(unittest.TestCase):
    def setUp(self):
        self.task = SimpleNamespace(id="task", user_id=1, agent_id="agent", task_name="train",
                                    status="running", retry_count=0, started_at=None)
        self.user = SimpleNamespace(id=1, feishu_open_id="test-owner", is_active=True)
        self.db = EventDB(self.task, self.user)
        for module in (main, run_monitor, task_state):
            patcher = patch.object(module, "latest_payload", self.db.latest)
            patcher.start()
            self.addCleanup(patcher.stop)
        for module, name, value in (
            (main, "_validated_root", "root"), (feishu_bot, "root_for_task", "root"),
            (main, "_get_owned_agent", SimpleNamespace(id="agent")),
            (run_monitor, "send_monitor_card", True), (feishu_bot, "SessionLocal", self.db),
        ):
            patcher = patch.object(module, name, return_value=value)
            mock = patcher.start()
            self.addCleanup(patcher.stop)
            if name == "send_monitor_card":
                self.cards = mock
        self.incident = "a" * 32

    def start(self, parent=None, protocol=1):
        run_monitor.add_event(self.db, self.task, "task_started", {
            "monitor_protocol": protocol, "root_task_id": "root", "parent_task_id": parent,
        })

    def send_event(self, event, **kwargs):
        return main.report_monitor_event(
            self.task.id, run_monitor.MonitorEventIn(event=event, **kwargs), self.user, self.db,
        )

    def click(self, action):
        data = {"task_id": self.task.id, "action": action, "incident_id": self.incident}
        event = SimpleNamespace(event=SimpleNamespace(
            action=SimpleNamespace(value=data), operator=SimpleNamespace(open_id=self.user.feishu_open_id),
        ))
        return feishu_bot._handle_card_action(event)

    def test_wait_click_is_task_scoped_commit_first_and_idempotent(self):
        self.start()
        self.send_event("suspected", incident_id=self.incident)
        self.send_event("suspected", incident_id=self.incident)
        self.cards.assert_called_once()
        count_before = self.db.commits
        with patch.object(feishu_bot.redis_client, "push_command") as push:
            push.side_effect = lambda *_: self.assertGreater(self.db.commits, count_before)
            self.click("continue_wait")
            self.click("force_restart")
            push.assert_called_once()
        command = task_state.task_command(self.db, self.task.id)
        self.assertEqual(command["action"], "continue_wait")
        self.assertEqual(main.get_agent_commands("agent", "task", self.user, self.db), {"command": None})
        response = main.get_agent_commands("agent", "task", self.user, self.db, incident_id=self.incident)
        self.assertEqual(response["command"], command)
        body = main.ActionResultIn(action="continue_wait", status="waiting", command_id=command["command_id"])
        main.report_action_result("task", body, self.user, self.db)
        commits = self.db.commits
        main.report_action_result("task", body, self.user, self.db)
        self.click("force_restart")
        self.assertEqual(self.db.commits, commits)
        self.assertEqual(self.task.status, "running")
        self.assertEqual(task_state.active_incident(self.db, self.task), {})

    def test_legacy_and_inactive_window_cannot_queue_restart(self):
        self.start(protocol=None)
        with self.assertRaises(HTTPException):
            self.send_event("suspected", incident_id=self.incident)
        with patch.object(feishu_bot.redis_client, "push_command") as push:
            self.click("force_restart")
            self.start()
            self.send_event("suspected", incident_id=self.incident)
            self.user.is_active = False
            self.click("force_restart")
            self.user.is_active = True
            self.send_event("close", incident_id=self.incident, reason="progress")
            self.click("force_restart")
            push.assert_not_called()

    def test_force_restart_commits_only_after_cleanup_and_respects_budget(self):
        self.start()
        self.send_event("suspected", incident_id=self.incident)
        self.click("force_restart")
        command = task_state.task_command(self.db, self.task.id)
        self.assertEqual(command["action"], "force_restart")
        body = main.ActionResultIn(action="force_restart", status="action_received", command_id=command["command_id"])
        main.report_action_result("task", body, self.user, self.db)
        self.assertEqual(self.task.status, "running")
        self.assertEqual(self.task.retry_count, 0)
        with patch.object(run_monitor, "enqueue_task_archive") as archive:
            body = main.TaskFinishIn(exit_code=-1, monitor_command_id=command["command_id"])
            result = main.finish_task("task", body, self.user, self.db)
            main.finish_task("task", body, self.user, self.db)
            archive.assert_called_once()
        self.assertEqual(result, {"status": "restarting", "awaiting_command": False, "retry_count": 1})
        self.task.status = "running"
        self.task.retry_count = feishu_bot.server_config.MAX_AUTO_RETRIES
        self.incident = "b" * 32
        self.send_event("close", incident_id="a" * 32, reason="process_exited")
        self.send_event("suspected", incident_id=self.incident)
        self.click("force_restart")
        self.assertEqual(task_state.task_command(self.db, self.task.id)["action"], "abort")

    def test_unconfirmed_cleanup_stops_before_creating_a_retry(self):
        self.start()
        self.send_event("suspected", incident_id=self.incident)
        self.click("force_restart")
        command = task_state.task_command(self.db, self.task.id)
        main.report_action_result("task", main.ActionResultIn(
            action="force_restart", status="action_received", command_id=command["command_id"],
        ), self.user, self.db)
        with patch.object(run_monitor, "enqueue_task_archive") as archive:
            body = main.TaskFinishIn(exit_code=-1, monitor_command_id=command["command_id"],
                                    monitor_cleanup_failed=True)
            reply = main.finish_task("task", body, self.user, self.db)
        archive.assert_called_once()
        self.assertEqual(reply, {"status": "failed", "awaiting_command": False, "retry_count": 0})
        self.assertEqual(self.cards.call_args.args[2], "cleanup_failed")

    def test_fast_crash_from_authorized_child_is_terminal_and_archived_once(self):
        self.start(parent="prior-task")
        self.send_event("process_started")
        self.send_event("process_started")
        body = main.TaskFinishIn(exit_code=1, recovery_result="fast_crash")
        with patch.object(run_monitor, "enqueue_task_archive") as archive, \
             patch.object(main, "send_failure_card") as ordinary:
            self.assertEqual(main.finish_task("task", body, self.user, self.db), {
                "status": "circuit_broken", "retry_count": 0, "awaiting_command": False,
            })
            self.assertFalse(main.finish_task("task", body, self.user, self.db)["awaiting_command"])
        archive.assert_called_once()
        ordinary.assert_not_called()
        self.assertEqual([call.args[2] for call in self.cards.call_args_list], ["process_started", "fast_crash"])

    def test_stalled_child_cannot_get_another_auto_retry_card(self):
        self.start(parent="prior-task")
        self.send_event("process_started")
        self.send_event("recovery_stalled")
        self.send_event("recovery_stalled")
        self.assertEqual(self.task.status, "running")
        body = main.TaskFinishIn(exit_code=1, recovery_result="recovery_stalled")
        with patch.object(run_monitor, "enqueue_task_archive"), patch.object(main, "send_failure_card") as ordinary:
            self.assertFalse(main.finish_task("task", body, self.user, self.db)["awaiting_command"])
            self.assertFalse(main.finish_task("task", body, self.user, self.db)["awaiting_command"])
        ordinary.assert_not_called()
        self.assertEqual([call.args[2] for call in self.cards.call_args_list], [
            "process_started", "recovery_stalled",
        ])


class ClientMonitorTests(unittest.TestCase):
    def run_cli(self, responder, command, **patches):
        client = httpx.Client
        transport = httpx.MockTransport(responder)
        cfg = SimpleNamespace(server_url="http://offline", api_token="offline-fixture",
                              agent_name="agent", hostname="host")
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(cli, "load_config", return_value=cfg))
            stack.enter_context(patch.object(cli, "_start_heartbeat"))
            stack.enter_context(patch.object(cli, "_get_git_commit", return_value="test"))
            stack.enter_context(patch.object(cli.httpx, "Client",
                                side_effect=lambda **kw: client(transport=transport, **kw)))
            for name, value in patches.items():
                stack.enter_context(patch.object(watcher, name, value))
            with contextlib.redirect_stdout(io.StringIO()):
                return cli.main(command)

    def test_force_restart_validates_task_cleans_tree_and_reuses_local_argv(self):
        calls = []
        current = ""
        polls = 0
        acknowledgments = 0
        incident_id = None

        def dispatch(request):
            nonlocal current, polls, incident_id, acknowledgments
            path = request.url.path
            body = json.loads(request.content) if request.content else {}
            calls.append((path, body))
            if path.endswith("/register"):
                return httpx.Response(200, json={"agent_id": "agent"})
            if path.endswith("/start"):
                current = "child" if body["parent_task_id"] else "parent"
                return httpx.Response(200, json={"task_id": current, "monitor_protocol": 1})
            if path.endswith("/commands"):
                polls += 1
                self.assertEqual(request.url.params["incident_id"], incident_id)
                return httpx.Response(200, json={"command": {
                    "action": "force_restart", "task_id": "other" if polls == 1 else "parent",
                    "command_id": "test-command", "incident_id": incident_id, "expires_at": time.time() + 30,
                }})
            if path.endswith("/action_result"):
                acknowledgments += 1
                if acknowledgments == 1:
                    raise httpx.ReadTimeout("response lost after commit", request=request)
            if path.endswith("/monitor"):
                if body["event"] == "suspected":
                    incident_id = body["incident_id"]
            if path.endswith("/finish"):
                if current == "parent":
                    return httpx.Response(200, json={"status": "restarting", "retry_count": 1})
                return httpx.Response(200, json={"status": "succeeded"})
            return httpx.Response(200, json={"status": "recorded"})

        real_run = watcher.run_command
        real_kill = watcher._kill_process_tree
        cleaned = Mock(wraps=real_kill)
        def injected_run(*args, **kwargs):
            return real_run(*args, **kwargs, sampler_factory=lambda _: lambda: Activity(0, 0, "per_pid"))

        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"DC_ACTIVITY_INTERVAL": "0.05"}):
            flag = str(Path(directory) / "first-run")
            code = (
                "from pathlib import Path; import sys,time; p=Path(sys.argv[1]); "
                "seen=p.exists(); p.touch(); time.sleep(12 if not seen else 0)"
            )
            result = self.run_cli(dispatch, [
                "run", "--hang-timeout", "0.2", "--", sys.executable, "-c", code, flag,
            ], run_command=injected_run, _kill_process_tree=cleaned)
        self.assertEqual(result, 0)
        cleaned.assert_called_once()
        self.assertEqual(polls, 2)
        self.assertEqual(acknowledgments, 2)
        starts = [body for path, body in calls if path.endswith("/start")]
        self.assertEqual(starts[0]["argv"], starts[1]["argv"])
        self.assertEqual(starts[1]["parent_task_id"], "parent")
        self.assertEqual([path for path, _ in calls if path.endswith("/action_result")],
                         ["/api/v1/tasks/parent/action_result"] * 2)
        self.assertEqual([body["event"] for path, body in calls if path.endswith("/monitor")][-2:],
                         ["process_started", "recovered"])

    def test_quick_crash_overrides_awaiting_command_and_preserves_exit_3(self):
        starts = []
        finished = []

        def dispatch(request):
            path = request.url.path
            body = json.loads(request.content) if request.content else {}
            if path.endswith("/register"):
                return httpx.Response(200, json={"agent_id": "agent"})
            if path.endswith("/start"):
                starts.append(body)
                return httpx.Response(200, json={"task_id": str(len(starts)), "monitor_protocol": 1})
            if path.endswith("/finish"):
                finished.append(body)
                return httpx.Response(200, json={"awaiting_command": True})
            if path.endswith("/commands"):
                self.assertEqual(request.url.params["task_id"], "1")
                return httpx.Response(200, json={"command": {
                    "action": "restart_lower_bs", "task_id": "1", "command_id": "original",
                    "expires_at": time.time() + 30, "target_batch_size": 32, "retry_count": 1,
                }})
            return httpx.Response(200, json={"status": "recorded"})

        self.assertEqual(self.run_cli(dispatch, [
            "run", "--health-window=60", "--", sys.executable, "-c", "raise SystemExit(12)", "--batch-size", "64",
        ]), 3)
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[-1]["argv"][-1], "32")
        self.assertEqual(finished[-1]["recovery_result"], "fast_crash")
