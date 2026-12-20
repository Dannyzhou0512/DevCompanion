"""Offline data outcomes, guarded replay, and task-scoped card actions."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx

from client import cli, data_sentinel as sentinel
from server import feishu_bot, main, run_monitor, task_state
from tests.test_run_monitor import EventDB


class LocalDataTests(unittest.TestCase):
    def test_transfer_and_cleanup_error_classes(self):
        for sample in ("Operation timed out", "Connection reset by peer", "HTTP/1.1 503",
                       "unexpected EOF", "temporary failure in name resolution", "ERROR 429"):
            with self.subTest(sample=sample):
                self.assertEqual(sentinel.classify("download", "custom", 1, sample), "transfer_interrupted")
        self.assertEqual(sentinel.classify("download", "curl", 28, ""), "transfer_interrupted")
        self.assertEqual(sentinel.classify("download", "curl", 22, "URL returned error: 416"), "source_changed")
        for sample, expected in (("FileNotFoundError", "missing_file"), ("No space left on device", "disk_full"),
                                 ("UnicodeDecodeError", "parse_error"), ("PermissionError", "permission")):
            self.assertEqual(sentinel.classify("preprocess", "", 1, sample), expected)

    def test_summary_only_reads_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            (target / "private-name").write_bytes(b"hidden")
            (target / "subdir").mkdir()
            (target / "subdir" / "second").write_bytes(b"123")
            with patch("pathlib.Path.open", side_effect=AssertionError("file content accessed")):
                summary = sentinel.summarize(target)
            self.assertEqual((summary["file_count"], summary["total_bytes"]), (2, 9))
            self.assertGreater(summary["latest_mtime"], 0)
            self.assertNotIn("private-name", json.dumps(summary))

    def test_source_probe_redacts_headers_and_rejects_bad_range(self):
        response = httpx.Response(200, headers={"Content-Length": "12", "ETag": '"private-validator"'})
        with patch.object(sentinel.httpx, "head", return_value=response):
            identity = sentinel.source_identity("https://example.invalid/file")
        self.assertEqual(identity["length"], 12)
        self.assertNotIn("private-validator", json.dumps(identity))
        for status, content_range, expected in ((416, "bytes */12", False),
                                                (200, "", False), (206, "bytes 3-3/12", True)):
            response = httpx.Response(status, headers={"Content-Range": content_range})
            with patch.object(sentinel.httpx, "stream", return_value=contextlib.nullcontext(response)):
                self.assertEqual(sentinel.range_ok("https://example.invalid/file", 3, 12), expected)

    def test_stage_refuses_changed_source_or_range_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "file"
            target.write_bytes(b"123")
            url = "https://example.invalid/file"
            command = ["curl", "-C", "-", "-o", str(target), url]
            download = sentinel.Download.prepare(command, target)
            identity = {"etag_sha256": "a" * 64, "length": 6}
            download.source = identity
            self.assertTrue(download.assess(target, "transfer_interrupted"))
            for modified in ({**identity, "etag_sha256": "b" * 64}, {**identity, "length": 2}):
                with patch.object(sentinel, "source_identity", return_value=modified):
                    self.assertIsNone(download.stage(command))
                self.assertEqual(target.read_bytes(), b"123")
            with patch.object(sentinel, "source_identity", return_value=identity), \
                 patch.object(sentinel, "range_ok", return_value=False):
                self.assertIsNone(download.stage(command))
            with patch.object(sentinel, "source_identity", return_value=identity), \
                 patch.object(sentinel, "range_ok", return_value=True):
                args = download.stage(command)
                self.assertIn(url, args)
                self.assertNotIn(str(target), args)
                download.staged.write_bytes(b"123456")
                self.assertEqual(target.read_bytes(), b"123")
                self.assertTrue(download.publish())
            download.close()
            self.assertEqual(target.read_bytes(), b"123456")

    def test_aria2_control_file_blocks_replay_without_reading_it(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "file"
            target.write_bytes(b"partial")
            command = ["aria2c", "-c", "--no-conf=true", "--file-allocation=none", "--split=1",
                       "--max-connection-per-server=1", "-o", str(target), "https://example.invalid/file"]
            download = sentinel.Download.prepare(command, target)
            download.source = {"length": 100, "etag_sha256": "a" * 64}
            self.assertTrue(download.assess(target, "transfer_interrupted"))
            control = target.with_suffix(".aria2")
            control.write_bytes(b"untrusted piece map")
            with patch("pathlib.Path.open", side_effect=AssertionError("control file opened")):
                self.assertTrue(sentinel.has_aria2_control("aria2c", target))
                self.assertFalse(download.assess(target, "transfer_interrupted"))
                self.assertIsNone(download.stage(command))

    def test_data_status_help_skips_token_and_local_state(self):
        output = io.StringIO()
        with patch.object(cli, "load_config", side_effect=AssertionError("config accessed")), \
             patch.object(sentinel, "show_state", side_effect=AssertionError("state accessed")), \
             contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["data-status", "--help"]), 0)
        self.assertIn("dc data-status", output.getvalue())

    def test_recognized_modes_and_unproved_modes(self):
        target = Path("result")
        url = "https://example.invalid/file"
        for argv, expected in (
            (["curl", "-C", "-", "-o", "result", url], True),
            (["wget", "--continue", "-O", "result", url], True),
            (["aria2c", "--continue=true", "-o", "result", url], False),
            (["aria2c", "-c", "--no-conf=true", "--file-allocation=none", "--split=1",
              "--max-connection-per-server=1", "-o", "result", url], True),
            (["rsync", "--append-verify", "host:file", "result"], False),
            (["curl", "-C", "-", "-H", "Authorization: Bearer example", "-o", "result", url], False),
        ):
            with self.subTest(tool=argv[0]):
                tool, explicit, plan = sentinel.download_mode(argv, target)
                self.assertEqual(tool, argv[0])
                self.assertTrue(explicit)
                self.assertEqual(bool(plan), expected)
        self.assertEqual(sentinel.download_mode(["wget", url], target), ("wget", False, None))

    def test_cli_keeps_data_credentials_out_of_payload_and_reopened_state(self):
        task_id = str(uuid4())
        requests = {}
        captured = io.StringIO()
        secrets = ("fake-header-marker", "fake-token-marker", "fake-signature-marker")
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"DC_DATA_STATE_DIR": directory}):
            target = Path(directory) / "private-output-filename"
            target.write_bytes(b"partial")
            original = ["curl", "-C", "-", "-H", "Authorization: Bearer " + secrets[0],
                        "--token", secrets[1], "-o", str(target),
                        "https://example.invalid/file?X-Amz-Signature=" + secrets[2]]

            def post(url, headers, json):
                requests[url.rsplit("/", 1)[-1]] = json
                body = {"agent_id": "agent"} if url.endswith("register") else (
                    {"task_id": task_id, "task_type": "download"} if url.endswith("start")
                    else {"status": "failed", "awaiting_command": False})
                return httpx.Response(200, json=body)

            def run(command, *, hang_timeout, monitor, log_observer):
                self.assertEqual(command, original)
                self.assertTrue(monitor.settings.cpu_only)
                self.assertFalse(monitor.settings.auto_terminate)
                log_observer("connection reset, " + " ".join(secrets))
                return {"exit_code": 1, "duration_sec": 1, "tail_logs": " ".join(secrets)}

            fake_http = SimpleNamespace(post=post)
            cfg = SimpleNamespace(server_url="https://example.invalid", agent_name="offline",
                                  hostname="offline", api_token="offline-synthetic")
            with patch.object(cli.httpx, "Client", return_value=contextlib.nullcontext(fake_http)), \
                 patch.object(cli, "load_config", return_value=cfg), \
                 patch.object(cli, "_start_heartbeat"), patch.object(cli, "_get_git_commit", return_value="unknown"), \
                 patch.object(cli.watcher, "run_command", side_effect=run), contextlib.redirect_stdout(captured):
                self.assertEqual(cli.main(["run", "--task-type", "download", "--data-path",
                                           str(target), "--", *original]), 1)
            path = Path(directory) / f"{task_id}.json"
            raw_state = path.read_text(encoding="utf-8")
            with patch.object(cli, "load_config", side_effect=AssertionError("config accessed")), \
                 contextlib.redirect_stdout(captured):
                self.assertEqual(cli.main(["data-status", task_id]), 0)
            self.assertEqual(raw_state, path.read_text(encoding="utf-8"))
            combined = raw_state + json.dumps(requests) + captured.getvalue()
            for value in (*secrets, "private-output-filename", "Authorization", "X-Amz-Signature"):
                self.assertNotIn(value, combined)
            self.assertEqual(requests["finish"]["tail_logs"], "")
            self.assertEqual(requests["finish"]["data_result"]["reason"], "transfer_interrupted")
            self.assertFalse(requests["finish"]["data_result"]["can_resume"])
            self.assertIn(task_id, captured.getvalue())


class ServerDataTests(unittest.TestCase):
    def setUp(self):
        self.task = SimpleNamespace(id="task", user_id=1, agent_id="agent", task_name="download",
                                    status="running", retry_count=0, started_at=None)
        self.user = SimpleNamespace(id=1, feishu_open_id="offline-owner", is_active=True)
        self.db = EventDB(self.task, self.user)
        for module in (main, feishu_bot, run_monitor, task_state):
            patcher = patch.object(module, "latest_payload", self.db.latest)
            patcher.start()
            self.addCleanup(patcher.stop)
        for module, name, result in ((main, "_validated_root", "task"),
                                     (feishu_bot, "SessionLocal", self.db),
                                     (main, "send_data_card", True),
                                     (main, "enqueue_task_archive", None)):
            patcher = patch.object(module, name, return_value=result)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def started(self, kind):
        self.task.status = "running"
        run_monitor.add_event(self.db, self.task, "task_started", {"task_type": kind, "monitor_protocol": 1})

    def finish(self, exit_code, reason, **detail):
        body = main.TaskFinishIn(exit_code=exit_code, tail_logs="local-only-marker",
                                 data_result={"reason": reason, **detail})
        return main.finish_task(self.task.id, body, self.user, self.db)

    def card(self):
        card = feishu_bot.build_data_card(self.task, self.send_data_card.call_args.args[2])
        return card["header"]["title"]["content"], card["elements"]

    def click(self, action):
        payload = {"task_id": self.task.id, "agent_id": self.task.agent_id, "action": action,
                   "argv": ["this must never be copied"]}
        return feishu_bot._handle_card_action(SimpleNamespace(event=SimpleNamespace(
            operator=SimpleNamespace(open_id=self.user.feishu_open_id), action=SimpleNamespace(value=payload))))

    def test_ready_and_clean_cards_are_idempotent_and_archive_existing_fields(self):
        for kind, expected in (("download", "数据就绪"), ("preprocess", "清洗完成")):
            with self.subTest(kind=kind):
                self.send_data_card.reset_mock()
                self.enqueue_task_archive.reset_mock()
                self.started(kind)
                summary = {"file_count": 2, "total_bytes": 19, "latest_mtime": 10}
                self.assertEqual(self.finish(0, "ready", summary=summary)["status"], "succeeded")
                self.finish(0, "ready", summary=summary)
                self.send_data_card.assert_called_once()
                self.enqueue_task_archive.assert_called_once()
                title, elements = self.card()
                self.assertEqual(title, expected)
                self.assertEqual(elements[0]["text"]["tag"], "plain_text")
                self.assertIn("文件数 2，总字节数 19", elements[0]["text"]["content"])
                self.assertNotIn("local-only-marker", str(elements))
                self.assertEqual(self.task.tail_logs, "")

    def test_interrupted_resume_callback_is_enum_only_commits_first_and_is_idempotent(self):
        self.started("download")
        self.assertTrue(self.finish(1, "transfer_interrupted", can_resume=True)["awaiting_command"])
        title, elements = self.card()
        self.assertEqual(title, "下载中断")
        self.assertEqual([button["value"]["action"] for button in elements[1]["actions"]],
                         ["resume_download", "rerun_task", "ignore"])
        before = self.db.commits
        with patch.object(feishu_bot.redis_client, "push_command") as push, \
             patch.object(feishu_bot.redis_client, "set_retry_count"):
            push.side_effect = lambda *_: self.assertEqual(self.db.commits, before + 1)
            self.click("resume_download")
            self.click("resume_download")
            push.assert_called_once()
            command = push.call_args.args[1]
        self.assertEqual(command["task_id"], self.task.id)
        self.assertNotIn("argv", command)
        receipt = main.ActionResultIn(action="resume_download", status="resume_blocked",
                                      command_id=command["command_id"])
        main.report_action_result(self.task.id, receipt, self.user, self.db)
        main.report_action_result(self.task.id, receipt, self.user, self.db)
        title, elements = self.card()
        self.assertEqual(title, "下载中断")
        self.assertEqual(len(elements), 1)
        self.assertIn("保留原文件", elements[0]["text"]["content"])
        self.assertEqual(self.send_data_card.call_count, 2)

    def test_no_resume_button_for_unsupported_download_and_preprocess(self):
        for kind, reason in (("download", "transfer_interrupted"), ("preprocess", "missing_file"),
                             ("preprocess", "disk_full"), ("preprocess", "parse_error")):
            with self.subTest(kind=kind, reason=reason):
                self.started(kind)
                self.finish(1, reason, can_resume=kind == "preprocess")
                title, elements = self.card()
                self.assertEqual(title, "清洗失败" if kind == "preprocess" else "下载中断")
                self.assertEqual([button["value"]["action"] for button in elements[1]["actions"]],
                                 ["rerun_task", "ignore"])

    def test_aria2_control_file_card_explains_manual_recovery(self):
        self.started("download")
        self.finish(1, "transfer_interrupted", can_resume=True, resume_unavailable="aria2_control_file")
        title, elements = self.card()
        self.assertEqual(title, "下载中断")
        self.assertIn(".aria2", elements[0]["text"]["content"])
        self.assertIn("本机", elements[0]["text"]["content"])
        self.assertEqual([button["value"]["action"] for button in elements[1]["actions"]], ["ignore"])

    def test_legacy_task_cannot_receive_data_command(self):
        self.task.status = "failed"
        with patch.object(feishu_bot.redis_client, "push_command") as push:
            self.click("resume_download")
            push.assert_not_called()
        self.assertEqual(self.task.status, "failed")
