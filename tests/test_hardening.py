"""Regression coverage for task routing, archive delivery, and client boundaries."""
import asyncio
import contextlib
import io
import json
import os
import signal
import sys
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import httpx
from fastapi import HTTPException
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.dialects import postgresql

from client import cli, config, watcher
from client.monitor import Activity, MonitorSettings, RunMonitor
from server import bitable_sync, diagnoser, feishu_bot, main, outbox_worker
from server.models import BitableOutbox, TaskEvent
from tests.test_stage4_unit import _FakeSession, _make_card_event


class HardeningTests(unittest.TestCase):

    def test_run_help_succeeds_without_token_or_loading_config(self):
        with patch.dict("os.environ", {"DC_API_TOKEN": ""}), \
             patch.object(cli, "load_config") as load_config, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            del os.environ["DC_API_TOKEN"]
            self.assertEqual(cli.main(["run", "--help"]), 0)
        self.assertIn("dc run", output.getvalue())
        load_config.assert_not_called()

    def test_invalid_token_is_rejected_before_http_without_echo(self):
        for invalid in ("sample\u4e2d\u6587", "sample\uff21", "sample value", " sample",
                        "sample\tvalue", "sample\n", "sample\x7f", "sample\x01"):
            with self.subTest(length=len(invalid)):
                with patch.dict("os.environ", {"DC_API_TOKEN": invalid}), \
                     patch.object(config, "load_dotenv"), \
                     patch.object(cli.httpx, "Client") as http, \
                     contextlib.redirect_stdout(io.StringIO()) as output:
                    with self.assertRaises(SystemExit) as exit_info:
                        cli.main(["run", "--", "python", "train.py"])
                self.assertEqual(exit_info.exception.code, 1)
                self.assertIn("DC_API_TOKEN", output.getvalue())
                self.assertIn("ASCII", output.getvalue())
                self.assertNotIn("sample", output.getvalue())
                self.assertNotIn(invalid, output.getvalue())
                http.assert_not_called()

    def test_same_agent_concurrent_tasks_consume_only_the_target_command(self):
        from server.redis_client import RedisClient
        from tests.run_offline import MemoryRedis

        queue = RedisClient()
        queue.client = MemoryRedis()
        agent_id = "shared-agent"
        lock = threading.Lock()
        registered, started, polled, delivered, receipts = [], {}, set(), [], {}
        finished = {}
        sent = False

        def respond(request):
            nonlocal sent
            path = request.url.path
            body = json.loads(request.content) if request.content else {}
            with lock:
                if path.endswith("/register"):
                    registered.append(body["agent_name"])
                    return httpx.Response(200, json={"agent_id": agent_id})
                if path.endswith("/start"):
                    script = Path(body["argv"][0]).stem
                    task_id = "hang" if script == "mock_hang" else ("oom-retry" if body["parent_task_id"] else "oom")
                    started[task_id] = body
                    return httpx.Response(200, json={"task_id": task_id, "root_task_id": body["root_task_id"] or task_id})
                if path.endswith("/commands"):
                    task_id = request.url.params["task_id"]
                    polled.add(task_id)
                    if not sent and {"hang", "oom"} <= polled:
                        sent = True
                        queue.push_command(agent_id, {
                            "action": "restart_lower_bs", "task_id": "oom", "command_id": "restart-oom",
                            "expires_at": time.time() + 20, "target_batch_size": 32, "retry_count": 1,
                        })
                    command = queue.pop_command(agent_id, task_id)
                    if command:
                        delivered.append((task_id, command["command_id"]))
                    return httpx.Response(200, json={"command": command})
                task_id = path.split("/")[-2]
                if path.endswith("/finish"):
                    finished[task_id] = body
                    return httpx.Response(200, json={"status": "done", "awaiting_command": task_id != "oom-retry"})
                if path.endswith("/action_result"):
                    receipts[task_id] = body
                    return httpx.Response(200, json={"status": "action_received"})
                raise AssertionError(f"unexpected mock API path: {path}")

        tests_dir = Path(__file__).resolve().parent
        python = sys.executable
        client = httpx.Client
        transport = httpx.MockTransport(respond)
        real_run = watcher.run_command

        def run_with_idle_samples(*args, **kwargs):
            return real_run(*args, **kwargs, sampler_factory=lambda _: lambda: Activity(0, 0, "per_pid"))

        def local_monitor(*args, restarted, **kwargs):
            return RunMonitor(MonitorSettings(3, sample_interval=0.1, wait=1, auto_terminate=True),
                              restarted=restarted)

        with patch.object(cli, "_run_monitor", side_effect=local_monitor), \
             patch.object(watcher, "run_command", side_effect=run_with_idle_samples), \
             patch.dict("os.environ", {"DC_SERVER_URL": "http://mock", "DC_AGENT_NAME": "shared-name",
                                       "DC_API_TOKEN": "offline-fixture"}), \
             patch.object(config, "load_dotenv"), patch.object(cli, "_start_heartbeat"), \
             patch.object(cli, "_get_git_commit", return_value="test"), \
             patch.object(cli, "POLL_INTERVAL_SEC", 0.02), patch.object(cli, "POLL_TIMEOUT_SEC", 8), \
             patch.object(cli.httpx, "Client", side_effect=lambda **kw: client(transport=transport, **kw)), \
             contextlib.redirect_stdout(io.StringIO()), ThreadPoolExecutor(max_workers=2) as pool:
            hang = pool.submit(cli.main, ["run", "--hang-timeout", "3", "--", python,
                                          str(tests_dir / "mock_hang.py")])
            oom = pool.submit(cli.main, ["run", "--", python, str(tests_dir / "mock_oom.py"),
                                         "--batch-size", "64"])
            self.assertEqual(oom.result(timeout=20), 0)
            self.assertEqual(hang.result(timeout=20), 0)

        self.assertEqual(registered, ["shared-name", "shared-name"])
        self.assertEqual(polled, {"hang", "oom"})
        self.assertEqual(delivered, [("oom", "restart-oom")])
        self.assertEqual(set(receipts), {"oom"})
        self.assertEqual(receipts["oom"]["command_id"], "restart-oom")
        self.assertEqual(receipts["oom"]["status"], "action_received")
        self.assertEqual(started["oom-retry"]["argv"][-2:], ["--batch-size", "32"])
        self.assertEqual(started["oom-retry"]["parent_task_id"], "oom")
        self.assertEqual(finished["oom-retry"]["exit_code"], 0)
        self.assertEqual(finished["hang"]["failure_type"], "hang")
        self.assertEqual(finished["hang"]["exit_code"], -1)
        self.assertGreaterEqual(finished["hang"]["duration_sec"], 3)

    def test_metrics_tracker_keeps_early_best_and_respects_explicit_values(self):
        from client.metrics import MetricTracker

        tracker = MetricTracker()
        tracker.observe("epoch=1 val_acc=.98 loss=.12")
        for _ in range(75):
            tracker.observe("2026-12-18 08:12:12 port=9000")
        tracker.observe("epoch=2 val_acc=.8 loss=.2")
        self.assertEqual(tracker.summary(), {
            "final_metrics": {"epoch": 2, "val_acc": .8, "loss": .2},
            "best_metrics": {"best_epoch": 1, "val_acc": .98, "loss": .12},
        })
        tracker.observe("Best Epoch: 2 val_acc=.8")
        self.assertEqual(tracker.summary()["best_metrics"],
                         {"best_epoch": 2, "val_acc": .8, "loss": .12})
        self.assertEqual(tracker.summary()["final_metrics"]["val_acc"], .8)

    def test_watcher_tracks_metrics_before_tail_and_cleans_logs(self):
        program = (
            "print('Epoch 1 val_acc=.99'); "
            "[print('heartbeat 42 port 8123') for _ in range(60)]; "
            "print('Epoch 8 val_acc=.8 token=synthetic-private')"
        )
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            result = watcher.run_command([sys.executable, "-c", program])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["best_metrics"], {"best_epoch": 1, "val_acc": .99})
        self.assertEqual(result["final_metrics"], {"epoch": 8, "val_acc": .8})
        self.assertNotIn("Epoch 1", result["tail_logs"])
        self.assertNotIn("synthetic-private", stdout.getvalue())

    def test_finish_success_card_once_after_commit_and_sanitizes_results(self):
        task = SimpleNamespace(id="task", user_id=1, agent_id="agent", status="running",
                               started_at=None, retry_count=0, args="", command="",
                               task_name="<module>", git_commit="abc123")
        user = SimpleNamespace(id=1, username="researcher", feishu_open_id="user")
        db = _FakeSession(task, user, SimpleNamespace(agent_name="node"), None)
        db.commit = Mock()
        send_order = Mock()
        send_order.attach_mock(db.commit, "commit")
        body = main.TaskFinishIn(exit_code=0, duration_sec=4.5, final_metrics={"val_acc": .91},
                                 best_metrics={"val_acc": .93, "unexpected": "synthetic-private"},
                                 hyperparameters={"model": "token=synthetic-private", "batch_size": 32})
        with patch.object(main, "send_success_card", side_effect=send_order.send) as send, \
             patch.object(main.redis_client, "reset_retry_count"), \
             patch.object(bitable_sync, "BITABLE_EXPERIMENT_COLUMNS", False):
            main.finish_task(task.id, body, user, db)
            main.finish_task(task.id, body, user, db)
        send.assert_called_once()
        experiment = send.call_args.args[-1]
        self.assertEqual(send_order.mock_calls, [call.commit(), call.send("user", task, 4.5, experiment)])
        self.assertNotIn("synthetic-private", str(experiment))
        self.assertEqual(experiment["best_metrics"], {"val_acc": .93})
        event = next(row for row in db.events if isinstance(row, TaskEvent))
        self.assertEqual(event.payload["final_metrics"], {"val_acc": .91})
        self.assertEqual(event.payload["hyperparameters"], experiment["hyperparameters"])
        archive = next(row for row in db.events if isinstance(row, BitableOutbox))
        self.assertEqual(len(archive.fields_json), 7)
        card = feishu_bot.build_success_card(task, 4.5, experiment)
        section = card["elements"][0]["text"]
        self.assertEqual(section["tag"], "plain_text")
        self.assertIn("<module>", section["content"])
        self.assertIn("val_acc=0.93", section["content"])
        self.assertNotIn("synthetic-private", section["content"])

    def test_success_without_metrics_and_opt_in_bitable_columns(self):
        task = SimpleNamespace(id="task", status="succeeded", user_id=1, agent_id="agent",
                               task_name="ordinary", git_commit="", args="", command="",
                               tail_logs="", summary="", exit_code=0)
        empty = main.clean_results({}, {}, {})
        self.assertEqual(empty, {})
        card = feishu_bot.build_success_card(task, None, empty)
        self.assertNotIn("val_acc", str(card))
        db = Mock()
        db.get.return_value = None
        experiment = {"final_metrics": {"val_acc": .88}, "best_metrics": {"best_epoch": 4},
                      "hyperparameters": {"batch_size": 32, "model": "resnet"}}
        with patch.object(bitable_sync, "BITABLE_EXPERIMENT_COLUMNS", True):
            bitable_sync.enqueue_task_archive(db, task, experiment=experiment)
        fields = db.add.call_args.args[0].fields_json
        self.assertEqual(fields["final_val_acc"], .88)
        self.assertEqual(fields["best_epoch"], 4)
        self.assertEqual(fields["batch_size"], 32)
        self.assertEqual(fields["model"], "resnet")
        client = Mock()
        create = client.bitable.v1.app_table_record.create
        create.return_value.success.return_value = True
        with patch.object(bitable_sync, "BITABLE_EXPERIMENT_COLUMNS", False), \
             patch.object(bitable_sync, "_build_client", return_value=client):
            self.assertTrue(bitable_sync.push_fields_to_bitable(fields, client_token="fixture")[0])
        self.assertEqual(len(create.call_args.args[0].request_body.fields), 7)

    def test_poll_discards_wrong_task_and_expired_commands(self):
        base = dict(action="ignore", command_id="test-id", task_id="current")
        responses = [
            {**base, "task_id": "another", "expires_at": time.time() + 60},
            {**base, "expires_at": time.time() - 60},
            {**base, "expires_at": time.time() + 60},
        ]
        http = Mock()
        http.get.side_effect = [httpx.Response(200, json={"command": item}) for item in responses]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = cli._wait_for_command(http, SimpleNamespace(api_token="fake", server_url="http://local"),
                                           "agent", "current")
        self.assertEqual(result, responses[-1])
        self.assertEqual(http.get.call_count, 3)
        self.assertEqual(output.getvalue().count("已丢弃"), 2)
        self.assertEqual(http.get.call_args.kwargs["params"], {"task_id": "current"})

    def test_callback_commits_archive_and_command_before_enqueue(self):
        task = SimpleNamespace(id="task", user_id=1, agent_id="agent", status="failed",
                               summary="", args="", retry_count=0, task_name="test",
                               command="", git_commit="", exit_code=1, tail_logs="")
        user = SimpleNamespace(id=1, is_active=True, feishu_open_id="user", username="researcher")
        db = _FakeSession(task, user, None, None)
        event = _make_card_event("event", "user", {"task_id": task.id, "action": "ignore"})
        db.commit = Mock(side_effect=RuntimeError("commit failed"))
        with patch.object(feishu_bot, "SessionLocal", return_value=db), \
             patch.object(feishu_bot.redis_client, "push_command") as enqueue:
            with self.assertRaises(RuntimeError):
                feishu_bot._handle_card_action(event)
            enqueue.assert_not_called()
            self.assertTrue(any(isinstance(row, BitableOutbox) for row in db.events))
            task.status = "failed"
            user.is_active = False
            db.commit.reset_mock()
            feishu_bot._handle_card_action(event)
            db.commit.assert_not_called()
            enqueue.assert_not_called()

            user.is_active = True
            order = Mock()
            db.commit = order.commit
            enqueue.side_effect = order.enqueue
            feishu_bot._handle_card_action(event)
            command = enqueue.call_args.args[1]
            self.assertEqual(order.mock_calls, [call.commit(), call.enqueue("agent", command)])
            self.assertEqual(uuid.UUID(command["command_id"]).version, 4)
            self.assertGreater(command["expires_at"], time.time())
            self.assertTrue(any(isinstance(row, TaskEvent) and row.payload.get("command") == command
                                for row in db.events))

    def test_finish_keeps_terminal_state_and_rejects_conflicting_root(self):
        task = SimpleNamespace(id="task", user_id=1, status="succeeded", retry_count=0)
        user = SimpleNamespace(id=1, feishu_open_id=None)
        db = Mock()
        db.get.return_value = task
        db.scalar.return_value = None
        with patch.object(main.redis_client, "reset_retry_count") as reset:
            response = main.finish_task(task.id, main.TaskFinishIn(exit_code=1), user, db)
            self.assertEqual(response["status"], "succeeded")
            with self.assertRaises(HTTPException) as conflict:
                main.finish_task(task.id, main.TaskFinishIn(exit_code=0, root_task_id="unrelated"), user, db)
            self.assertEqual(conflict.exception.status_code, 409)
        reset.assert_not_called()
        db.commit.assert_not_called()

    def test_foreign_root_is_not_reset(self):
        task = SimpleNamespace(id="task", user_id=1, agent_id="agent", status="running", retry_count=0)
        other = SimpleNamespace(id="foreign", user_id=2, agent_id="agent")
        db = Mock()
        db.get.side_effect = [task, other]
        db.scalar.return_value = SimpleNamespace(payload={"root_task_id": "foreign",
                                                         "parent_task_id": "foreign"})
        with patch.object(main.redis_client, "reset_retry_count") as reset:
            with self.assertRaises(HTTPException) as conflict:
                main.finish_task(task.id, main.TaskFinishIn(exit_code=0), SimpleNamespace(id=1), db)
            self.assertEqual(conflict.exception.status_code, 409)
            reset.assert_not_called()

    def test_action_result_is_idempotent_and_cannot_revive_completed_task(self):
        task = SimpleNamespace(id="task", user_id=1, status="circuit_broken")
        db = Mock()
        db.get.return_value = task
        user = SimpleNamespace(id=1)
        body = main.ActionResultIn(action="abort", status="circuit_broken", command_id="cmd")
        command = {"command_id": "cmd", "action": "abort", "requested_at": "test"}
        with patch.object(main, "task_command", return_value=command), \
             patch.object(main, "latest_payload", side_effect=[{}, body.model_dump(), {}]):
            main.report_action_result("task", body, user, db)
            main.report_action_result("task", body, user, db)
            task.status = "succeeded"
            with self.assertRaises(HTTPException):
                main.report_action_result("task", body, user, db)
        db.commit.assert_called_once()
        self.assertEqual(task.status, "succeeded")

    def test_redis_failure_recovers_only_the_owned_pending_command(self):
        task = SimpleNamespace(id="task", user_id=1, agent_id="agent")
        agent = SimpleNamespace(id="agent", user_id=1)
        user = SimpleNamespace(id=1)
        command = dict(task_id=task.id, command_id="cmd", action="ignore", expires_at=time.time() + 30)
        db = Mock()
        db.get.side_effect = lambda model, key, **kwargs: task if key == task.id else agent
        with patch.object(main, "task_command", return_value=command), \
             patch.object(main, "latest_payload", side_effect=[{}, {"command_id": "cmd"}]), \
             patch.object(main.redis_client, "pop_command", side_effect=RedisConnectionError) as pop:
            result = main.get_agent_commands("agent", task.id, user, db)
            self.assertEqual(result, {"command": command})
            self.assertEqual(main.get_agent_commands("agent", task.id, user, db), {"command": None})
            self.assertEqual(main.get_agent_commands("agent", None, user, db), {"command": None})
        pop.assert_called_once_with(agent.id, task.id)

    def test_finish_stages_archive_in_the_status_transaction(self):
        task = SimpleNamespace(id="task", user_id=1, agent_id="agent", status="running",
                               started_at=None, retry_count=0, args="", command="", task_name="demo",
                               git_commit="")
        current_user = SimpleNamespace(id=1, username="researcher", feishu_open_id=None)
        agent = SimpleNamespace(agent_name="agent")
        db = _FakeSession(task, current_user, agent, None)
        order = Mock()

        def commit():
            self.assertEqual(task.status, "succeeded")
            self.assertTrue(any(isinstance(row, BitableOutbox) and row.status == "pending"
                                for row in db.events))
            order.commit()

        db.commit = commit
        with patch.object(main.redis_client, "reset_retry_count", side_effect=order.reset):
            main.finish_task(task.id, main.TaskFinishIn(exit_code=0), current_user, db)
        self.assertEqual(order.mock_calls, [call.commit(), call.reset(task.id)])

    def test_bitable_request_passes_client_token_and_redacts_egress(self):
        client = Mock()
        create = client.bitable.v1.app_table_record.create
        response = create.return_value
        response.success.return_value = False
        response.msg = "token=synthetic-private"
        token = str(uuid.uuid4())
        with patch.object(bitable_sync, "_build_client", return_value=client):
            ok, error = bitable_sync.push_fields_to_bitable(
                {"text": "Authorization: Basic synthetic-private"}, client_token=token,
            )
        request = create.call_args.args[0]
        self.assertEqual(request.client_token, token)
        self.assertNotIn("synthetic-private", str(request.request_body.fields))
        self.assertFalse(ok)
        self.assertNotIn("synthetic-private", error)

    def test_outbox_claim_due_filter_and_stable_token(self):
        row = SimpleNamespace(id=1, task_id="task", status="pending", attempts=0,
                              fields_json={"title": "test", outbox_worker.RETRY_AT: 4})
        db = Mock()
        db.scalar.side_effect = [row, None]
        with patch.object(outbox_worker, "push_fields_to_bitable", return_value=(True, None)) as sender:
            stats = outbox_worker.process_outbox_batch(db, now=5)
        self.assertEqual(stats["sent"], 1)
        token = sender.call_args.kwargs["client_token"]
        self.assertEqual(uuid.UUID(token).version, 4)
        self.assertEqual(token, outbox_worker._client_token(row))
        self.assertEqual(sender.call_args.args[0], {"title": "test"})
        sql = str(db.scalar.call_args.args[0].compile(dialect=postgresql.dialect()))
        self.assertIn("FOR UPDATE SKIP LOCKED", sql)
        self.assertLess(sql.index("COALESCE".lower()), sql.index("LIMIT"))

    def test_argv_redacts_complete_value_on_both_sides(self):
        argv = ["--db-password", "private phrase with spaces", "--batch-size", "64"]
        expected = ["--db-password", "[REDACTED]", "--batch-size", "64"]
        self.assertEqual(cli.sanitize_args_with_count(argv)[0], expected)
        self.assertEqual(main.sanitize_argv(argv), expected)

    def test_llm_response_is_redacted_before_return(self):
        response = httpx.Response(200, json={"choices": [{"message": {"content":
            '{"error_type":"RUNTIME_ERROR","root_cause":"token=synthetic-value",'
            '"suggestion":"Authorization: Basic synthetic-value"}'
        }}]}, request=httpx.Request("POST", "http://local"))
        with patch.object(diagnoser.server_config, "LLM_API_KEY", "synthetic-key"), \
             patch.object(diagnoser.server_config, "LLM_BASE_URL", "http://local"), \
             patch.object(diagnoser.httpx, "post", return_value=response):
            result = diagnoser.diagnose_failure(tail_logs="failure", exit_code=1)
        self.assertEqual(result["source"], "llm")
        self.assertNotIn("synthetic-value", str(result))

    def test_posix_signals_reach_group_after_leader_exits(self):
        proc = Mock(pid=42)
        proc.poll.return_value = 0
        with patch.object(watcher.os, "name", "posix"), \
             patch.object(watcher.os, "killpg", create=True) as killpg, \
             patch.object(watcher.signal, "SIGKILL", 9, create=True), \
             patch.object(watcher.time, "monotonic", side_effect=[0, 1, 4]), \
             patch.object(watcher.time, "sleep"):
            watcher._kill_process_tree(proc)
        self.assertEqual(killpg.call_args_list, [call(42, signal.SIGTERM), call(42, 0), call(42, 9)])

    def test_dotenv_path_comes_from_working_directory(self):
        mocked_cwd = Path.cwd() / "project"
        with patch.object(config.Path, "cwd", return_value=mocked_cwd), \
             patch.object(config, "load_dotenv") as dotenv, \
             patch.dict("os.environ", {"DC_API_TOKEN": "synthetic-token"}):
            config.load_config()
        dotenv.assert_called_once_with(mocked_cwd / ".env")

    def test_http_body_limit_and_error_does_not_echo_input(self):
        async def send_requests():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as http:
                oversized = await http.post(
                    "/api/v1/tasks/start", content=b"x" * (main.MAX_REQUEST_BYTES + 1)
                )
                malformed = await http.post(
                    "/api/v1/tasks/start", content=b'{"synthetic-private":',
                    headers={"Content-Type": "application/json"},
                )
            return oversized, malformed

        oversized, response = asyncio.get_event_loop().run_until_complete(send_requests())
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("synthetic-private", response.text)
