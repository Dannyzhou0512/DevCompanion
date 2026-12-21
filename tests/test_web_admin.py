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
        self.client = _ASGISyncClient(server_main.app, base_url="http://127.0.0.1:8000")

    def tearDown(self):
        if self.prev_override is None:
            server_main.app.dependency_overrides.pop(get_db, None)
        else:
            server_main.app.dependency_overrides[get_db] = self.prev_override

    def test_web_pages_and_static_assets_serve_html_and_js(self):
        with patch.object(server_config, "DC_ADMIN_LOCAL_HOST_ONLY", True):
            for path in ("/", "/setup"):
                resp = self.client.get(path, headers={"Host": "demo.cpolar.top"})
                self.assertEqual(resp.status_code, 200)
                self.assertIn("text/html", resp.headers.get("content-type", ""))
                self.assertIn("DevCompanion", resp.text)

            admin_local = self.client.get("/admin", headers={"Host": "localhost:8000"})
            self.assertEqual(admin_local.status_code, 200)
            self.assertIn("text/html", admin_local.headers.get("content-type", ""))
            self.assertIn("管理员控制台", admin_local.text)

            for static_path in ("/static/styles.css", "/static/setup.js", "/static/admin.js"):
                s_resp = self.client.get(static_path)
                self.assertEqual(s_resp.status_code, 200)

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

            # Missing user -> 404
            self.assertEqual(self.client.post("/api/v1/admin/users/nobody/rotate", headers=headers).status_code, 404)
            self.assertEqual(self.client.post("/api/v1/admin/users/nobody/disable", headers=headers).status_code, 404)
            self.assertEqual(self.client.post("/api/v1/admin/users/nobody/enable", headers=headers).status_code, 404)


if __name__ == "__main__":
    unittest.main()
