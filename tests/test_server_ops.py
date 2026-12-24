"""Offline unit tests for server.setup and server.manage_users CLIs."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import manage_users, setup
from server.auth import hash_api_token
from server.models import User


class _FakeUserSession:
    def __init__(self, store: dict[str, User]):
        self.store = store
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def scalar(self, stmt):
        # Supports select(User).where(User.username == value)
        params = stmt.compile().params
        username = next(iter(params.values()), None)
        return self.store.get(username)

    def scalars(self, _stmt):
        return [self.store[name] for name in sorted(self.store)]

    def add(self, user: User):
        self.store[user.username] = user

    def commit(self):
        self.committed = True


class ServerOpsTests(unittest.TestCase):

    def test_setup_generates_random_passwords_and_refuses_silent_overwrite(self):
        app_id = "cli_test_app_id_001"
        app_secret = "sec_super_secret_feishu_999"
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "generated.env"

            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = setup.main([
                    "--output", str(out_file),
                    "--non-interactive",
                    "--feishu-app-id", app_id,
                    "--feishu-app-secret", app_secret,
                ])
            self.assertEqual(code, 0)
            self.assertTrue(out_file.exists())
            # Must not echo secrets to stdout
            self.assertNotIn(app_secret, out.getvalue())

            content = out_file.read_text(encoding="utf-8")
            env_map = {}
            for line in content.splitlines():
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env_map[k] = v

            self.assertEqual(env_map["FEISHU_APP_ID"], app_id)
            self.assertEqual(env_map["FEISHU_APP_SECRET"], app_secret)
            self.assertGreaterEqual(len(env_map["POSTGRES_PASSWORD"]), 24)
            self.assertGreaterEqual(len(env_map["REDIS_PASSWORD"]), 24)
            self.assertGreaterEqual(len(env_map["DC_ADMIN_TOKEN"]), 32)
            self.assertEqual(env_map["DC_ADMIN_LOCAL_HOST_ONLY"], "true")
            self.assertNotEqual(env_map["POSTGRES_PASSWORD"], env_map["REDIS_PASSWORD"])
            self.assertNotIn(env_map["POSTGRES_PASSWORD"], out.getvalue())
            self.assertNotIn(env_map["REDIS_PASSWORD"], out.getvalue())
            self.assertNotIn(env_map["DC_ADMIN_TOKEN"], out.getvalue())

            # Default behavior refuses to overwrite existing file
            with contextlib.redirect_stdout(io.StringIO()) as out_refuse:
                refuse_code = setup.main([
                    "--output", str(out_file),
                    "--non-interactive",
                    "--feishu-app-id", "cli_other",
                    "--feishu-app-secret", "sec_other",
                ])
            self.assertEqual(refuse_code, 1)
            self.assertIn("已存在", out_refuse.getvalue())
            self.assertEqual(out_file.read_text(encoding="utf-8"), content)

            # Interactive default "N" also preserves file
            with patch("builtins.input", return_value=""), \
                 contextlib.redirect_stdout(io.StringIO()):
                cancel_code = setup.main(["--output", str(out_file)])
            self.assertEqual(cancel_code, 1)
            self.assertEqual(out_file.read_text(encoding="utf-8"), content)

            # Explicit --force overwrites with fresh random passwords
            with contextlib.redirect_stdout(io.StringIO()):
                force_code = setup.main([
                    "--output", str(out_file),
                    "--non-interactive",
                    "--force",
                    "--feishu-app-id", "cli_new_app",
                    "--feishu-app-secret", "sec_new_secret",
                ])
            self.assertEqual(force_code, 0)
            new_content = out_file.read_text(encoding="utf-8")
            self.assertIn("FEISHU_APP_ID=cli_new_app", new_content)
            self.assertNotIn(env_map["POSTGRES_PASSWORD"], new_content)

    def test_manage_users_create_list_disable_enable_rotate(self):
        store: dict[str, User] = {}
        factory = lambda: _FakeUserSession(store)  # noqa: E731

        # Invalid username
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(manage_users.main(["create", "bad user!"], session_factory=factory), 2)

        # Create user
        with contextlib.redirect_stdout(io.StringIO()) as out_create:
            code = manage_users.main(
                ["create", "student_a", "--server-url", "https://gw.lab.edu/"],
                session_factory=factory,
            )
        self.assertEqual(code, 0)
        self.assertIn("student_a", store)
        user = store["student_a"]
        self.assertTrue(user.is_active)
        create_lines = [line.strip() for line in out_create.getvalue().splitlines() if line.strip()]
        # Token is printed once and matches stored hash; hash itself is never printed
        token_matches = [line for line in create_lines if hash_api_token(line) == user.api_token_hash]
        self.assertEqual(len(token_matches), 1)
        self.assertNotIn(user.api_token_hash, out_create.getvalue())
        self.assertIn("devcompanion login --server-url https://gw.lab.edu", out_create.getvalue())

        # Duplicate create fails
        with contextlib.redirect_stdout(io.StringIO()) as out_dup:
            self.assertEqual(manage_users.main(["create", "student_a"], session_factory=factory), 1)
        self.assertIn("已存在", out_dup.getvalue())

        # List never leaks api_token_hash or feishu_open_id
        secret_open_id = "ou_secret_feishu_open_id_8888"
        user.feishu_open_id = secret_open_id
        with contextlib.redirect_stdout(io.StringIO()) as out_list:
            self.assertEqual(manage_users.main(["list"], session_factory=factory), 0)
        list_text = out_list.getvalue()
        self.assertIn("student_a", list_text)
        self.assertIn("启用", list_text)
        self.assertIn("已绑定", list_text)
        self.assertNotIn(user.api_token_hash, list_text)
        self.assertNotIn(secret_open_id, list_text)

        # Disable & enable
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(manage_users.main(["disable", "student_a"], session_factory=factory), 0)
        self.assertFalse(user.is_active)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(manage_users.main(["enable", "student_a"], session_factory=factory), 0)
        self.assertTrue(user.is_active)

        # Rotate updates hash and prints new token once
        old_hash = user.api_token_hash
        with contextlib.redirect_stdout(io.StringIO()) as out_rotate:
            self.assertEqual(manage_users.main(["rotate", "student_a"], session_factory=factory), 0)
        self.assertNotEqual(user.api_token_hash, old_hash)
        rotate_lines = [line.strip() for line in out_rotate.getvalue().splitlines() if line.strip()]
        new_token_matches = [line for line in rotate_lines if hash_api_token(line) == user.api_token_hash]
        self.assertEqual(len(new_token_matches), 1)
        self.assertNotIn(user.api_token_hash, out_rotate.getvalue())
        self.assertNotIn(old_hash, out_rotate.getvalue())

        # Unbind Feishu
        self.assertEqual(user.feishu_open_id, secret_open_id)
        with contextlib.redirect_stdout(io.StringIO()) as out_unbind:
            self.assertEqual(manage_users.main(["unbind", "student_a"], session_factory=factory), 0)
        self.assertIsNone(user.feishu_open_id)
        self.assertIn("已解除飞书绑定", out_unbind.getvalue())

        # Missing user returns 1
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(manage_users.main(["disable", "nobody"], session_factory=factory), 1)
            self.assertEqual(manage_users.main(["rotate", "nobody"], session_factory=factory), 1)
            self.assertEqual(manage_users.main(["unbind", "nobody"], session_factory=factory), 1)


if __name__ == "__main__":
    unittest.main()
