"""Tests for zero-build web onboarding/admin pages and /api/v1/admin/* security & lifecycle."""
import asyncio
import json
import unittest
from unittest.mock import patch

import httpx

from server import config as server_config, main as server_main
from server.auth import hash_api_token
from server.db import get_db
from server.models import User


class _FakeAdminDB:
    def __init__(self, store: dict[str, User]):
        self.store = store

    def scalar(self, stmt):
        params = stmt.compile().params
        username = next(iter(params.values()), None)
        return self.store.get(username)

    def scalars(self, _stmt):
        return [self.store[name] for name in sorted(self.store)]

    def add(self, user: User):
        self.store[user.username] = user

    def commit(self):
        return None


class _ASGISyncClient:
    """In-process ASGI test client with zero sockets or background threads."""

    def __init__(self, app, base_url: str = "http://127.0.0.1:8000"):
        self.app = app
        self.base_url = base_url

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def _send():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=self.base_url) as client:
                return await client.request(method, path, **kwargs)

        try:
            loop = asyncio.get_event_loop()
            if loop.is_closed():
                raise RuntimeError("closed")
        except RuntimeError:
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(_send())
            finally:
                loop.close()
        return loop.run_until_complete(_send())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)


class WebAdminTests(unittest.TestCase):

    def setUp(self):
        self.store: dict[str, User] = {}

        def _override_db():
            yield _FakeAdminDB(self.store)

        self.prev_override = server_main.app.dependency_overrides.get(get_db)
        server_main.app.dependency_overrides[get_db] = _override_db
        server_main._ADMIN_FAILURES.clear()
        self.client = _ASGISyncClient(server_main.app, base_url="http://127.0.0.1:8000")

    def tearDown(self):
        if self.prev_override is None:
            server_main.app.dependency_overrides.pop(get_db, None)
        else:
            server_main.app.dependency_overrides[get_db] = self.prev_override

    def test_web_pages_and_static_assets_serve_html_and_js(self):
        import client as client_pkg
        import server as server_pkg

        self.assertEqual(client_pkg.__version__, server_pkg.__version__)
        self.assertEqual(server_main.app.version, server_pkg.__version__)
        with patch.object(server_config, "DC_ADMIN_LOCAL_HOST_ONLY", True):
            pages = []
            for path in ("/", "/setup"):
                resp = self.client.get(path, headers={"Host": "demo.cpolar.top"})
                self.assertEqual(resp.status_code, 200)
                self.assertIn("text/html", resp.headers.get("content-type", ""))
                self.assertIn("成员接入向导", resp.text)
                self.assertIn('href="/setup" aria-current="page"', resp.text)
                pages.append(resp)

            admin_local = self.client.get("/admin", headers={"Host": "localhost:8000"})
            self.assertEqual(admin_local.status_code, 200)
            self.assertIn("text/html", admin_local.headers.get("content-type", ""))
            self.assertIn("管理员控制台", admin_local.text)

            tasks_page = self.client.get("/tasks", headers={"Host": "demo.cpolar.top"})
            self.assertEqual(tasks_page.status_code, 200)
            self.assertIn("text/html", tasks_page.headers.get("content-type", ""))
            self.assertIn("我的任务看板", tasks_page.text)
            self.assertIn('href="/tasks" aria-current="page"', tasks_page.text)

            self.assertIn('/static/admin.css', admin_local.text)
            self.assertIn('href="/admin" aria-current="page"', admin_local.text)
            revision = server_main.sha256()
            for filename in server_main.WEB_ASSETS:
                revision.update((server_main.WEB_DIR / filename).read_bytes())
            expected_revision = revision.hexdigest()[:16]
            for page, entry_assets in (
                (pages[0], ("setup.js",)),
                (pages[1], ("setup.js",)),
                (tasks_page, ("tasks.css", "tasks.js")),
                (admin_local, ("admin.css", "admin.js")),
            ):
                self.assertIn('id="particle-background" aria-hidden="true" hidden', page.text)
                self.assertIn('/static/particle-background.js', page.text)
                self.assertIn(f"v{server_main.app.version}", page.text)
                self.assertIn("https://github.com/Dannyzhou0512/DevCompanion", page.text)
                self.assertNotIn("{{site_footer}}", page.text)
                self.assertNotIn("{{asset_revision}}", page.text)
                for asset in ("styles.css", "particle-background.js", *entry_assets):
                    static_path = f"/static/{asset}?v={expected_revision}"
                    self.assertIn(f'"{static_path}"', page.text)
                    self.assertEqual(self.client.get(static_path).status_code, 200)

    def test_admin_endpoints_fail_closed_503_when_token_unconfigured(self):
        with patch.object(server_config, "DC_ADMIN_TOKEN", ""), \
             patch.object(server_config, "DC_ADMIN_LOCAL_HOST_ONLY", True):
            resp = self.client.get("/api/v1/admin/users", headers={"Host": "127.0.0.1:8000"})
            self.assertEqual(resp.status_code, 503)
            self.assertIn("DC_ADMIN_TOKEN", resp.json()["detail"])

    def test_admin_endpoints_reject_missing_or_wrong_token_with_401(self):
        with patch.object(server_config, "DC_ADMIN_TOKEN", "adm_secret_token_123"), \
             patch.object(server_config, "DC_ADMIN_LOCAL_HOST_ONLY", True):
            no_auth = self.client.get("/api/v1/admin/users", headers={"Host": "127.0.0.1:8000"})
            self.assertEqual(no_auth.status_code, 401)

            wrong_bearer = self.client.get(
                "/api/v1/admin/users",
                headers={"Host": "127.0.0.1:8000", "Authorization": "Bearer wrong_token"},
            )
            self.assertEqual(wrong_bearer.status_code, 401)

            wrong_x = self.client.get(
                "/api/v1/admin/users",
                headers={"Host": "127.0.0.1:8000", "X-Admin-Token": "wrong_token"},
            )
            self.assertEqual(wrong_x.status_code, 401)

    def test_local_host_only_blocks_public_tunnel_host_on_admin_page_and_api(self):
        with patch.object(server_config, "DC_ADMIN_TOKEN", "adm_secret_token_123"), \
             patch.object(server_config, "DC_ADMIN_LOCAL_HOST_ONLY", True):
            page_blocked = self.client.get("/admin", headers={"Host": "abc123.cpolar.top"})
            self.assertEqual(page_blocked.status_code, 403)
            self.assertIn("text/html", page_blocked.headers.get("content-type", ""))
            self.assertIn("成员接入向导", page_blocked.text)

            api_blocked = self.client.get(
                "/api/v1/admin/users",
                headers={"Host": "abc123.cpolar.top", "X-Admin-Token": "adm_secret_token_123"},
            )
            self.assertEqual(api_blocked.status_code, 403)

            fwd_blocked = self.client.get(
                "/api/v1/admin/users",
                headers={
                    "Host": "127.0.0.1:8000",
                    "X-Forwarded-Host": "abc123.cpolar.top",
                    "X-Admin-Token": "adm_secret_token_123",
                },
            )
            self.assertEqual(fwd_blocked.status_code, 403)

            ipv6_ok = self.client.get(
                "/api/v1/admin/users",
                headers={"Host": "[::1]:8000", "X-Admin-Token": "adm_secret_token_123"},
            )
            self.assertEqual(ipv6_ok.status_code, 200)

        with patch.object(server_config, "DC_ADMIN_TOKEN", "adm_secret_token_123"), \
             patch.object(server_config, "DC_ADMIN_LOCAL_HOST_ONLY", False):
            public_allowed = self.client.get(
                "/api/v1/admin/users",
                headers={"Host": "abc123.cpolar.top", "Authorization": "Bearer adm_secret_token_123"},
            )
            self.assertEqual(public_allowed.status_code, 200)

    def test_admin_user_crud_lifecycle_and_secret_redaction(self):
        headers = {"Host": "localhost:8000", "Authorization": "Bearer adm_secret_token_123"}
        with patch.object(server_config, "DC_ADMIN_TOKEN", "adm_secret_token_123"), \
             patch.object(server_config, "DC_ADMIN_LOCAL_HOST_ONLY", True):
            # Invalid username -> 400
            bad = self.client.post("/api/v1/admin/users", headers=headers, json={"username": "bad user!"})
            self.assertEqual(bad.status_code, 400)

            # Create user -> 200 with one-time token
            created = self.client.post(
                "/api/v1/admin/users",
                headers=headers,
                json={"username": "member_01", "server_url": "https://lab.cpolar.top/"},
            )
            self.assertEqual(created.status_code, 200)
            payload = created.json()
            self.assertEqual(payload["user"]["username"], "member_01")
            self.assertIs(payload["user"]["is_active"], True)
            self.assertIs(payload["user"]["feishu_bound"], False)
            self.assertEqual(payload["server_url"], "https://lab.cpolar.top")
            token1 = payload["api_token"]
            self.assertEqual(hash_api_token(token1), self.store["member_01"].api_token_hash)
            self.assertNotIn("api_token_hash", payload["user"])

            # Duplicate -> 409
            dup = self.client.post("/api/v1/admin/users", headers=headers, json={"username": "member_01"})
            self.assertEqual(dup.status_code, 409)

            # Bind fake open_id and verify list never exposes open_id or hash
            fake_open_id = "ou_private_open_id_do_not_leak"
            self.store["member_01"].feishu_open_id = fake_open_id
            listed = self.client.get(
                "/api/v1/admin/users",
                headers={"Host": "127.0.0.1:8000", "X-Admin-Token": "adm_secret_token_123"},
            )
            self.assertEqual(listed.status_code, 200)
            list_text = json.dumps(listed.json(), ensure_ascii=False)
            self.assertNotIn(fake_open_id, list_text)
            self.assertNotIn(self.store["member_01"].api_token_hash, list_text)
            self.assertEqual(listed.json()["users"], [{
                "username": "member_01",
                "is_active": True,
                "feishu_bound": True,
            }])

            # Rotate token -> updates hash and returns new token
            old_hash = self.store["member_01"].api_token_hash
            rotated = self.client.post("/api/v1/admin/users/member_01/rotate", headers=headers)
            self.assertEqual(rotated.status_code, 200)
            token2 = rotated.json()["api_token"]
            self.assertNotEqual(token2, token1)
            self.assertNotEqual(self.store["member_01"].api_token_hash, old_hash)
            self.assertEqual(hash_api_token(token2), self.store["member_01"].api_token_hash)

            # Disable & enable
            disabled = self.client.post("/api/v1/admin/users/member_01/disable", headers=headers)
            self.assertEqual(disabled.status_code, 200)
            self.assertIs(disabled.json()["user"]["is_active"], False)
            self.assertFalse(self.store["member_01"].is_active)

            enabled = self.client.post("/api/v1/admin/users/member_01/enable", headers=headers)
            self.assertEqual(enabled.status_code, 200)
            self.assertIs(enabled.json()["user"]["is_active"], True)
            self.assertTrue(self.store["member_01"].is_active)

            # Unbind Feishu
            unbound = self.client.post("/api/v1/admin/users/member_01/unbind", headers=headers)
            self.assertEqual(unbound.status_code, 200)
            self.assertIs(unbound.json()["user"]["feishu_bound"], False)
            self.assertIsNone(self.store["member_01"].feishu_open_id)

            # Missing user -> 404
            self.assertEqual(self.client.post("/api/v1/admin/users/nobody/rotate", headers=headers).status_code, 404)
            self.assertEqual(self.client.post("/api/v1/admin/users/nobody/disable", headers=headers).status_code, 404)
            self.assertEqual(self.client.post("/api/v1/admin/users/nobody/enable", headers=headers).status_code, 404)
            self.assertEqual(self.client.post("/api/v1/admin/users/nobody/unbind", headers=headers).status_code, 404)

    def test_diagnoser_expanded_rules_and_feishu_status_and_card_refresh(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from server import diagnoser, feishu_bot
        from server.models import Agent, Task, TaskEvent

        # Expanded rule diagnosis
        cases = [
            ("RuntimeError: loss became NaN at epoch 3", "NaN"),
            ("CUDA error: device-side assert triggered", "越界"),
            ("RuntimeError: NCCL watchdog timeout waiting for rank 1", "NCCL"),
            ("RuntimeError: mat1 and mat2 shapes cannot be multiplied (64x128 and 256x10)", "维度"),
            ("OSError: [Errno 28] No space left on device", "磁盘空间不足"),
        ]
        for log_text, expected_keyword in cases:
            with self.subTest(expected=expected_keyword):
                diag = diagnoser.rule_based_diagnosis(
                    tail_logs=log_text, exit_code=1, failure_type=None, args=""
                )
                self.assertEqual(diag["error_type"], "RUNTIME_ERROR")
                self.assertIn(expected_keyword, diag["root_cause"])

        # Heartbeat live progress + Feishu status formatting
        task = SimpleNamespace(
            id="task-live-1", user_id=1, agent_id="agent-1", task_name="train.py",
            status="running", summary="", started_at=datetime.now(timezone.utc),
            finished_at=None, exit_code=None, retry_count=0, git_commit="abc123",
            args="--batch-size 64", tail_logs="",
        )
        done_task = SimpleNamespace(
            id="task-done-2", user_id=1, agent_id="agent-1", task_name="eval.py",
            status="succeeded", summary="exit_code=0", started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc), exit_code=0, retry_count=0,
            git_commit="abc123", args="", tail_logs="val_acc=0.95",
        )
        agent = SimpleNamespace(id="agent-1", user_id=1, agent_name="gpu-01", hostname="lab", last_seen_at=None)
        user = SimpleNamespace(id=1, username="alice", feishu_open_id="ou_alice", is_active=True)

        class _StatusDB:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, model, key, **_kwargs):
                if model is Agent and key == agent.id:
                    return agent
                if model is Task and key == task.id:
                    return task
                return None

            def scalar(self, _stmt):
                return user

            def scalars(self, stmt):
                sql = str(stmt)
                if "FROM agents" in sql:
                    return [agent]
                if "FROM tasks" in sql:
                    return [task, done_task]
                if "FROM task_events" in sql:
                    return [
                        SimpleNamespace(
                            task_id=done_task.id,
                            event_type="task_finished",
                            actor="client",
                            payload={"duration_sec": 12.5, "best_metrics": {"val_acc": 0.95}},
                            created_at=datetime.now(timezone.utc),
                        )
                    ]
                return []

            def commit(self):
                return None

        db = _StatusDB()
        hb_body = server_main.AgentHeartbeatIn(
            task_id=task.id,
            elapsed_sec=125.0,
            final_metrics={"epoch": 3, "loss": 0.21},
            best_metrics={"val_acc": 0.91},
        )
        server_main.agent_heartbeat(agent.id, hb_body, user, db)

        with patch.object(feishu_bot, "SessionLocal", return_value=db):
            status_text = feishu_bot._query_user_status_text("ou_alice")
        self.assertIn("alice", status_text)
        self.assertIn("train.py", status_text)
        self.assertIn("epoch=3", status_text)
        self.assertIn("val_acc=0.91", status_text)
        self.assertIn("eval.py", status_text)

        # Member /api/v1/tasks & /api/v1/tasks/{task_id}
        listed = server_main.list_user_tasks(limit=20, current_user=user, db=db)
        self.assertEqual(listed["username"], "alice")
        self.assertEqual(listed["counts"]["running"], 1)
        self.assertEqual(listed["counts"]["succeeded"], 1)
        self.assertEqual(listed["tasks"][0]["live_progress"]["final_metrics"]["epoch"], 3)
        self.assertEqual(listed["tasks"][1]["experiment"]["best_metrics"]["val_acc"], 0.95)

        detail = server_main.get_user_task_detail(task.id, current_user=user, db=db)
        self.assertEqual(detail["id"], task.id)
        self.assertIn("tail_logs", detail)

        # Processed hang & data cards remove buttons
        hang_card = feishu_bot._build_processed_hang_card(task, "continue_wait", over_budget=False)
        self.assertEqual(hang_card["header"]["template"], "grey")
        self.assertFalse(any(el.get("tag") == "action" for el in hang_card["elements"]))

        data_card = feishu_bot._build_processed_data_card(
            task, {"task_type": "download", "title": "下载中断", "reason": "transfer_interrupted"}, "resume_download"
        )
        self.assertEqual(data_card["header"]["template"], "blue")
        self.assertFalse(any(el.get("tag") == "action" for el in data_card["elements"]))


if __name__ == "__main__":
    unittest.main()
