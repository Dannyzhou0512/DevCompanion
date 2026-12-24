"""Offline tests for client login/logout/doctor, config precedence, and server auth endpoints."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from client import cli, config
from server import config as server_config, main as server_main


REAL_HTTPX_CLIENT = httpx.Client


def _mock_client(handler):
    return REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler))


class ClientOnboardingTests(unittest.TestCase):

    def test_help_commands_succeed_without_token(self):
        with patch.dict("os.environ", {}, clear=False), \
             patch.object(cli, "resolve_config") as resolve_cfg, \
             patch.object(cli, "load_config") as load_cfg:
            os.environ.pop("DC_API_TOKEN", None)
            for args in (
                ["--help"],
                ["login", "--help"],
                ["logout", "--help"],
                ["doctor", "--help"],
                ["run", "--help"],
                ["data-status", "--help"],
            ):
                with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(args), 0)
                    self.assertTrue(out.getvalue().strip())
        resolve_cfg.assert_not_called()
        load_cfg.assert_not_called()

    def test_config_precedence_env_over_dotenv_over_user_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "devcompanion" / "config.json"
            config.save_user_config(
                "https://user-cfg.example.org/",
                "user-cfg-token-123",
                agent_name="user-agent",
                path=cfg_path,
            )

            # 1) User config only
            env_base = {"DC_CONFIG_PATH": str(cfg_path)}
            with patch.dict("os.environ", env_base, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False):
                resolved = config.resolve_config()
            self.assertEqual(resolved.config.server_url, "https://user-cfg.example.org")
            self.assertEqual(resolved.config.api_token, "user-cfg-token-123")
            self.assertEqual(resolved.config.agent_name, "user-agent")
            self.assertEqual(resolved.server_url_source, "user_config")
            self.assertEqual(resolved.token_source, "user_config")
            self.assertEqual(resolved.agent_name_source, "user_config")

            # 2) .env overrides user config
            def fake_dotenv(_path):
                os.environ.setdefault("DC_SERVER_URL", "https://dotenv.example.org")
                os.environ.setdefault("DC_API_TOKEN", "dotenv-token-456")
                return True

            with patch.dict("os.environ", env_base, clear=True), \
                 patch.object(config, "load_dotenv", side_effect=fake_dotenv):
                resolved = config.resolve_config()
            self.assertEqual(resolved.config.server_url, "https://dotenv.example.org")
            self.assertEqual(resolved.config.api_token, "dotenv-token-456")
            self.assertEqual(resolved.server_url_source, "dotenv")
            self.assertEqual(resolved.token_source, "dotenv")
            self.assertEqual(resolved.agent_name_source, "user_config")

            # 3) Process env overrides .env and user config
            env_override = {
                "DC_CONFIG_PATH": str(cfg_path),
                "DC_SERVER_URL": "https://env.example.org/",
                "DC_API_TOKEN": "env-token-789",
                "DC_AGENT_NAME": "env-agent",
            }
            with patch.dict("os.environ", env_override, clear=True), \
                 patch.object(config, "load_dotenv", side_effect=fake_dotenv):
                resolved = config.resolve_config()
            self.assertEqual(resolved.config.server_url, "https://env.example.org")
            self.assertEqual(resolved.config.api_token, "env-token-789")
            self.assertEqual(resolved.config.agent_name, "env-agent")
            self.assertEqual(resolved.server_url_source, "env")
            self.assertEqual(resolved.token_source, "env")
            self.assertEqual(resolved.agent_name_source, "env")

    def test_save_user_config_sets_posix_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "sub" / "config.json"
            chmod_calls = []
            open_calls = []
            real_open = os.open

            def fake_open(path, flags, mode=0o777):
                open_calls.append((Path(path).name, mode))
                return real_open(path, flags)

            with patch.object(config.os, "name", "posix"), \
                 patch.object(config.os, "chmod", side_effect=lambda p, m: chmod_calls.append((str(p), m))), \
                 patch.object(config.os, "open", side_effect=fake_open):
                saved = config.save_user_config("https://gw.example.org", "tok_posix_123", path=cfg_path)
            self.assertEqual(saved, cfg_path)
            self.assertIn((str(cfg_path.parent), 0o700), chmod_calls)
            self.assertTrue(any(mode == 0o600 for _name, mode in open_calls))
            self.assertTrue(any(mode == 0o600 for _path, mode in chmod_calls))

    def test_login_validates_saves_and_hides_token(self):
        secret_token = "tok_super_secret_login_999"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/health":
                    return httpx.Response(200, json={"status": "ok"})
                if request.url.path == "/api/v1/auth/whoami":
                    self.assertEqual(request.headers.get("Authorization"), f"Bearer {secret_token}")
                    return httpx.Response(200, json={
                        "username": "researcher",
                        "feishu_bound": False,
                        "server_version": "1.1.0",
                        "bitable_configured": True,
                    })
                return httpx.Response(404)

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False), \
                 patch("builtins.input", return_value="https://lab.example.org/"), \
                 patch.object(cli.getpass, "getpass", return_value=secret_token), \
                 patch.object(cli.httpx, "Client", side_effect=lambda **_kw: _mock_client(handler)), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(["login"])

            self.assertEqual(code, 0)
            text = out.getvalue()
            self.assertIn("researcher", text)
            self.assertIn("bind", text)
            self.assertNotIn(secret_token, text)
            stored = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["server_url"], "https://lab.example.org")
            self.assertEqual(stored["api_token"], secret_token)

    def test_login_rejects_invalid_credentials_without_saving(self):
        bad_token = "tok_invalid_401_xyz"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/health":
                    return httpx.Response(200, json={"status": "ok"})
                if request.url.path == "/api/v1/auth/whoami":
                    return httpx.Response(401, json={"detail": "无效的 API Token"})
                return httpx.Response(404)

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False), \
                 patch.object(cli.getpass, "getpass", return_value=bad_token), \
                 patch.object(cli.httpx, "Client", side_effect=lambda **_kw: _mock_client(handler)), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(["login", "--server-url", "https://lab.example.org"])

            self.assertEqual(code, 1)
            self.assertFalse(cfg_path.exists())
            self.assertNotIn(bad_token, out.getvalue())

    def test_logout_deletes_user_config_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            config.save_user_config("https://lab.example.org", "tok_logout_123", path=cfg_path)
            self.assertTrue(cfg_path.exists())

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 contextlib.redirect_stdout(io.StringIO()) as out1:
                self.assertEqual(cli.main(["logout"]), 0)
            self.assertFalse(cfg_path.exists())
            self.assertIn("已清除", out1.getvalue())

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 contextlib.redirect_stdout(io.StringIO()) as out2:
                self.assertEqual(cli.main(["logout"]), 0)
            self.assertIn("未找到", out2.getvalue())

    def test_doctor_branches_ok_auth_fail_and_unbound(self):
        secret_token = "tok_doctor_secret_777"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            config.save_user_config("https://lab.example.org", secret_token, path=cfg_path)

            # Branch 1: all OK + --test-card
            def handler_ok(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/health":
                    return httpx.Response(200, json={"status": "ok"})
                if request.url.path == "/api/v1/auth/whoami":
                    return httpx.Response(200, json={
                        "username": "student1",
                        "feishu_bound": True,
                        "server_version": "1.1.0",
                        "bitable_configured": True,
                    })
                if request.url.path == "/api/v1/auth/test_card":
                    return httpx.Response(200, json={
                        "sent": True,
                        "feishu_bound": True,
                        "message": "测试通知已发送到飞书，请查看手机消息。",
                    })
                return httpx.Response(404)

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False), \
                 patch.object(cli.httpx, "Client", side_effect=lambda **_kw: _mock_client(handler_ok)), \
                 contextlib.redirect_stdout(io.StringIO()) as out_ok:
                self.assertEqual(cli.main(["doctor", "--test-card"]), 0)
            text_ok = out_ok.getvalue()
            self.assertIn("[OK]", text_ok)
            self.assertIn("student1", text_ok)
            self.assertNotIn(secret_token, text_ok)

            # Branch 2: auth failure (401)
            def handler_401(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/health":
                    return httpx.Response(200, json={"status": "ok"})
                if request.url.path == "/api/v1/auth/whoami":
                    return httpx.Response(401, json={"detail": "无效的 API Token"})
                return httpx.Response(404)

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False), \
                 patch.object(cli.httpx, "Client", side_effect=lambda **_kw: _mock_client(handler_401)), \
                 contextlib.redirect_stdout(io.StringIO()) as out_401:
                self.assertEqual(cli.main(["doctor"]), 1)
            self.assertIn("[FAIL]", out_401.getvalue())
            self.assertIn("修复", out_401.getvalue())
            self.assertNotIn(secret_token, out_401.getvalue())

            # Branch 3: unbound Feishu -> WARN without --test-card, FAIL with --test-card
            def handler_unbound(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/health":
                    return httpx.Response(200, json={"status": "ok"})
                if request.url.path == "/api/v1/auth/whoami":
                    return httpx.Response(200, json={
                        "username": "student1",
                        "feishu_bound": False,
                        "server_version": "1.1.0",
                        "bitable_configured": False,
                    })
                if request.url.path == "/api/v1/auth/test_card":
                    return httpx.Response(200, json={
                        "sent": False,
                        "feishu_bound": False,
                        "message": "尚未绑定飞书账号，请在飞书私聊机器人发送 bind <你的API Token> 后重试。",
                    })
                return httpx.Response(404)

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False), \
                 patch.object(cli.httpx, "Client", side_effect=lambda **_kw: _mock_client(handler_unbound)), \
                 contextlib.redirect_stdout(io.StringIO()) as out_warn:
                self.assertEqual(cli.main(["doctor"]), 0)
            self.assertIn("[WARN]", out_warn.getvalue())
            self.assertNotIn(secret_token, out_warn.getvalue())

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False), \
                 patch.object(cli.httpx, "Client", side_effect=lambda **_kw: _mock_client(handler_unbound)), \
                 contextlib.redirect_stdout(io.StringIO()) as out_fail_card:
                self.assertEqual(cli.main(["doctor", "--test-card"]), 1)
            self.assertIn("[FAIL]", out_fail_card.getvalue())

    def test_server_whoami_and_test_card_never_leak_secrets(self):
        fake_open_id = "ou_private_secret_open_id_12345"
        fake_hash = "deadbeef_api_token_hash_67890"
        bound_user = SimpleNamespace(
            username="alice_test",
            feishu_open_id=fake_open_id,
            api_token_hash=fake_hash,
        )
        unbound_user = SimpleNamespace(
            username="bob_test",
            feishu_open_id=None,
            api_token_hash=fake_hash,
        )

        with patch.object(server_config, "BITABLE_APP_TOKEN", "app_real_token"), \
             patch.object(server_config, "BITABLE_TABLE_ID", "tbl_real_id"):
            data = server_main.auth_whoami(current_user=bound_user)
        self.assertEqual(data["username"], "alice_test")
        self.assertIs(data["feishu_bound"], True)
        self.assertIs(data["bitable_configured"], True)
        self.assertEqual(data["server_version"], server_main.app.version)
        serialized = json.dumps(data, ensure_ascii=False)
        self.assertNotIn(fake_open_id, serialized)
        self.assertNotIn(fake_hash, serialized)

        with patch.object(server_main, "send_text_message", return_value=True) as send_msg:
            sent_resp = server_main.auth_test_card(current_user=bound_user)
        self.assertIs(sent_resp["sent"], True)
        self.assertIs(sent_resp["feishu_bound"], True)
        send_msg.assert_called_once()
        self.assertNotIn(fake_open_id, json.dumps(sent_resp, ensure_ascii=False))

        with patch.object(server_main, "send_text_message") as send_msg_unbound:
            unbound_resp = server_main.auth_test_card(current_user=unbound_user)
        self.assertIs(unbound_resp["sent"], False)
        self.assertIs(unbound_resp["feishu_bound"], False)
        self.assertIn("bind", unbound_resp["message"])
        send_msg_unbound.assert_not_called()

    def test_login_direct_and_doctor_proxy_auto_diagnosis(self):
        secret_token = "tok_direct_mode_123"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            seen_trust_env = []

            def handler_ok(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/health":
                    return httpx.Response(200, json={"status": "ok"})
                if request.url.path == "/api/v1/auth/whoami":
                    return httpx.Response(200, json={
                        "username": "direct_user",
                        "feishu_bound": True,
                        "server_version": "1.2.0",
                        "bitable_configured": True,
                    })
                return httpx.Response(404)

            def make_client(**kw):
                seen_trust_env.append(kw.get("trust_env"))
                return _mock_client(handler_ok)

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False), \
                 patch.object(cli.getpass, "getpass", return_value=secret_token), \
                 patch.object(cli.httpx, "Client", side_effect=make_client), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(["login", "--server-url", "https://lab.example.org", "--direct"])
            self.assertEqual(code, 0)
            self.assertEqual(seen_trust_env, [False])
            self.assertIn("直连模式", out.getvalue())
            stored = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIs(stored["trust_env"], False)

            with patch.dict("os.environ", {"DC_CONFIG_PATH": str(cfg_path)}, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False):
                resolved = config.resolve_config()
            self.assertIs(resolved.config.trust_env, False)

            # Doctor proxy diagnosis when default client times out under HTTP_PROXY
            def handler_proxy_fail(request: httpx.Request) -> httpx.Response:
                raise httpx.ConnectTimeout("proxy timeout", request=request)

            def make_proxy_client(**kw):
                if kw.get("trust_env") is False:
                    return _mock_client(handler_ok)
                return _mock_client(handler_proxy_fail)

            env_proxy = {
                "DC_CONFIG_PATH": str(cfg_path),
                "DC_TRUST_ENV": "1",
                "HTTPS_PROXY": "http://127.0.0.1:7890",
            }
            with patch.dict("os.environ", env_proxy, clear=True), \
                 patch.object(config, "load_dotenv", return_value=False), \
                 patch.object(cli.httpx, "Client", side_effect=make_proxy_client), \
                 contextlib.redirect_stdout(io.StringIO()) as out_diag:
                self.assertEqual(cli.main(["doctor"]), 1)
            self.assertIn("代理诊断", out_diag.getvalue())
            self.assertIn("DC_TRUST_ENV=0", out_diag.getvalue())


if __name__ == "__main__":
    unittest.main()
