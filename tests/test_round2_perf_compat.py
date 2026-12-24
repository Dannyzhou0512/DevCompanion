"""Offline tests for Windows ctypes/macOS sampling, OOM batch-size flags, and Feishu retry/reuse."""
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from client import activity, cli
from server import config as server_config, diagnoser, feishu_bot


class Round2PerfCompatTests(unittest.TestCase):

    def test_windows_ctypes_sampling_returns_current_pid_fast(self):
        if os.name != "nt":
            self.skipTest("Windows-only live ctypes check")
        start = time.perf_counter()
        rows = activity._windows_processes()
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        pid = os.getpid()
        self.assertIn(pid, rows)
        ppid, group, creation_id, cpu_sec = rows[pid]
        self.assertIsInstance(ppid, int)
        self.assertIsNone(group)
        self.assertTrue(creation_id.isdigit() and int(creation_id) > 0)
        self.assertGreaterEqual(cpu_sec, 0.0)
        self.assertLess(elapsed_ms, 1500.0)

    def test_windows_sampling_falls_back_to_cim_only_on_ctypes_error(self):
        fake_rows = {123: (1, None, "2026", 0.5)}
        with patch.object(activity, "_windows_processes_ctypes", side_effect=OSError("boom")), \
             patch.object(activity, "_windows_processes_cim", return_value=fake_rows) as cim:
            self.assertEqual(activity._windows_processes(), fake_rows)
        cim.assert_called_once()

    def test_darwin_ps_parsing_and_dispatch(self):
        self.assertAlmostEqual(activity._parse_ps_time("01:23.45"), 83.45)
        self.assertAlmostEqual(activity._parse_ps_time("02:01:05"), 7265.0)
        self.assertAlmostEqual(activity._parse_ps_time("1-00:00:10.50"), 86410.5)

        sample = (
            "  100     1   100   00:12.50 Mon Dec 21 13:30:00 2026\n"
            "  101   100   100 1-00:00:05.00 Mon Dec 21 13:30:01 2026\n"
            "bad line\n"
        )
        rows = activity._parse_darwin_ps(sample)
        self.assertEqual(set(rows), {100, 101})
        self.assertEqual(rows[100], (1, 100, "Mon Dec 21 13:30:00 2026", 12.5))
        self.assertEqual(rows[101], (100, 100, "Mon Dec 21 13:30:01 2026", 86405.0))

        sampler = activity.ProcessActivity(100)
        with patch.object(activity.sys, "platform", "darwin"), \
             patch.object(activity, "_darwin_processes", side_effect=[
                 {100: (1, 100, "Mon Dec 21 13:30:00 2026", 10.0)},
                 {100: (1, 100, "Mon Dec 21 13:30:00 2026", 10.5)},
             ]), \
             patch.object(activity, "_gpu_activity", return_value=(None, "sampling_unavailable")), \
             patch.object(activity.time, "monotonic", side_effect=[100.0, 101.0]):
            first = sampler()
            second = sampler()
        self.assertIsNone(first.cpu)
        self.assertAlmostEqual(second.cpu, 50.0)

    def test_all_six_batch_size_flags_across_client_diagnoser_and_feishu(self):
        expected_flags = (
            "--batch-size",
            "--batch_size",
            "--per-device-train-batch-size",
            "--per_device_train_batch_size",
            "--micro-batch-size",
            "--micro_batch_size",
        )
        self.assertEqual(cli.BATCH_SIZE_FLAGS, expected_flags)
        self.assertEqual(diagnoser.BATCH_SIZE_FLAGS, expected_flags)

        for flag in expected_flags:
            with self.subTest(flag=flag, style="space"):
                cmd = ["python", "train.py", flag, "64", "--lr", "1e-4"]
                new_cmd, old_bs, new_bs = cli.rewrite_batch_size(cmd)
                self.assertEqual((old_bs, new_bs), (64, 32))
                self.assertEqual(new_cmd, ["python", "train.py", flag, "32", "--lr", "1e-4"])

                args_text = f"train.py {flag} 64 --lr 1e-4"
                self.assertEqual(diagnoser.extract_batch_size(args_text), 64)
                self.assertEqual(feishu_bot._parse_batch_size(args_text), 64)
                diag = diagnoser.rule_based_diagnosis(
                    tail_logs="RuntimeError: CUDA out of memory.",
                    exit_code=1,
                    failure_type=None,
                    args=args_text,
                )
                self.assertEqual(diag["recommended_action"], "restart_lower_bs")
                self.assertEqual(diag["recommended_batch_size"], 32)
                self.assertIn(flag, diag["suggestion"])

            with self.subTest(flag=flag, style="eq"):
                cmd = ["python", "train.py", f"{flag}=16", "--epochs=5"]
                new_cmd, old_bs, new_bs = cli.rewrite_batch_size(cmd)
                self.assertEqual((old_bs, new_bs), (16, 8))
                self.assertEqual(new_cmd, ["python", "train.py", f"{flag}=8", "--epochs=5"])

                args_text = f"train.py {flag}=16 --epochs=5"
                self.assertEqual(diagnoser.extract_batch_size(args_text), 16)
                self.assertEqual(feishu_bot._parse_batch_size(args_text), 16)

        # Non-whitelisted flags must never be matched or rewritten
        for other in ("--eval-batch-size", "--my-batch-size", "--per-device_train-batch-size"):
            cmd = ["python", "train.py", other, "64"]
            self.assertEqual(cli.rewrite_batch_size(cmd), (cmd, None, None))
            self.assertIsNone(diagnoser.extract_batch_size(f"train.py {other} 64"))
            self.assertIsNone(feishu_bot._parse_batch_size(f"train.py {other}=64"))

    def test_feishu_client_cache_reuses_and_rebuilds_on_credential_change(self):
        built = []

        def fake_builder():
            b = MagicMock()
            b.app_id.return_value = b
            b.app_secret.return_value = b
            b.log_level.return_value = b
            instance = object()
            b.build.side_effect = lambda: (built.append(instance) or instance)
            return b

        with patch.object(feishu_bot, "_CACHED_CLIENT", None), \
             patch.object(feishu_bot, "_CACHED_CLIENT_KEY", None), \
             patch.object(feishu_bot.lark.Client, "builder", side_effect=fake_builder):
            with patch.object(server_config, "FEISHU_APP_ID", "cli_app_1"), \
                 patch.object(server_config, "FEISHU_APP_SECRET", "sec_1"):
                c1 = feishu_bot._build_client()
                c2 = feishu_bot._build_client()
                self.assertIs(c1, c2)
                self.assertEqual(len(built), 1)

            with patch.object(server_config, "FEISHU_APP_ID", "cli_app_2"), \
                 patch.object(server_config, "FEISHU_APP_SECRET", "sec_1"):
                c3 = feishu_bot._build_client()
                self.assertIsNot(c3, c1)
                self.assertEqual(len(built), 2)

    def test_feishu_send_retry_handles_transient_errors_and_non_retryable_codes(self):
        ok_resp = SimpleNamespace(success=lambda: True, code=0, msg="ok", get_log_id=lambda: "l0")
        rate_resp = SimpleNamespace(success=lambda: False, code=99991429, msg="rate", get_log_id=lambda: "l1")
        bad_resp = SimpleNamespace(success=lambda: False, code=230001, msg="bad_req", get_log_id=lambda: "l2")

        # 1) Transient exception -> retryable code -> success
        client_ok = MagicMock()
        client_ok.im.v1.message.create.side_effect = [TimeoutError("t1"), rate_resp, ok_resp]
        with patch.object(feishu_bot, "_build_client", return_value=client_ok), \
             patch.object(feishu_bot.time, "sleep") as sleep_mock:
            self.assertTrue(feishu_bot._send_message_with_retry(MagicMock(), label="test"))
        self.assertEqual(client_ok.im.v1.message.create.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)

        # 2) Non-retryable API error fails immediately without sleeping
        client_bad = MagicMock()
        client_bad.im.v1.message.create.return_value = bad_resp
        with patch.object(feishu_bot, "_build_client", return_value=client_bad), \
             patch.object(feishu_bot.time, "sleep") as sleep_mock:
            self.assertFalse(feishu_bot._send_message_with_retry(MagicMock(), label="test"))
        self.assertEqual(client_bad.im.v1.message.create.call_count, 1)
        sleep_mock.assert_not_called()

        # 3) Persistent transient exception degrades cleanly after bounded retries
        client_fail = MagicMock()
        client_fail.im.v1.message.create.side_effect = ConnectionError("down")
        with patch.object(feishu_bot, "_build_client", return_value=client_fail), \
             patch.object(feishu_bot.time, "sleep") as sleep_mock:
            self.assertFalse(feishu_bot._send_message_with_retry(MagicMock(), label="test"))
        self.assertEqual(client_fail.im.v1.message.create.call_count, feishu_bot.SEND_MAX_RETRIES + 1)
        self.assertEqual(sleep_mock.call_count, feishu_bot.SEND_MAX_RETRIES)


if __name__ == "__main__":
    unittest.main()
