"""Offline tests for Feishu end-to-end hardening and UX polish."""
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from server import bitable_sync, config as server_config, feishu_bot, main, outbox_worker, run_monitor
from server.auth import hash_api_token
from server.models import Agent, Task, User
from server.redis_client import redis_client


class _FakeFeishuDB:
    def __init__(self, users: list[User], tasks=None, agents=None):
        self.users = users
        self.tasks = tasks or []
        self.agents = agents or []
        self.committed = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def scalar(self, stmt):
        sql = str(stmt)
        params = list(stmt.compile().params.values())
        if "api_token_hash =" in sql:
            token_hash = params[0]
            return next((u for u in self.users if u.api_token_hash == token_hash and u.is_active), None)
        if "feishu_open_id =" in sql:
            open_id = params[0]
            if "users.id !=" in sql:
                exclude_id = params[1]
                return next((u for u in self.users if u.feishu_open_id == open_id and u.id != exclude_id), None)
            return next((u for u in self.users if u.feishu_open_id == open_id and u.is_active), None)
        return None

    def scalars(self, stmt):
        sql = str(stmt)
        if "FROM tasks" in sql:
            return list(self.tasks)
        if "FROM agents" in sql:
            return list(self.agents)
        return []

    def commit(self):
        self.committed += 1

    def rollback(self):
        return None


def _msg_event(event_id: str, open_id: str, text: str, *, chat_type: str = "p2p"):
    return SimpleNamespace(
        header=SimpleNamespace(event_id=event_id),
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=open_id)),
            message=SimpleNamespace(
                message_id=event_id,
                message_type="text",
                chat_type=chat_type,
                content=json.dumps({"text": text}, ensure_ascii=False),
            ),
        ),
    )


class FeishuPolishTests(unittest.TestCase):

    def setUp(self):
        redis_client.clear_user_mute(1)
        while redis_client.pop_feishu_retry() is not None:
            pass

    def test_bind_prevents_hijack_and_group_chat_blocks_bind_and_chatter(self):
        tok = "tok_owner_secret_123"
        user = User(id=1, username="alice", api_token_hash=hash_api_token(tok), feishu_open_id="ou_owner", is_active=True)
        db = _FakeFeishuDB([user])

        with patch.object(feishu_bot, "SessionLocal", return_value=db):
            # Attacker cannot silently overwrite existing binding
            msg = feishu_bot._bind_user("ou_intruder", tok)
            self.assertIn("已绑定其他飞书", msg)
            self.assertEqual(user.feishu_open_id, "ou_owner")

            # Owner can self-unbind, then re-bind cleanly
            unbind_msg = feishu_bot._unbind_user("ou_owner")
            self.assertIn("已解除", unbind_msg)
            self.assertIsNone(user.feishu_open_id)

            rebind_msg = feishu_bot._bind_user("ou_new_owner", tok)
            self.assertIn("绑定成功", rebind_msg)
            self.assertEqual(user.feishu_open_id, "ou_new_owner")

        # Group chat guard: bind warns and does not bind; normal chatter ignored
        with patch.object(feishu_bot, "send_text_message") as send_txt, \
             patch.object(feishu_bot, "_bind_user") as bind_fn:
            feishu_bot._handle_message_event(_msg_event("evt_grp_1", "ou_user", "bind leaked_tok", chat_type="group"))
            bind_fn.assert_not_called()
            send_txt.assert_called_once()
            self.assertIn("安全提示", send_txt.call_args.args[1])

            send_txt.reset_mock()
            feishu_bot._handle_message_event(_msg_event("evt_grp_2", "ou_user", "hello group", chat_type="group"))
            send_txt.assert_not_called()

    def test_bitable_client_cache_reuses_and_rebuilds_on_credential_change(self):
        built = []

        def fake_builder():
            b = MagicMock()
            for m in ("app_id", "app_secret", "timeout", "log_level"):
                getattr(b, m).return_value = b
            inst = object()
            b.build.side_effect = lambda: (built.append(inst) or inst)
            return b

        with patch.object(bitable_sync, "_CACHED_CLIENT", None), \
             patch.object(bitable_sync, "_CACHED_CLIENT_KEY", None), \
             patch.object(bitable_sync.lark.Client, "builder", side_effect=fake_builder), \
             patch.object(server_config, "BITABLE_APP_TOKEN", "app_tok"), \
             patch.object(server_config, "BITABLE_TABLE_ID", "tbl_id"):
            with patch.object(server_config, "FEISHU_APP_ID", "cli_a"), \
                 patch.object(server_config, "FEISHU_APP_SECRET", "sec_a"):
                c1 = bitable_sync._build_client()
                c2 = bitable_sync._build_client()
                self.assertIs(c1, c2)
                self.assertEqual(len(built), 1)
            with patch.object(server_config, "FEISHU_APP_ID", "cli_b"), \
                 patch.object(server_config, "FEISHU_APP_SECRET", "sec_a"):
                c3 = bitable_sync._build_client()
                self.assertIsNot(c3, c1)
                self.assertEqual(len(built), 2)

    def test_status_card_detects_stale_heartbeat_and_adds_dashboard_link(self):
        user = User(id=1, username="alice", api_token_hash="h", feishu_open_id="ou_alice", is_active=True)
        now = datetime.now(timezone.utc)
        active_task = SimpleNamespace(
            id="t-active", user_id=1, agent_id="ag-alive", task_name="train_live.py",
            status="running", summary="", started_at=now - timedelta(minutes=5),
            finished_at=None, exit_code=None, retry_count=0, git_commit="abc", args="", tail_logs="",
        )
        stale_task = SimpleNamespace(
            id="t-stale", user_id=1, agent_id="ag-dead", task_name="train_zombie.py",
            status="running", summary="", started_at=now - timedelta(hours=3),
            finished_at=None, exit_code=None, retry_count=0, git_commit="abc", args="", tail_logs="",
        )
        agents = [
            SimpleNamespace(id="ag-alive", agent_name="gpu-alive", hostname="n1"),
            SimpleNamespace(id="ag-dead", agent_name="gpu-dead", hostname="n2"),
        ]
        redis_client.touch_agent_heartbeat("ag-alive")
        redis_client.delete_heartbeat_key("ag-dead")

        db = _FakeFeishuDB([user], tasks=[active_task, stale_task], agents=agents)
        with patch.object(feishu_bot, "SessionLocal", return_value=db), \
             patch.object(server_config, "DC_PUBLIC_URL", "https://dc.example.org"):
            card = feishu_bot.build_status_card("ou_alice")
            text = feishu_bot._query_user_status_text("ou_alice")

        self.assertIsNotNone(card)
        card_str = json.dumps(card, ensure_ascii=False)
        self.assertTrue(card["config"]["wide_screen_mode"])
        self.assertIn("train_live.py", card_str)
        self.assertIn("疑似心跳失联", card_str)
        self.assertIn("train_zombie.py", card_str)
        self.assertIn("https://dc.example.org/tasks", card_str)
        self.assertIn("疑似心跳失联", text)

        # Also check /api/v1/tasks marks heartbeat_stale=True on stale task only
        agent_map = {a.id: a for a in agents}
        ser_active = main._serialize_task_item(active_task, agent_map, {})
        ser_stale = main._serialize_task_item(stale_task, agent_map, {})
        self.assertFalse(ser_active["heartbeat_stale"])
        self.assertTrue(ser_stale["heartbeat_stale"])

    def test_mute_unmute_and_critical_bypass_and_help(self):
        user = User(id=1, username="alice", api_token_hash="h", feishu_open_id="ou_alice", is_active=True)
        db = _FakeFeishuDB([user])
        task = SimpleNamespace(id="t-1", agent_id="ag-1", task_name="train.py")

        self.assertEqual(feishu_bot._parse_mute_duration("2h"), 7200)
        self.assertEqual(feishu_bot._parse_mute_duration("30m"), 1800)
        self.assertIsNone(feishu_bot._parse_mute_duration("99h"))

        with patch.object(feishu_bot, "SessionLocal", return_value=db):
            reply = feishu_bot._mute_user("ou_alice", "2h")
            self.assertIn("已开启免打扰", reply)
            self.assertTrue(redis_client.is_user_muted(1))

            # Routine monitor card is muted; fast_crash bypasses mute
            with patch.object(run_monitor, "send_monitor_card", return_value=True) as send_mon:
                self.assertEqual(run_monitor.notify(user, task, "suspected"), "muted")
                send_mon.assert_not_called()
                self.assertEqual(run_monitor.notify(user, task, "fast_crash"), "sent")
                send_mon.assert_called_once()

            unmute_reply = feishu_bot._unmute_user("ou_alice")
            self.assertIn("已关闭免打扰", unmute_reply)
            self.assertFalse(redis_client.is_user_muted(1))

        # Help command works in p2p
        with patch.object(feishu_bot, "send_text_message") as send_txt:
            feishu_bot._handle_message_event(_msg_event("evt_help_1", "ou_alice", "help"))
            send_txt.assert_called_once()
            self.assertIn("mute", send_txt.call_args.args[1])
            self.assertIn("unbind", send_txt.call_args.args[1])

    def test_feishu_retry_queue_and_patch_receipt_and_wide_screen(self):
        # 1) Retry queue backoff + delivery + max attempts drop
        now = 1000.0
        redis_client.enqueue_feishu_retry({
            "open_id": "ou_alice",
            "card": {"header": {"title": {"content": "retry-ok"}}},
            "attempts": 0,
            "next_retry_at": now - 1,
        })
        redis_client.enqueue_feishu_retry({
            "open_id": "ou_alice",
            "card": {"header": {"title": {"content": "future"}}},
            "attempts": 0,
            "next_retry_at": now + 60,
        })
        sent_cards = []
        stats = outbox_worker.drain_feishu_retry_queue(
            sender=lambda oid, card: (sent_cards.append((oid, card)) or True),
            now=now,
        )
        self.assertEqual(stats["sent"], 1)
        self.assertEqual(stats["requeued"], 1)
        self.assertEqual(len(sent_cards), 1)
        # Future item stays queued
        self.assertIsNotNone(redis_client.pop_feishu_retry())

        # 2) Patch failure card receipt calls patch_interactive_card
        task = SimpleNamespace(
            id="t-patch", agent_id="ag-1", task_name="train.py", exit_code=1, summary="",
            args="--batch-size 64", tail_logs="CUDA out of memory", retry_count=1, status="action_received",
        )
        user = SimpleNamespace(username="alice")
        agent = SimpleNamespace(agent_name="gpu-01", hostname="h1")
        with patch.object(feishu_bot, "patch_interactive_card", return_value=True) as patch_fn:
            ok = feishu_bot.patch_failure_card_receipt(
                "om_msg_123", task, user, agent, None,
                action="restart_lower_bs", status="action_received", detail="batch-size 64 -> 32",
            )
        self.assertTrue(ok)
        patch_fn.assert_called_once()
        patched_card = patch_fn.call_args.args[1]
        self.assertEqual(patched_card["header"]["title"]["content"], "客户端已确认重启")
        self.assertIn("64 -> 32", json.dumps(patched_card, ensure_ascii=False))

        # 3) Data card has wide_screen_mode
        data_card = feishu_bot.build_data_card(
            task,
            {"task_type": "download", "title": "数据就绪", "reason": "ready", "actions": [], "summary": {}},
        )
        self.assertTrue(data_card["config"]["wide_screen_mode"])


if __name__ == "__main__":
    unittest.main()
